"""app.run: wiring, signals, exit codes. Discord is replaced by a fake client class."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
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
from muse_discord_bridge.store import Store
from tests.fakes.fake_musegadget import FakeMusegadget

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
