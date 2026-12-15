"""Startup backfill (issue #13): posts made while the bot was down, read back from Discord."""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from muse_discord_bridge.bridge import Backoff, Bridge, Timing
from muse_discord_bridge.discord_io.access import AccessPolicy
from muse_discord_bridge.discord_io.backfill import Backfill
from muse_discord_bridge.discord_io.bot import BridgeBot
from muse_discord_bridge.discord_io.models import ForumMessage, to_forum_message
from muse_discord_bridge.muse.client import MuseClient
from muse_discord_bridge.store import Store
from tests.fakes.fake_discord import (
    BOT_USER_ID,
    FORUM_CHANNEL_ID,
    ROLE_ID,
    USER_ID,
    FakeGuild,
    FakeMember,
    FakeMessage,
    FakeRole,
    FakeThread,
)
from tests.fakes.fake_musegadget import FakeMusegadget
from tests.fakes.fake_port import FakeDiscordPort

NOW = datetime(2026, 1, 3, 12, tzinfo=UTC)
SECRET_BODY = "本文はログに出さない"
ROLE_MEMBER_ID = 503  # allowed by a role: checking a post needs the member looked up

_offsets = itertools.count()


def at(hours_ago: float) -> datetime:
    return NOW - timedelta(hours=hours_ago)


def snowflake(moment: datetime) -> int:
    """A Discord ID for ``moment``; IDs made later for the same moment sort after."""
    return discord.utils.time_snowflake(moment) + next(_offsets) % 4096


def http_error(cls: type[discord.HTTPException], status: int) -> discord.HTTPException:
    return cls(SimpleNamespace(status=status, reason="reason"), "error")


class HistoryThread(FakeThread):
    """A forum thread whose history can be read as discord.py's ``Thread.history`` does."""

    def __init__(self, *, created: datetime, guild: FakeGuild, **kwargs: Any) -> None:
        super().__init__(id=snowflake(created), guild=guild, **kwargs)
        self.archive_timestamp = created
        self.history_errors: deque[BaseException] = deque()
        self.history_reads = 0
        self.hang: asyncio.Event | None = None  # reading waits until it is set
        self.archived = False
        self.locked = False

    def post(
        self, hours_ago: float, *, author: FakeMember | None = None, content: str = "こんにちは"
    ) -> FakeMessage:
        moment = at(hours_ago)
        message = FakeMessage(
            channel=self,
            author=author or FakeMember(id=USER_ID),  # REST gives a plain User: no roles
            content=content,
            created_at=moment,
            id=snowflake(moment),
        )
        self.messages[message.id] = message
        return message

    def starter(self, content: str = "最初の投稿", *, author_id: int = USER_ID) -> FakeMessage:
        """The thread's first post: a forum thread has the ID of its first message."""
        message = FakeMessage(
            channel=self,
            author=FakeMember(id=author_id),
            content=content,
            created_at=discord.utils.snowflake_time(self.id),
            id=self.id,
        )
        self.messages[message.id] = message
        return message

    async def history(  # type: ignore[override]
        self,
        *,
        limit: int | None = 100,
        after: discord.abc.Snowflake | None = None,
        oldest_first: bool | None = None,
    ) -> AsyncIterator[FakeMessage]:
        self.history_reads += 1
        if self.hang is not None:
            await self.hang.wait()
        if self.history_errors:
            raise self.history_errors.popleft()
        messages = sorted(self.messages.values(), key=lambda m: m.id)
        if after is not None:
            messages = [m for m in messages if m.id > after.id]
        if not (after is not None if oldest_first is None else oldest_first):
            messages.reverse()
        for message in messages[:limit]:
            yield message


@dataclass
class FakeForum:
    guild: FakeGuild
    id: int = FORUM_CHANNEL_ID
    threads: list[HistoryThread] = field(default_factory=list)
    archived: list[HistoryThread] = field(default_factory=list)
    archived_errors: deque[BaseException] = field(default_factory=deque)
    archived_listed: int = 0  # archived threads handed out

    def add_thread(
        self, *, created: datetime, archived_at: datetime | None = None
    ) -> HistoryThread:
        thread = HistoryThread(created=created, guild=self.guild)
        if archived_at is None:
            self.threads.append(thread)
        else:
            thread.archive_timestamp = archived_at
            thread.archived = True
            self.archived.append(thread)
            self.archived.sort(key=lambda t: t.archive_timestamp, reverse=True)
        return thread

    async def archived_threads(
        self, *, limit: int | None = 100, before: Any = None
    ) -> AsyncIterator[HistoryThread]:
        if self.archived_errors:
            raise self.archived_errors.popleft()
        for thread in self.archived[:limit]:
            self.archived_listed += 1
            yield thread


class Received:
    """Stands in for Bridge.handle_message: records the posts; False for one seen before."""

    def __init__(self) -> None:
        self.messages: list[ForumMessage] = []

    def __call__(self, msg: ForumMessage) -> bool:
        if any(m.message_id == msg.message_id for m in self.messages):
            return False
        self.messages.append(msg)
        return True

    @property
    def ids(self) -> list[int]:
        return [m.message_id for m in self.messages]


@pytest.fixture
def guild() -> FakeGuild:
    return FakeGuild(
        members={
            USER_ID: FakeMember(id=USER_ID, roles=[]),
            ROLE_MEMBER_ID: FakeMember(id=ROLE_MEMBER_ID, roles=[FakeRole(ROLE_ID)]),
        }
    )


@pytest.fixture
def forum(guild) -> FakeForum:
    return FakeForum(guild=guild)


@pytest.fixture
def received() -> Received:
    return Received()


@pytest.fixture
async def bot(forum, received, monkeypatch) -> AsyncIterator[BridgeBot]:
    async def nothing() -> None:
        pass

    client = BridgeBot(
        forum_channel_id=FORUM_CHANNEL_ID,
        policy=AccessPolicy(user_ids=frozenset({USER_ID}), role_ids=frozenset({ROLE_ID})),
        on_forum_message=received,
        on_first_ready=nothing,
        on_thread_update=lambda thread_id, *, closed: None,
        on_thread_delete=lambda thread_id: None,
    )
    client._connection.user = FakeMember(id=BOT_USER_ID, bot=True)
    monkeypatch.setattr(
        client, "get_channel", lambda channel_id: forum if channel_id == forum.id else None
    )
    yield client
    await client.close()


def make_backfill(
    bot: BridgeBot, received: Callable[[ForumMessage], object], **kwargs: Any
) -> Backfill:
    kwargs.setdefault("cursors", {})
    kwargs.setdefault("max_messages", 50)
    kwargs.setdefault("max_age", timedelta(hours=24))
    kwargs.setdefault("retry", Backoff(0.001, 0.002))
    kwargs.setdefault("max_attempts", 3)
    kwargs.setdefault("timeout_s", 60.0)
    kwargs.setdefault("on_thread_update", lambda thread_id, *, closed: None)
    kwargs.setdefault("now", lambda: NOW)
    return Backfill(bot, forum_channel_id=FORUM_CHANNEL_ID, on_forum_message=received, **kwargs)


# --- what is read -----------------------------------------------------------------------------


async def test_posts_after_the_last_recorded_one_are_handed_over_oldest_first(bot, forum, received):
    thread = forum.add_thread(created=at(30))
    seen = thread.post(4)
    first = thread.post(3, content="一つ目")
    second = thread.post(2, content="二つ目")

    await make_backfill(bot, received, cursors={thread.id: seen.id}).run()

    assert received.ids == [first.id, second.id]
    assert [m.content for m in received.messages] == ["一つ目", "二つ目"]
    assert received.messages[0].thread_id == thread.id


def thread_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "read a thread back"]


async def test_posts_older_than_the_age_bound_are_skipped_and_counted(bot, forum, received, caplog):
    caplog.set_level(logging.INFO)
    thread = forum.add_thread(created=at(40))
    seen = thread.post(30)
    thread.post(26)
    thread.post(25)
    recent = thread.post(2)

    await make_backfill(bot, received, cursors={thread.id: seen.id}).run()

    assert received.ids == [recent.id]
    [record] = thread_logs(caplog)
    assert record.levelno == logging.INFO
    assert (record.thread_id, record.relayed, record.too_old) == (thread.id, 1, 2)


async def test_only_the_newest_posts_up_to_the_limit_are_handed_over(bot, forum, received, caplog):
    caplog.set_level(logging.INFO)
    thread = forum.add_thread(created=at(10))
    seen = thread.post(9)
    thread.post(3)
    newer = thread.post(2)
    newest = thread.post(1)

    await make_backfill(bot, received, cursors={thread.id: seen.id}, max_messages=2).run()

    assert received.ids == [newer.id, newest.id]
    [record] = thread_logs(caplog)
    assert (record.relayed, record.more_left) == (2, True)


async def test_zero_max_messages_reads_nothing(bot, forum, received):
    thread = forum.add_thread(created=at(10))
    seen = thread.post(9)
    thread.post(1)

    await make_backfill(bot, received, cursors={thread.id: seen.id}, max_messages=0).run()

    assert received.ids == []
    assert thread.history_reads == 0


# --- the same checks as a live post -----------------------------------------------------------


async def test_posts_read_back_pass_the_same_checks_as_live_ones(
    bot, forum, guild, received, caplog
):
    # Including the allowlist (#29), with the author looked up as a member first.
    caplog.set_level(logging.DEBUG)
    guild.members[501] = FakeMember(id=501, roles=[])
    thread = forum.add_thread(created=at(10))
    seen = thread.post(9)
    thread.post(5, author=FakeMember(id=BOT_USER_ID, bot=True), content=SECRET_BODY)  # a reply
    thread.post(4, author=FakeMember(id=777, bot=True), content=SECRET_BODY)
    thread.post(3, author=FakeMember(id=501), content=SECRET_BODY)  # not on the list
    thread.post(2, author=FakeMember(id=502), content=SECRET_BODY)  # left the server
    allowed = thread.post(1)

    await make_backfill(bot, received, cursors={thread.id: seen.id}).run()

    assert received.ids == [allowed.id]
    refused = [r for r in caplog.records if r.getMessage() == "not relaying a post read back"]
    assert [(r.levelno, r.author_id, r.reason) for r in refused] == [
        (logging.DEBUG, BOT_USER_ID, "own_message"),
        (logging.DEBUG, 777, "bot_author"),
        (logging.INFO, 501, "author_not_allowed"),
        (logging.INFO, 502, "author_left"),
    ]
    assert SECRET_BODY not in caplog.text


async def test_each_author_is_looked_up_once_per_run(bot, forum, guild, received):
    # Without the members intent every lookup is a request; a busy thread has few authors.
    author = FakeMember(id=ROLE_MEMBER_ID)
    for created in (at(6), at(5)):
        thread = forum.add_thread(created=created)
        thread.starter(author_id=ROLE_MEMBER_ID)
        thread.post(4, author=author)
        thread.post(3, author=FakeMember(id=USER_ID))  # allowed by ID: not looked up

    await make_backfill(bot, received).run()

    assert len(received.ids) == 6
    assert guild.fetched == [ROLE_MEMBER_ID]


# --- which threads ----------------------------------------------------------------------------


def finished_log(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    [record] = [r for r in caplog.records if r.getMessage() == "backfill finished"]
    return record


async def test_a_new_thread_is_read_from_its_first_post(bot, forum, received):
    # Created while the bot was down: the bridge has no mapping and no cursor for it.
    thread = forum.add_thread(created=at(3))
    first = thread.starter()
    reply = thread.post(2)

    await make_backfill(bot, received).run()

    assert received.ids == [first.id, reply.id]
    assert received.messages[0].is_starter is True


async def test_an_unknown_thread_begun_before_the_age_bound_is_left_alone(
    bot, forum, received, caplog
):
    # Say, a thread from before the bridge was set up: relaying its tail would lack context.
    caplog.set_level(logging.INFO)
    thread = forum.add_thread(created=at(30))
    thread.starter()
    thread.post(1)

    await make_backfill(bot, received).run()

    assert received.ids == []
    assert thread.history_reads == 0
    record = finished_log(caplog)
    assert (record.threads, record.old_threads, record.relayed) == (0, 1, 0)


async def test_recently_archived_threads_are_read_too(bot, forum, received, caplog):
    # A post while the bot was down, then the thread was archived (by hand or for inactivity).
    caplog.set_level(logging.INFO)
    archived = forum.add_thread(created=at(20), archived_at=at(1))
    seen = archived.post(19)
    missed = archived.post(3)
    for hours in (30, 40):  # archived before the age bound: nothing newer can be in them
        old = forum.add_thread(created=at(50), archived_at=at(hours))
        old.post(hours + 1)

    await make_backfill(bot, received, cursors={archived.id: seen.id}).run()

    assert received.ids == [missed.id]
    assert forum.archived_listed == 2  # the listing stops at the first one too old
    record = finished_log(caplog)
    assert (record.threads, record.relayed) == (1, 1)


# --- Discord errors -------------------------------------------------------------------------


def warnings_of(caplog: pytest.LogCaptureFixture, message: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == message and r.levelno == logging.WARNING]


@pytest.mark.parametrize(
    "error", [http_error(discord.Forbidden, 403), http_error(discord.NotFound, 404)]
)
async def test_a_thread_discord_refuses_to_show_is_skipped_with_a_warning(
    bot, forum, received, caplog, error
):
    caplog.set_level(logging.INFO)
    hidden = forum.add_thread(created=at(5))
    hidden.starter()
    hidden.history_errors.append(error)
    other = forum.add_thread(created=at(4))
    first = other.starter()

    await make_backfill(bot, received).run()

    assert received.ids == [first.id]
    assert hidden.history_reads == 1  # not retried
    [warning] = warnings_of(caplog, "could not read a thread back")
    assert warning.thread_id == hidden.id


async def test_a_transient_error_is_retried(bot, forum, received):
    thread = forum.add_thread(created=at(5))
    first = thread.starter()
    thread.history_errors.extend(
        [http_error(discord.DiscordServerError, 503), OSError("connection reset")]
    )

    await make_backfill(bot, received).run()

    assert received.ids == [first.id]
    assert thread.history_reads == 3


async def test_a_transient_error_while_checking_the_author_is_retried(
    bot, forum, guild, received, monkeypatch
):
    thread = forum.add_thread(created=at(5))
    first = thread.starter(author_id=ROLE_MEMBER_ID)
    lookup = guild.fetch_member
    errors = [http_error(discord.DiscordServerError, 500)]

    async def fetch_member(member_id: int) -> FakeMember:
        if errors:
            raise errors.pop()
        return await lookup(member_id)

    monkeypatch.setattr(guild, "fetch_member", fetch_member)

    await make_backfill(bot, received).run()

    assert received.ids == [first.id]


async def test_when_discord_stays_unreachable_the_rest_is_given_up(bot, forum, received, caplog):
    caplog.set_level(logging.INFO)
    first = forum.add_thread(created=at(5))
    first.starter()
    first.history_errors.extend([http_error(discord.DiscordServerError, 503)] * 3)
    second = forum.add_thread(created=at(4))
    second.starter()

    await make_backfill(bot, received, max_attempts=3).run()

    assert received.ids == []
    assert (first.history_reads, second.history_reads) == (3, 0)
    [warning] = warnings_of(caplog, "could not read a thread back")
    assert warning.attempt == 3
    [given_up] = warnings_of(caplog, "giving up the backfill")
    assert given_up.threads_left == 1


async def test_archived_threads_that_cannot_be_listed_do_not_stop_the_rest(
    bot, forum, received, caplog
):
    caplog.set_level(logging.INFO)
    forum.archived_errors.append(http_error(discord.Forbidden, 403))
    thread = forum.add_thread(created=at(5))
    first = thread.starter()

    await make_backfill(bot, received).run()

    assert received.ids == [first.id]
    assert len(warnings_of(caplog, "could not list the archived threads")) == 1


async def test_listing_archived_threads_is_retried_after_a_transient_error(bot, forum, received):
    forum.archived_errors.append(http_error(discord.DiscordServerError, 502))
    thread = forum.add_thread(created=at(5), archived_at=at(1))
    first = thread.starter()

    await make_backfill(bot, received).run()

    assert received.ids == [first.id]


async def test_a_forum_the_bot_cannot_see_is_a_warning(bot, received, caplog, monkeypatch):
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: None)

    await make_backfill(bot, received).run()

    assert received.ids == []
    assert len(warnings_of(caplog, "the forum channel is not visible; nothing read back")) == 1


async def test_an_unexpected_error_is_logged_and_does_not_stop_startup(
    bot, forum, received, caplog
):
    thread = forum.add_thread(created=at(5))
    thread.history_errors.append(RuntimeError("a bug"))

    await make_backfill(bot, received).run()  # does not raise

    assert any(
        r.getMessage() == "backfill broke" and r.levelno == logging.ERROR for r in caplog.records
    )


# --- stopping -------------------------------------------------------------------------------


async def test_a_stop_ends_a_retry_wait_at_once(bot, forum, received):
    stopping = asyncio.Event()
    thread = forum.add_thread(created=at(5))
    thread.starter()
    thread.history_errors.append(http_error(discord.DiscordServerError, 503))
    later = forum.add_thread(created=at(4))
    later.starter()
    backfill = make_backfill(bot, received, retry=Backoff(30.0, 30.0), stopping=stopping)

    running = asyncio.create_task(backfill.run())
    await asyncio.sleep(0.01)
    stopping.set()

    await asyncio.wait_for(running, 1)
    assert received.ids == []
    assert (thread.history_reads, later.history_reads) == (1, 0)


async def test_nothing_is_read_once_stopping(bot, forum, received):
    stopping = asyncio.Event()
    stopping.set()
    thread = forum.add_thread(created=at(5))
    thread.starter()

    await make_backfill(bot, received, stopping=stopping).run()

    assert thread.history_reads == 0


# --- the time limit ---------------------------------------------------------------------------


async def test_a_backfill_that_takes_too_long_is_cut_short(bot, forum, received, caplog):
    # Startup waits for the backfill, so it must not wait forever (rate limits, slow REST).
    caplog.set_level(logging.INFO)
    first = forum.add_thread(created=at(6))
    starter = first.starter()
    slow = forum.add_thread(created=at(5))
    slow.starter()
    slow.hang = asyncio.Event()
    forum.add_thread(created=at(4)).starter()

    await asyncio.wait_for(make_backfill(bot, received, timeout_s=0.05).run(), 2)

    assert received.ids == [starter.id]
    [warning] = warnings_of(caplog, "backfill took too long; the rest is left unread")
    assert warning.threads_left == 2


@pytest.fixture
async def store(tmp_path) -> AsyncIterator[Store]:
    with Store(tmp_path / "bridge.sqlite3") as s:
        yield s


@pytest.fixture
async def real_bridge(store) -> AsyncIterator[tuple[Bridge, FakeMusegadget, FakeDiscordPort]]:
    """The bridge core over a fake Muse service and a fake DiscordPort; stopped at the end."""
    port = FakeDiscordPort()
    async with FakeMusegadget() as fake:
        muse = MuseClient(fake.path, ack_timeout_s=0.5, connect_timeout_s=0.5, ready_timeout_s=0.5)
        fast = Timing(
            send_retry=Backoff(0.001, 0.002),
            resubscribe=Backoff(0.001, 0.002),
            shutdown_grace_s=0.5,
        )
        bridge = Bridge(store, muse, port, send_max_attempts=3, timing=fast)
        try:
            yield bridge, fake, port
        finally:
            await bridge.stop()


async def test_posts_handed_over_before_a_time_out_go_after_the_pending_ones(
    bot, forum, store, real_bridge
):
    # What was handed over stays held, and start() sends it after the last run's rows.
    bridge, fake, port = real_bridge
    thread = forum.add_thread(created=at(10))
    left_over = thread.post(9, content="前回の残り")
    missed = thread.post(2, content="止まっていた間の投稿")
    slow = forum.add_thread(created=at(5))
    slow.starter()
    slow.hang = asyncio.Event()
    port.messages[left_over.id] = to_forum_message(left_over)  # read again by start()
    store.ensure_thread(
        thread_id=thread.id,
        forum_channel_id=FORUM_CHANNEL_ID,
        guild_id=thread.guild.id,
        title=thread.name,
    )
    store.accept_inbound(left_over.id, thread.id)
    backfill = make_backfill(
        bot, bridge.handle_message, cursors=store.last_inbound_ids(), timeout_s=0.05
    )

    await backfill.run()
    await bridge.start()

    sent = await fake.wait_sent(2)
    assert [r["message"].rsplit("\n", 1)[-1] for r in sent] == [
        "前回の残り",
        "止まっていた間の投稿",
    ]
    assert store.get_inbound(missed.id) is not None


# --- closed threads ---------------------------------------------------------------------------


@pytest.mark.parametrize("closed_by", ["archived", "locked"])
async def test_posts_of_a_closed_thread_are_handed_over_then_the_thread_reported_closed(
    bot, forum, received, closed_by
):
    # As live (#18): a reply in a closed thread is not followed. The post still goes.
    if closed_by == "archived":
        thread = forum.add_thread(created=at(10), archived_at=at(1))
    else:
        thread = forum.add_thread(created=at(10))
        thread.locked = True
    starter = thread.starter()
    open_thread = forum.add_thread(created=at(9))
    open_thread.starter()
    events: list[tuple[str, int, bool]] = []

    def on_thread_update(thread_id: int, *, closed: bool) -> None:
        events.append(("update", thread_id, closed))

    def on_forum_message(msg: ForumMessage) -> bool:
        events.append(("post", msg.message_id, False))
        return received(msg)

    await make_backfill(bot, on_forum_message, on_thread_update=on_thread_update).run()

    assert ("post", starter.id, False) in events
    updates = [e for e in events if e[0] == "update"]
    assert updates == [("update", thread.id, True)]
    assert events.index(("post", starter.id, False)) < events.index(updates[0])


async def test_a_closed_thread_with_nothing_new_is_not_reported(bot, forum, received):
    thread = forum.add_thread(created=at(10), archived_at=at(1))
    seen = thread.post(9)
    events: list[int] = []

    await make_backfill(
        bot,
        received,
        cursors={thread.id: seen.id},
        on_thread_update=lambda thread_id, *, closed: events.append(thread_id),
    ).run()

    assert events == []


async def test_a_post_read_back_from_an_archived_thread_is_sent_but_not_followed(
    bot, forum, store, real_bridge
):
    bridge, fake, _ = real_bridge
    thread = forum.add_thread(created=at(10), archived_at=at(1))
    missed = thread.post(2, content="アーカイブ前の投稿")
    store.ensure_thread(
        thread_id=thread.id,
        forum_channel_id=FORUM_CHANNEL_ID,
        guild_id=thread.guild.id,
        title=thread.name,
    )
    store.accept_inbound(thread.post(9).id, thread.id)
    store.set_thread_status(thread.id, "archived")
    backfill = make_backfill(
        bot,
        bridge.handle_message,
        cursors=store.last_inbound_ids(),
        on_thread_update=bridge.handle_thread_update,
    )

    await backfill.run()
    await bridge.start()

    [sent] = await fake.wait_sent(1)
    assert sent["message"].rsplit("\n", 1)[-1] == "アーカイブ前の投稿"
    async with asyncio.timeout(2):
        while store.get_inbound(missed.id).state != "sent":  # noqa: ASYNC110 - polls the store
            await asyncio.sleep(0.002)
    await asyncio.sleep(0.02)
    assert store.get_thread(thread.id).status == "archived"
    assert [r for r in fake.requests if r.get("op") == "subscribe_chat"] == []
