"""app.run: wiring, signals, exit codes. Discord is replaced by a fake client class."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import discord
import pytest

from muse_discord_bridge import app
from muse_discord_bridge.config import Settings
from muse_discord_bridge.discord_io.models import ForumMessage
from muse_discord_bridge.logging_setup import JsonFormatter
from muse_discord_bridge.store import Binding, Store
from tests.fakes.fake_discord import BOT_USER_ID, FakeClientUser, FakeForumChannel, FakeMember
from tests.fakes.fake_musegadget import FakeMusegadget
from tests.fakes.fake_webhook import WEBHOOK_TOKEN, FakeForum, http_error

TOKEN = "token-that-must-never-be-logged"


class FakeBot:
    """Stands in for BridgeBot: same constructor, scripted ``start``."""

    instances: list[FakeBot] = []
    start_error: BaseException | None = None
    post_on_ready: ForumMessage | None = None
    post_before_ready: ForumMessage | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.closed = asyncio.Event()
        self.ready = asyncio.Event()
        FakeBot.instances.append(self)

    async def start(self, token: str) -> None:
        assert token == TOKEN
        if FakeBot.start_error is not None:
            raise FakeBot.start_error
        # discord.py delivers messages before on_ready too.
        if FakeBot.post_before_ready is not None:
            self.kwargs["on_forum_message"](FakeBot.post_before_ready)
        # discord.py hands an event handler's exception to on_error and goes on.
        with contextlib.suppress(Exception):
            await self.kwargs["on_first_ready"]()
        if FakeBot.post_on_ready is not None:
            self.kwargs["on_forum_message"](FakeBot.post_on_ready)
        self.ready.set()
        await self.closed.wait()

    async def close(self) -> None:
        self.closed.set()

    # what DiscordClientPort may call
    def get_channel(self, channel_id: int) -> None:
        return None


@pytest.fixture(autouse=True)
def reset_fake_bot() -> None:
    FakeBot.instances = []
    FakeBot.start_error = None
    FakeBot.post_on_ready = None
    FakeBot.post_before_ready = None


@pytest.fixture
async def fake() -> AsyncIterator[FakeMusegadget]:
    async with FakeMusegadget() as server:
        yield server


@pytest.fixture
def settings(tmp_path: Path, fake: FakeMusegadget) -> Settings:
    return Settings(
        discord_bot_token=TOKEN,
        discord_forum_channel_id=100,
        musegadget_socket=fake.path,
        db_path=tmp_path / "bridge.sqlite3",
        allow_everyone=True,
        # The fake Muse never replies; the wait for replies on stop is tested in test_bridge.
        stop_reply_wait_s=0.0,
    )


@pytest.fixture
def json_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    caplog.handler.setFormatter(JsonFormatter())
    return caplog


async def test_a_rejected_token_exits_2_without_logging_the_token(settings, json_logs):
    FakeBot.start_error = discord.LoginFailure("Improper token has been passed.")

    code = await app.run(settings, bot_factory=FakeBot)

    assert code == 2
    assert TOKEN not in json_logs.text
    assert any(r.getMessage() == "discord login failed" for r in json_logs.records)


async def test_missing_privileged_intents_exit_2(settings):
    FakeBot.start_error = discord.PrivilegedIntentsRequired(None)

    assert await app.run(settings, bot_factory=FakeBot) == 2


async def test_an_unexpected_discord_failure_exits_1(settings):
    FakeBot.start_error = RuntimeError("boom")

    assert await app.run(settings, bot_factory=FakeBot) == 1


def forum_post() -> ForumMessage:
    return ForumMessage(
        guild_id=10,
        forum_channel_id=100,
        thread_id=1000,
        thread_title="質問",
        message_id=5000,
        author_id=500,
        author_name="Alice",
        content="こんにちは",
        attachments=(),
        is_starter=True,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )


async def test_sigterm_stops_cleanly_with_exit_0(settings, fake):
    FakeBot.post_on_ready = forum_post()
    running = asyncio.create_task(app.run(settings, bot_factory=FakeBot))
    await fake.wait_sent(1)  # the post went through the wiring to the Muse side
    await asyncio.wait_for(_until(lambda: bool(FakeBot.instances)), 2)
    await asyncio.wait_for(FakeBot.instances[0].ready.wait(), 2)

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    assert FakeBot.instances[0].closed.is_set()
    with Store(settings.db_path) as store:  # closed and consistent
        assert store.get_inbound(5000).state == "sent"
    # The handlers are removed again.
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


@pytest.mark.parametrize(
    ("event", "status"),
    [
        (lambda kwargs: kwargs["on_thread_update"](1000, closed=True), "archived"),
        (lambda kwargs: kwargs["on_thread_delete"](1000), "archived"),
    ],
    ids=["archived", "deleted"],
)
async def test_thread_events_reach_the_bridge(settings, fake, event, status):
    FakeBot.post_on_ready = forum_post()
    running = asyncio.create_task(app.run(settings, bot_factory=FakeBot))
    await fake.wait_sent(1)
    await asyncio.wait_for(_until(lambda: bool(FakeBot.instances)), 2)
    await asyncio.wait_for(FakeBot.instances[0].ready.wait(), 2)

    event(FakeBot.instances[0].kwargs)
    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    with Store(settings.db_path) as store:
        assert store.get_thread(1000).status == status


async def _until(predicate: Any) -> None:
    while not predicate():  # noqa: ASYNC110 - polls a plain list
        await asyncio.sleep(0.005)


async def test_a_failed_startup_stops_the_app_with_exit_1(settings, monkeypatch):
    # Running on without subscriptions would look healthy but relay nothing; exit so that
    # systemd restarts the service.
    async def broken_start(self) -> None:
        raise RuntimeError("startup broke")

    monkeypatch.setattr(app.Bridge, "start", broken_start)

    assert await asyncio.wait_for(app.run(settings, bot_factory=FakeBot), 5) == 1
    assert FakeBot.instances[0].closed.is_set()


def forum_message(message_id: int) -> ForumMessage:
    return ForumMessage(
        guild_id=10,
        forum_channel_id=100,
        thread_id=1000,
        thread_title="質問",
        message_id=message_id,
        author_id=500,
        author_name="Alice",
        content="こんにちは",
        attachments=(),
        is_starter=False,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )


async def test_posts_missed_while_down_are_read_back_before_the_bridge_starts(
    settings, monkeypatch
):
    # Issue #13. The cursors are taken before Discord starts: a live post that arrives
    # before on_ready must not hide the posts missed while the bot was down.
    with Store(settings.db_path) as store:
        store.ensure_thread(thread_id=1000, forum_channel_id=100, guild_id=10, title="質問")
        store.accept_inbound(4000, 1000)
        store.mark_inbound_failed(4000, "e")
    FakeBot.post_before_ready = forum_message(4500)
    order: list[str] = []
    seen: dict[str, Any] = {}

    async def backfill_run(self) -> None:
        order.append("backfill")
        seen["cursors"] = self._cursors
        seen["max_messages"] = self._max_messages
        seen["timeout_s"] = self._timeout_s
        seen["handed"] = self._on_forum_message(forum_message(4200))

    real_start = app.Bridge.start

    async def start(self) -> None:
        order.append("start")
        await real_start(self)

    monkeypatch.setattr(app.Backfill, "run", backfill_run)
    monkeypatch.setattr(app.Bridge, "start", start)
    running = asyncio.create_task(app.run(settings, bot_factory=FakeBot))
    await asyncio.wait_for(_until(lambda: bool(FakeBot.instances)), 2)
    await asyncio.wait_for(FakeBot.instances[0].ready.wait(), 2)

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    assert order == ["backfill", "start"]
    assert seen == {
        "cursors": {1000: 4000},
        "max_messages": 50,
        "timeout_s": 90.0,
        "handed": True,
    }


@pytest.mark.parametrize(
    ("hours", "idle"), [(168.0, timedelta(days=7)), (1.5, timedelta(minutes=90)), (0.0, None)]
)
async def test_the_idle_limit_reaches_the_bridge(settings, monkeypatch, hours, idle):
    seen: dict[str, Any] = {}
    real_bridge = app.Bridge

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return real_bridge(*args, **kwargs)

    monkeypatch.setattr(app, "Bridge", spy)
    FakeBot.start_error = RuntimeError("stop right after the wiring")

    await app.run(replace(settings, subscription_idle_hours=hours), bot_factory=FakeBot)

    assert seen["subscription_idle"] == idle


@pytest.mark.parametrize("seconds", [60.0, 0.0])
async def test_the_stop_reply_wait_reaches_the_bridge(settings, monkeypatch, seconds):
    seen: dict[str, Any] = {}
    real_bridge = app.Bridge

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return real_bridge(*args, **kwargs)

    monkeypatch.setattr(app, "Bridge", spy)
    FakeBot.start_error = RuntimeError("stop right after the wiring")

    await app.run(replace(settings, stop_reply_wait_s=seconds), bot_factory=FakeBot)

    assert seen["timing"].reply_wait_on_stop_s == seconds


# --- replies through a webhook (#19) -----------------------------------------------------


class WebhookBot(FakeBot):
    """A FakeBot whose forum channel (100) has the fake webhook API."""

    forum = FakeForum()

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.user = FakeMember(id=BOT_USER_ID, bot=True)

    def get_channel(self, channel_id: int) -> Any:
        return WebhookBot.forum if channel_id == 100 else None


@pytest.fixture
def webhook_settings(settings: Settings) -> Settings:
    WebhookBot.forum = FakeForum()
    return replace(settings, post_via_webhook=True)


def reply_event(session_id: str) -> dict[str, Any]:
    return {
        "type": "event",
        "event": "message.assistant",
        "seq": 1,
        "session_id": session_id,
        "message_id": "m-reply",
        "payload": {
            "session_id": session_id,
            "message_id": "m-reply",
            "role": "assistant",
            "display_text": "返答",
        },
    }


async def test_with_webhooks_on_replies_are_posted_under_the_muse_name(webhook_settings, fake):
    fake.muse_name = "Mira"
    FakeBot.post_on_ready = forum_post()
    running = asyncio.create_task(app.run(webhook_settings, bot_factory=WebhookBot))
    [sent] = await fake.wait_sent(1)
    session_id = sent["session_id"]
    await fake.wait_subscribed(session_id)

    await fake.push_event(session_id, reply_event(session_id))
    await asyncio.wait_for(_until(lambda: bool(WebhookBot.forum.created[0].sent)), 2)

    [(content, kwargs)] = WebhookBot.forum.created[0].sent
    assert (content, kwargs["username"], kwargs["thread"].id) == ("返答", "Mira", 1000)
    os.kill(os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(running, 5) == 0


async def test_sigterm_waits_for_the_reply_awaited_and_posts_it(webhook_settings, fake):
    FakeBot.post_on_ready = forum_post()
    running = asyncio.create_task(
        app.run(replace(webhook_settings, stop_reply_wait_s=2.0), bot_factory=WebhookBot)
    )
    [sent] = await fake.wait_sent(1)
    session_id = sent["session_id"]
    await fake.wait_subscribed(session_id)

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.sleep(0.1)
    assert not running.done()
    await fake.push_event(session_id, reply_event(session_id))

    assert await asyncio.wait_for(running, 2) == 0
    [(content, _)] = WebhookBot.forum.created[0].sent
    assert content == "返答"
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


async def test_a_second_sigterm_cuts_the_wait_for_replies_short(webhook_settings, fake):
    FakeBot.post_on_ready = forum_post()
    running = asyncio.create_task(
        app.run(replace(webhook_settings, stop_reply_wait_s=30.0), bot_factory=WebhookBot)
    )
    [sent] = await fake.wait_sent(1)
    await fake.wait_subscribed(sent["session_id"])

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.sleep(0.1)
    assert not running.done()
    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 2) == 0
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


class EndingBot(FakeBot):
    """A FakeBot whose client fails on its own once told to (``end``)."""

    end: asyncio.Event

    async def start(self, token: str) -> None:
        with contextlib.suppress(Exception):
            await self.kwargs["on_first_ready"]()
        self.kwargs["on_forum_message"](forum_post())
        self.ready.set()
        await EndingBot.end.wait()
        raise RuntimeError("the gateway went away")


async def test_no_wait_for_replies_once_the_discord_client_ended(settings, fake):
    EndingBot.end = asyncio.Event()
    running = asyncio.create_task(
        app.run(replace(settings, stop_reply_wait_s=30.0), bot_factory=EndingBot)
    )
    [sent] = await fake.wait_sent(1)
    await fake.wait_subscribed(sent["session_id"])

    EndingBot.end.set()

    assert await asyncio.wait_for(running, 2) == 1


async def test_with_webhooks_off_no_webhook_is_touched(settings):
    WebhookBot.forum = FakeForum()
    running = asyncio.create_task(app.run(settings, bot_factory=WebhookBot))
    await asyncio.wait_for(_until(lambda: bool(FakeBot.instances)), 2)
    await asyncio.wait_for(FakeBot.instances[0].ready.wait(), 2)

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    assert WebhookBot.forum.listed == 0


async def test_without_manage_webhooks_the_app_exits_2_with_a_hint(webhook_settings, json_logs):
    WebhookBot.forum.list_errors.append(http_error(discord.Forbidden, 403, 50013))

    code = await asyncio.wait_for(app.run(webhook_settings, bot_factory=WebhookBot), 5)

    assert code == 2
    assert FakeBot.instances[0].closed.is_set()
    hints = [getattr(r, "hint", "") for r in json_logs.records]
    assert any("Manage Webhooks" in hint for hint in hints)
    assert WEBHOOK_TOKEN not in json_logs.text


async def test_a_forum_the_bot_cannot_see_exits_2_with_its_own_hint(
    webhook_settings, json_logs, monkeypatch
):
    async def fetch_channel(self: Any, channel_id: int) -> Any:
        raise http_error(discord.Forbidden, 403, 50001)

    monkeypatch.setattr(WebhookBot, "get_channel", lambda self, channel_id: None)
    monkeypatch.setattr(WebhookBot, "fetch_channel", fetch_channel, raising=False)

    code = await asyncio.wait_for(app.run(webhook_settings, bot_factory=WebhookBot), 5)

    assert code == 2
    hints = [getattr(r, "hint", "") for r in json_logs.records]
    assert any("DISCORD_FORUM_CHANNEL_ID" in hint for hint in hints)
    assert not any("Manage Webhooks" in hint for hint in hints)


@pytest.mark.parametrize("enabled", [False, True])
async def test_the_edit_corrections_setting_reaches_the_bridge(settings, monkeypatch, enabled):
    seen: dict[str, Any] = {}
    real_bridge = app.Bridge

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return real_bridge(*args, **kwargs)

    monkeypatch.setattr(app, "Bridge", spy)
    FakeBot.start_error = RuntimeError("stop right after the wiring")

    await app.run(replace(settings, edit_corrections=enabled), bot_factory=FakeBot)

    assert seen["edit_corrections"] is enabled


@pytest.mark.parametrize("enabled", [False, True])
async def test_the_relay_muse_user_messages_setting_reaches_the_bridge(
    settings, monkeypatch, enabled
):
    seen: dict[str, Any] = {}
    real_bridge = app.Bridge

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return real_bridge(*args, **kwargs)

    monkeypatch.setattr(app, "Bridge", spy)
    FakeBot.start_error = RuntimeError("stop right after the wiring")

    await app.run(replace(settings, relay_muse_user_messages=enabled), bot_factory=FakeBot)

    assert seen["relay_muse_user_messages"] is enabled


@pytest.mark.parametrize("enabled", [False, True])
async def test_the_sync_thread_title_setting_reaches_the_bridge(settings, monkeypatch, enabled):
    seen: dict[str, Any] = {}
    real_bridge = app.Bridge

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return real_bridge(*args, **kwargs)

    monkeypatch.setattr(app, "Bridge", spy)
    FakeBot.start_error = RuntimeError("stop right after the wiring")

    await app.run(replace(settings, sync_thread_title=enabled), bot_factory=FakeBot)

    assert seen["sync_thread_title"] is enabled


async def test_threads_closed_or_deleted_while_down_are_applied_before_the_read_back(
    settings, monkeypatch
):
    # Issue #38: first the thread states, then the backfill, then start (which subscribes).
    with Store(settings.db_path) as store:
        store.ensure_thread(thread_id=1000, forum_channel_id=100, guild_id=10, title="質問")
        store.ensure_thread(thread_id=1001, forum_channel_id=100, guild_id=10, title="別")
        store.set_thread_status(1001, "archived")
    order: list[str] = []
    seen: dict[str, Any] = {}

    async def sync_run(self) -> None:
        order.append("sync")
        seen["ids"] = list(self._thread_ids())
        seen["timeout_s"] = self._timeout_s

    async def backfill_run(self) -> None:
        order.append("backfill")

    real_start = app.Bridge.start

    async def start(self) -> None:
        order.append("start")
        await real_start(self)

    monkeypatch.setattr(app.ThreadStateSync, "run", sync_run)
    monkeypatch.setattr(app.Backfill, "run", backfill_run)
    monkeypatch.setattr(app.Bridge, "start", start)
    running = asyncio.create_task(app.run(settings, bot_factory=FakeBot))
    await asyncio.wait_for(_until(lambda: bool(FakeBot.instances)), 2)
    await asyncio.wait_for(FakeBot.instances[0].ready.wait(), 2)

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    assert order == ["sync", "backfill", "start"]
    assert seen == {"ids": [1000], "timeout_s": 90.0}


# --- the bot's avatar and username (#65) -------------------------------------------------

AVATAR = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16  # synthetic: a magic number and padding


class ProfileBot(WebhookBot):
    """A WebhookBot whose user can be edited."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.user = FakeClientUser()


@pytest.fixture
def avatar_settings(settings: Settings, tmp_path: Path) -> Settings:
    WebhookBot.forum = FakeForum()
    path = tmp_path / "avatar.png"
    path.write_bytes(AVATAR)
    return replace(settings, bot_avatar=str(path), bot_name_from_muse=True)


async def test_the_avatar_and_username_are_applied_after_ready(avatar_settings, fake):
    fake.muse_name = "Mira"
    running = asyncio.create_task(app.run(avatar_settings, bot_factory=ProfileBot))
    await asyncio.wait_for(_until(lambda: bool(FakeBot.instances)), 2)
    user = FakeBot.instances[0].user
    await asyncio.wait_for(_until(lambda: len(user.edits) == 2), 2)

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    assert user.edits == [{"avatar": AVATAR}, {"username": "Mira"}]
    with Store(avatar_settings.db_path) as store:
        assert store.get_state("bot_avatar_sha256") is not None


async def test_without_the_settings_the_profile_is_left_alone(settings, fake):
    running = asyncio.create_task(app.run(settings, bot_factory=ProfileBot))
    await asyncio.wait_for(_until(lambda: bool(FakeBot.instances)), 2)
    await asyncio.wait_for(FakeBot.instances[0].ready.wait(), 2)
    await asyncio.sleep(0.05)

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    assert FakeBot.instances[0].user.edits == []


async def test_a_held_back_profile_change_does_not_hold_up_the_bridge(
    avatar_settings, fake, monkeypatch
):
    # discord.py waits out a rate limit itself; the bridge must start all the same, and
    # stopping must not wait for the change either.
    FakeBot.post_on_ready = forum_post()
    real_init = ProfileBot.__init__

    def hanging_init(self: Any, **kwargs: Any) -> None:
        real_init(self, **kwargs)
        self.user.hang = True

    monkeypatch.setattr(ProfileBot, "__init__", hanging_init)
    running = asyncio.create_task(app.run(avatar_settings, bot_factory=ProfileBot))
    await fake.wait_sent(1)  # the bridge started and relayed the post

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    assert FakeBot.instances[0].user.edits == []


class LateReadyBot(ProfileBot):
    """A ProfileBot whose READY comes only while the app is shutting down."""

    async def start(self, token: str) -> None:
        self.ready.set()
        await self.closed.wait()

    async def close(self) -> None:
        # discord.py may run on_ready while the client is being closed.
        with contextlib.suppress(Exception):
            await self.kwargs["on_first_ready"]()
        await super().close()


async def test_a_ready_after_sigterm_does_not_start_the_profile_change(
    avatar_settings, fake, json_logs
):
    fake.muse_name = "Mira"
    running = asyncio.create_task(app.run(avatar_settings, bot_factory=LateReadyBot))
    await asyncio.wait_for(_until(lambda: bool(FakeBot.instances)), 2)
    await asyncio.wait_for(FakeBot.instances[0].ready.wait(), 2)

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0
    left = [t for t in asyncio.all_tasks() if "ProfileSync.run" in repr(t.get_coro())]
    await asyncio.gather(*left, return_exceptions=True)
    assert left == []  # nothing goes on after the app returned
    assert FakeBot.instances[0].user.edits == []
    assert not [r for r in json_logs.records if r.levelno >= logging.ERROR]


async def test_with_webhooks_on_the_webhook_gets_the_avatar(avatar_settings, fake):
    fake.muse_name = "Mira"
    settings = replace(avatar_settings, post_via_webhook=True)
    running = asyncio.create_task(app.run(settings, bot_factory=ProfileBot))
    await asyncio.wait_for(_until(lambda: bool(WebhookBot.forum.created)), 2)
    [hook] = WebhookBot.forum.created
    await asyncio.wait_for(_until(lambda: hook.avatar == AVATAR), 2)

    os.kill(os.getpid(), signal.SIGTERM)

    assert await asyncio.wait_for(running, 5) == 0


# --- the database belongs to one forum and instance name (#68) ---------------


def _bound_to(settings: Settings, binding: Binding) -> None:
    with Store(settings.db_path) as store:
        store.bind(binding)


@pytest.mark.parametrize(
    "recorded",
    [
        Binding(forum_channel_id=200, instance_name=None),
        Binding(forum_channel_id=200, instance_name="muse-b"),
    ],
)
async def test_a_database_of_another_bridge_exits_2_before_discord(settings, json_logs, recorded):
    _bound_to(settings, recorded)

    code = await app.run(settings, bot_factory=FakeBot)

    assert code == 2
    assert FakeBot.instances == []  # Discord was never reached
    [record] = [r for r in json_logs.records if r.levelno == logging.ERROR]
    assert record.getMessage() == "the database belongs to another forum or instance"
    assert record.recorded_forum_channel_id == recorded.forum_channel_id
    assert record.recorded_instance_name == recorded.instance_name
    assert "BRIDGE_DB_PATH" in record.hint and "BRIDGE_REBIND_FORUM" in record.hint
    assert TOKEN not in json_logs.text
    with Store(settings.db_path) as store:
        assert store.binding() == recorded


@pytest.mark.parametrize(
    ("recorded_name", "current_name"), [("muse-b", None), (None, "muse-a"), ("muse-b", "muse-a")]
)
async def test_only_a_changed_instance_name_exits_2_with_its_own_hint(
    settings, json_logs, recorded_name, current_name
):
    recorded = Binding(forum_channel_id=100, instance_name=recorded_name)
    _bound_to(settings, recorded)

    code = await app.run(replace(settings, instance_name=current_name), bot_factory=FakeBot)

    assert code == 2
    assert FakeBot.instances == []
    [record] = [r for r in json_logs.records if r.levelno == logging.ERROR]
    assert record.getMessage() == "the database belongs to another forum or instance"
    assert record.recorded_instance_name == recorded_name
    assert record.instance_name == current_name
    assert record.hint.startswith("only the instance name differs")
    assert "start once with BRIDGE_REBIND_FORUM=true" in record.hint
    with Store(settings.db_path) as store:
        assert store.binding() == recorded


async def test_a_database_without_a_record_takes_the_settings_and_starts(settings, json_logs):
    with Store(settings.db_path) as store:  # as left by an earlier version: no record
        store.ensure_thread(thread_id=1000, forum_channel_id=100, guild_id=10, title="t")
    FakeBot.start_error = RuntimeError("stop here")

    assert await app.run(settings, bot_factory=FakeBot) == 1  # got as far as Discord

    assert len(FakeBot.instances) == 1
    with Store(settings.db_path) as store:
        assert store.binding() == Binding(forum_channel_id=100, instance_name=None)
    assert any(
        r.getMessage() == "the database is now bound to this forum" for r in json_logs.records
    )


async def test_the_rebind_flag_takes_the_database_over_with_a_warning(settings, json_logs):
    _bound_to(settings, Binding(forum_channel_id=200, instance_name=None))
    rebind = replace(settings, instance_name="muse-a", rebind_forum=True)
    FakeBot.start_error = RuntimeError("stop here")

    assert await app.run(rebind, bot_factory=FakeBot) == 1

    assert len(FakeBot.instances) == 1
    with Store(settings.db_path) as store:
        assert store.binding() == Binding(forum_channel_id=100, instance_name="muse-a")
    [warning] = [r for r in json_logs.records if r.levelno == logging.WARNING]
    assert warning.getMessage() == "the database was bound to this forum again"
    assert warning.recorded_forum_channel_id == 200
    assert "BRIDGE_REBIND_FORUM" in warning.hint


async def test_a_rebind_flag_left_set_warns_even_with_nothing_to_change(settings, json_logs):
    _bound_to(settings, Binding(forum_channel_id=100, instance_name=None))
    FakeBot.start_error = RuntimeError("stop here")

    assert await app.run(replace(settings, rebind_forum=True), bot_factory=FakeBot) == 1

    [warning] = [r for r in json_logs.records if r.levelno == logging.WARNING]
    assert warning.getMessage() == "BRIDGE_REBIND_FORUM is set; remove it"


async def test_a_binding_record_that_cannot_be_read_exits_1_before_discord(settings):
    with Store(settings.db_path) as store:
        store.set_state("binding", "not json")

    assert await app.run(settings, bot_factory=FakeBot) == 1
    assert FakeBot.instances == []


# --- SQLite errors at startup are logged as one JSON line (#74) --------------


def _database_errors(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    errors = [r for r in records if r.levelno == logging.ERROR]
    assert all(r.exc_info is None for r in errors)  # no traceback in the log
    return errors


async def test_a_file_that_is_not_a_database_exits_1_with_a_json_line(settings, json_logs):
    secret = "contents-that-must-never-be-logged"
    settings.db_path.write_text(secret * 200)

    assert await app.run(settings, bot_factory=FakeBot) == 1

    assert FakeBot.instances == []
    [record] = _database_errors(json_logs.records)
    assert record.getMessage() == "could not open the database"
    assert record.error_type == "DatabaseError"
    assert secret not in json_logs.text


async def test_a_locked_database_on_binding_exits_1_with_a_json_line(
    settings, json_logs, monkeypatch
):
    def locked(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "bind", locked)

    assert await app.run(settings, bot_factory=FakeBot) == 1

    assert FakeBot.instances == []
    [record] = _database_errors(json_logs.records)
    assert record.getMessage() == "could not open the database"
    assert record.error_type == "OperationalError"
    assert "database is locked" in record.error


async def test_a_failed_read_of_the_cursors_exits_1_with_a_json_line(
    settings, json_logs, monkeypatch
):
    def failing(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Store, "backfill_cursors", failing)

    assert await app.run(settings, bot_factory=FakeBot) == 1

    assert FakeBot.instances == []  # Discord was never reached
    [record] = _database_errors(json_logs.records)
    assert record.getMessage() == "could not read the database"
    assert record.error_type == "OperationalError"


# --- side chats made in the Muse app (#78) -------------------------------------------------


@pytest.mark.parametrize("enabled", [False, True])
async def test_the_side_chat_sync_settings_reach_the_bridge(settings, monkeypatch, enabled):
    seen: dict[str, Any] = {}
    real_bridge = app.Bridge

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return real_bridge(*args, **kwargs)

    monkeypatch.setattr(app, "Bridge", spy)
    FakeBot.start_error = RuntimeError("stop right after the wiring")

    changed = replace(settings, sync_muse_side_chats=enabled, side_chat_marker="#sync")
    await app.run(changed, bot_factory=FakeBot)

    assert seen["sync_muse_side_chats"] is enabled
    assert seen["side_chat_marker"] == "#sync"


class ForumBot(FakeBot):
    """A FakeBot whose forum channel (100) makes threads; get_channel finds them too."""

    forum = FakeForumChannel()

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.user = FakeMember(id=BOT_USER_ID, bot=True)

    def get_channel(self, channel_id: int) -> Any:
        if channel_id == 100:
            return ForumBot.forum
        return next((t for t in ForumBot.forum.made_threads if t.id == channel_id), None)


async def test_a_marked_side_chat_made_in_the_app_gets_a_thread_and_its_replies(settings, fake):
    ForumBot.forum = FakeForumChannel()
    fake.known_sessions.add("app-chat-1")
    running = asyncio.create_task(
        app.run(replace(settings, sync_muse_side_chats=True), bot_factory=ForumBot)
    )
    main = await fake.wait_subscribed(None, within_s=5)

    await main.push(
        {
            "type": "event",
            "event": "sessions.updated",
            "payload": {
                "session_id": "app-chat-1",
                "session": {
                    "session_id": "app-chat-1",
                    "title": "\N{SLEEPING SYMBOL} 旅行 [discord]",
                    "snippet": "最新",
                    "is_thread": True,
                    "is_primary": False,
                    "archived": False,
                },
            },
        }
    )
    await fake.wait_subscribed("app-chat-1")
    await fake.push_event("app-chat-1", reply_event("app-chat-1"))
    await asyncio.wait_for(_until(lambda: bool(ForumBot.forum.made_threads)), 2)
    [thread] = ForumBot.forum.made_threads
    await asyncio.wait_for(_until(lambda: bool(thread.sent)), 2)

    assert ForumBot.forum.created[0]["name"] == "旅行"
    assert [content for content, _ in thread.sent] == ["返答"]
    os.kill(os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(running, 5) == 0
    with Store(settings.db_path) as store:
        mapping = store.get_thread_by_session("app-chat-1")
        assert mapping is not None
        assert (mapping.thread_id, mapping.origin) == (thread.id, "muse")
