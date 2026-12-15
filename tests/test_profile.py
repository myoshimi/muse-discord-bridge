"""discord_io.profile: the bot's avatar and username, applied from the settings (#65).

The client user and the webhook are fakes; the store is a real SQLite file. The images are
synthetic bytes made here.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from muse_discord_bridge.bridge import DiscordError
from muse_discord_bridge.discord_io.avatar import AvatarError
from muse_discord_bridge.discord_io.profile import (
    BOT_AVATAR_KEY,
    WEBHOOK_AVATAR_KEY,
    ProfileSync,
)
from muse_discord_bridge.logging_setup import JsonFormatter
from muse_discord_bridge.muse.client import MuseError
from muse_discord_bridge.store import Store
from tests.fakes.fake_discord import BOT_USER_ID, FakeClientUser
from tests.fakes.fake_webhook import http_error

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
OTHER_PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 16
SOURCE = "/path/to/avatar.png"


class FakeWebhookAvatar:
    """Stands in for the WebhookPort's avatar methods."""

    def __init__(self, hook_id: int = 7000) -> None:
        self.hook_id = hook_id
        self.used: list[bytes] = []
        self.set: list[bytes] = []
        self.errors: list[BaseException] = []
        self.id_errors: list[BaseException] = []

    def use_avatar(self, data: bytes) -> None:
        self.used.append(data)

    async def webhook_id(self) -> int:
        if self.id_errors:
            raise self.id_errors.pop(0)
        return self.hook_id

    async def set_avatar(self, data: bytes) -> None:
        if self.errors:
            raise self.errors.pop(0)
        self.set.append(data)


class Loader:
    """The ``load`` callable: the image (or error) for the source, counted."""

    def __init__(self, answer: bytes | BaseException = PNG) -> None:
        self.answer = answer
        self.sources: list[str] = []

    async def __call__(self, source: str) -> bytes:
        self.sources.append(source)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


class Names:
    def __init__(self, answer: str | None | BaseException = "Mira") -> None:
        self.answer = answer
        self.calls = 0

    async def __call__(self) -> str | None:
        self.calls += 1
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


@pytest.fixture
def store(tmp_path: Path) -> Any:
    with Store(tmp_path / "bridge.sqlite3") as s:
        yield s


@pytest.fixture
def user() -> FakeClientUser:
    return FakeClientUser()


@pytest.fixture
def json_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    caplog.handler.setFormatter(JsonFormatter())
    return caplog


def make_sync(
    user: FakeClientUser | None,
    store: Store,
    *,
    source: str | None = SOURCE,
    load: Loader | None = None,
    name_from_muse: bool = False,
    names: Names | None = None,
    webhook: FakeWebhookAvatar | None = None,
) -> ProfileSync:
    return ProfileSync(
        SimpleNamespace(user=user),
        state=store,
        avatar_source=source,
        name_from_muse=name_from_muse,
        muse_name=names or Names(),
        webhook=webhook,
        load=load or Loader(),
        edit_timeout_s=0.05,
        name_timeout_s=0.05,
    )


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- the bot's avatar ---------------------------------------------------------------------


async def test_without_any_setting_nothing_is_done(user, store):
    sync = make_sync(user, store, source=None)
    assert not sync.enabled

    await sync.run()

    assert user.edits == []


async def test_the_avatar_is_set_and_its_hash_kept(user, store):
    load = Loader(PNG)

    await make_sync(user, store, load=load).run()

    assert load.sources == [SOURCE]
    assert user.edits == [{"avatar": PNG}]
    assert store.get_state(BOT_AVATAR_KEY) == f"{BOT_USER_ID}:{sha(PNG)}"


async def test_the_same_image_is_not_set_again(user, store):
    await make_sync(user, store).run()
    await make_sync(user, store).run()  # the next start

    assert user.edits == [{"avatar": PNG}]


async def test_a_changed_image_is_set(user, store):
    await make_sync(user, store, load=Loader(PNG)).run()
    await make_sync(user, store, load=Loader(OTHER_PNG)).run()

    assert user.edits == [{"avatar": PNG}, {"avatar": OTHER_PNG}]


async def test_another_bot_gets_the_avatar_even_if_the_image_is_the_same(store):
    await make_sync(FakeClientUser(id=BOT_USER_ID), store).run()
    other = FakeClientUser(id=BOT_USER_ID + 1)

    await make_sync(other, store).run()

    assert other.edits == [{"avatar": PNG}]


async def test_an_image_that_cannot_be_used_is_a_warning_without_the_query(user, store, json_logs):
    url = "https://images.example.com/bot.png?sig=secret-signature"
    load = Loader(AvatarError("could not download the avatar (ClientConnectorError)"))

    await make_sync(user, store, source=url, load=load).run()

    assert user.edits == []
    assert store.get_state(BOT_AVATAR_KEY) is None
    [warning] = [r for r in json_logs.records if r.levelno == logging.WARNING]
    assert warning.source == "https://images.example.com/bot.png"
    assert "ClientConnectorError" in warning.error
    assert "secret" not in json_logs.text


@pytest.mark.parametrize(
    "error",
    [
        http_error(discord.HTTPException, 429),
        http_error(discord.HTTPException, 400, 50035),  # "changing your avatar too fast"
        discord.RateLimited(3600.0),
        ValueError("Unsupported image type given"),
        OSError("connection reset"),
    ],
)
async def test_discord_refusing_the_avatar_is_a_warning_and_tried_again_next_time(
    user, store, json_logs, error
):
    user.errors.append(error)

    await make_sync(user, store).run()  # does not raise

    assert store.get_state(BOT_AVATAR_KEY) is None
    warnings = [r for r in json_logs.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    await make_sync(user, store).run()
    assert user.edits == [{"avatar": PNG}]


async def test_a_rate_limit_says_so(user, store, json_logs):
    user.errors.append(http_error(discord.HTTPException, 429))

    await make_sync(user, store).run()

    [warning] = [r for r in json_logs.records if r.levelno == logging.WARNING]
    assert warning.status == 429
    assert "rate limit" in warning.getMessage()


async def test_a_change_discord_holds_back_is_given_up_with_a_warning(user, store, json_logs):
    # discord.py waits out a 429 itself; a long wait ends in the edit time limit.
    user.hang = True

    async with asyncio.timeout(1):
        await make_sync(user, store).run()

    assert store.get_state(BOT_AVATAR_KEY) is None
    [warning] = [r for r in json_logs.records if r.levelno == logging.WARNING]
    assert "rate limit" in warning.getMessage()


async def test_a_timeout_inside_discord_is_not_called_a_rate_limit(user, store, json_logs):
    # aiohttp's own time limits raise TimeoutError too, well within ours.
    user.errors.append(TimeoutError())

    await make_sync(user, store).run()

    assert store.get_state(BOT_AVATAR_KEY) is None
    [warning] = [r for r in json_logs.records if r.levelno == logging.WARNING]
    assert "rate limit" not in warning.getMessage()
    assert warning.error == "TimeoutError"


async def test_no_user_yet_is_a_warning(store, json_logs):
    await make_sync(None, store).run()

    assert any(r.levelno == logging.WARNING for r in json_logs.records)


async def test_the_real_loader_reads_the_file(user, store, tmp_path):
    path = tmp_path / "avatar.png"
    path.write_bytes(PNG)
    sync = ProfileSync(
        SimpleNamespace(user=user),
        state=store,
        avatar_source=str(path),
        name_from_muse=False,
        muse_name=Names(),
    )

    await sync.run()

    assert user.edits == [{"avatar": PNG}]


# --- the webhook's avatar -----------------------------------------------------------------


async def test_the_webhook_gets_the_same_avatar_once(user, store):
    webhook = FakeWebhookAvatar()

    await make_sync(user, store, webhook=webhook).run()
    await make_sync(user, store, webhook=webhook).run()

    assert webhook.used == [PNG, PNG]  # a webhook remade during the run gets it too
    assert webhook.set == [PNG]
    assert store.get_state(WEBHOOK_AVATAR_KEY) == f"7000:{sha(PNG)}"


async def test_a_new_webhook_gets_the_avatar(user, store):
    await make_sync(user, store, webhook=FakeWebhookAvatar(7000)).run()
    remade = FakeWebhookAvatar(7001)

    await make_sync(user, store, webhook=remade).run()

    assert remade.set == [PNG]


async def test_the_webhook_gets_the_avatar_even_if_the_bot_is_rate_limited(user, store):
    user.errors.append(http_error(discord.HTTPException, 429))
    webhook = FakeWebhookAvatar()

    await make_sync(user, store, webhook=webhook).run()

    assert webhook.set == [PNG]


@pytest.mark.parametrize(
    ("where", "error"),
    [
        ("errors", http_error(discord.HTTPException, 429)),
        ("errors", DiscordError("the reply webhook was deleted", permanent=False)),
        ("id_errors", DiscordError("finding the reply webhook timed out", permanent=False)),
    ],
)
async def test_a_webhook_failure_is_a_warning(user, store, json_logs, where, error):
    webhook = FakeWebhookAvatar()
    getattr(webhook, where).append(error)

    await make_sync(user, store, webhook=webhook).run()

    assert webhook.set == []
    assert store.get_state(WEBHOOK_AVATAR_KEY) is None
    assert user.edits == [{"avatar": PNG}]
    assert len([r for r in json_logs.records if r.levelno == logging.WARNING]) == 1


# --- the bot's username -------------------------------------------------------------------


async def test_the_username_follows_the_muse_name(user, store):
    names = Names("Mira")
    sync = make_sync(user, store, source=None, name_from_muse=True, names=names)
    assert sync.enabled

    await sync.run()

    assert user.edits == [{"username": "Mira"}]


async def test_the_same_username_is_not_set_again(user, store):
    user.name = "Mira"

    await make_sync(user, store, source=None, name_from_muse=True, names=Names("Mira")).run()

    assert user.edits == []


async def test_a_name_discord_refuses_is_cleaned_up(user, store):
    await make_sync(
        user, store, source=None, name_from_muse=True, names=Names("My Discord Muse")
    ).run()

    assert user.edits == [{"username": "Muse"}]


async def test_the_username_is_left_alone_when_the_flag_is_off(user, store):
    names = Names("Mira")

    await make_sync(user, store, names=names).run()

    assert names.calls == 0
    assert all("username" not in edit for edit in user.edits)


@pytest.mark.parametrize("answer", [None, MuseError("not connected")])
async def test_no_muse_name_keeps_the_username(user, store, answer):
    await make_sync(user, store, source=None, name_from_muse=True, names=Names(answer)).run()

    assert user.edits == []


async def test_a_username_rate_limit_is_a_warning(user, store, json_logs):
    user.errors.append(http_error(discord.HTTPException, 429))

    await make_sync(user, store, source=None, name_from_muse=True).run()

    [warning] = [r for r in json_logs.records if r.levelno == logging.WARNING]
    assert warning.status == 429
    assert user.name == "bridge-bot"


async def test_both_the_avatar_and_the_username_are_applied(user, store):
    await make_sync(user, store, name_from_muse=True, names=Names("Mira")).run()

    assert user.edits == [{"avatar": PNG}, {"username": "Mira"}]
