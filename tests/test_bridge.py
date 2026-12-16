"""Integration tests of the bridge core: FakeMusegadget on a real Unix socket, a fake Discord."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import stat
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from muse_discord_bridge.bridge import (
    Backoff,
    Bridge,
    DiscordError,
    Refused,
    Timing,
    chunk_nonce,
)
from muse_discord_bridge.discord_io.formatting import format_for_muse, format_muse_user_message
from muse_discord_bridge.discord_io.models import ForumMessage
from muse_discord_bridge.muse.client import MuseClient
from muse_discord_bridge.store import Store, text_sha256
from muse_discord_bridge.typing_indicator import TypingIndicator
from tests.fakes.fake_musegadget import FakeMusegadget, NoReply, Reply, ack, fail
from tests.fakes.fake_musegadget import SubscribeScript as FakeSubscribeScript
from tests.fakes.fake_port import FakeDiscordPort, Post
from tests.fakes.manual_clock import ManualClock

GUILD_ID = 10
FORUM_ID = 100
THREAD_ID = 1000
OTHER_THREAD_ID = 2000

FAST = Timing(
    send_retry=Backoff(0.001, 0.002),
    resubscribe=Backoff(0.001, 0.002),
    post_retry=Backoff(0.001, 0.002),
    healthy_after_s=0.05,
    post_max_attempts=3,
    shutdown_grace_s=0.5,
    idle_check_s=0.002,
    subscribe_give_up_min_s=0.0,
    reply_wait_on_stop_s=0.0,  # the tests that wait for replies on stop set their own
)

_message_ids = itertools.count(5001)


def forum_message(
    thread_id: int = THREAD_ID,
    *,
    message_id: int | None = None,
    content: str = "こんにちは",
    title: str = "質問スレッド",
    is_starter: bool = False,
) -> ForumMessage:
    return ForumMessage(
        guild_id=GUILD_ID,
        forum_channel_id=FORUM_ID,
        thread_id=thread_id,
        thread_title=title,
        message_id=next(_message_ids) if message_id is None else message_id,
        author_id=500,
        author_name="Alice",
        content=content,
        attachments=(),
        is_starter=is_starter,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )


_seqs = itertools.count(1)


def reply_event(session_id: str, message_id: str, text: str) -> dict[str, Any]:
    """A final assistant row as the service streams it (design 3.3)."""
    return {
        "type": "event",
        "event": "message.assistant",
        "seq": next(_seqs),
        "session_id": session_id,
        "message_id": message_id,
        "payload": {
            "session_id": session_id,
            "message_id": message_id,
            "role": "assistant",
            "display_text": text,
        },
    }


async def wait_until(predicate: Callable[[], bool], within_s: float = 2.0) -> None:
    async with asyncio.timeout(within_s):
        while not predicate():  # noqa: ASYNC110 - polls the store, which has no events
            await asyncio.sleep(0.002)


@pytest.fixture
async def fake() -> AsyncIterator[FakeMusegadget]:
    async with FakeMusegadget() as server:
        yield server


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "bridge.sqlite3"


@pytest.fixture
def store(db_path: Path) -> Iterator[Store]:
    with Store(db_path) as s:
        yield s


@pytest.fixture
def port() -> FakeDiscordPort:
    return FakeDiscordPort()


def make_bridge(fake: FakeMusegadget, store: Store, port: FakeDiscordPort, **kwargs: Any) -> Bridge:
    muse = MuseClient(fake.path, ack_timeout_s=0.5, connect_timeout_s=0.5, ready_timeout_s=0.5)
    kwargs.setdefault("timing", FAST)
    kwargs.setdefault("send_max_attempts", 3)
    return Bridge(store, muse, port, **kwargs)


@pytest.fixture
async def bridge(fake, store, port) -> AsyncIterator[Bridge]:
    b = make_bridge(fake, store, port)
    await b.start()
    yield b
    await b.stop()


def outbound_state(store: Store, muse_message_id: str) -> str | None:
    record = store.get_outbound(muse_message_id)
    return None if record is None else record.state


def session_of(store: Store, thread_id: int = THREAD_ID) -> str:
    mapping = store.get_thread(thread_id)
    assert mapping is not None
    return mapping.session_id


# --- backoff --------------------------------------------------------------------------------


def test_backoff_doubles_from_the_first_delay_up_to_the_cap_with_jitter():
    backoff = Backoff(1.0, 30.0)
    assert [backoff.delay(n, random=lambda: 0.999999) for n in (1, 2, 3, 6, 7)] == pytest.approx(
        [1.0, 2.0, 4.0, 30.0, 30.0], rel=1e-5
    )
    # Jitter takes off up to half the delay.
    assert backoff.delay(3, random=lambda: 0.0) == 2.0


# --- Discord -> Muse -> Discord -----------------------------------------------------------


async def test_a_new_thread_is_sent_then_subscribed_and_the_reply_posted_back(
    fake, store, port, bridge
):
    msg = forum_message(is_starter=True)

    assert bridge.handle_message(msg) is True

    sent = await fake.wait_sent(1)
    session = session_of(store)
    assert sent == [{"message": format_for_muse(msg), "session_id": session}]
    sub = await fake.wait_subscribed(session)
    # A new side chat can only be subscribed to once a send to it went through.
    assert [r.get("op") for r in fake.requests] == [None, "subscribe_chat"]
    record = store.get_inbound(msg.message_id)
    assert record is not None and record.state == "sent"
    assert record.muse_message_id == "fake-msg-1"

    await sub.push(reply_event(session, "a-1", "お返事です"))

    posts = await port.wait_posts(1)
    assert posts == [Post(THREAD_ID, "お返事です", posts[0].message_id)]
    assert posts[0].username is None
    await wait_until(lambda: outbound_state(store, "a-1") == "posted")
    assert store.get_outbound("a-1").discord_message_ids == [posts[0].message_id]


async def test_a_second_post_in_the_thread_reuses_its_side_chat(fake, store, port, bridge):
    bridge.handle_message(forum_message(is_starter=True))
    await fake.wait_sent(1)
    session = session_of(store)
    await fake.wait_subscribed(session)

    bridge.handle_message(forum_message(content="2 通目"))

    sent = await fake.wait_sent(2)
    assert sent[1]["session_id"] == session
    await asyncio.sleep(0.02)
    # Still one subscription: the second send does not open another.
    assert len(fake.subscriptions(session)) == 1
    assert [r.get("op") for r in fake.requests].count("subscribe_chat") == 1


async def test_the_same_discord_message_is_sent_once(fake, store, port, bridge):
    msg = forum_message()
    assert bridge.handle_message(msg) is True
    await fake.wait_sent(1)

    assert bridge.handle_message(msg) is False

    await asyncio.sleep(0.02)
    assert len(fake.sent) == 1


async def test_a_post_in_an_archived_thread_makes_its_mapping_active_again(
    fake, store, port, bridge
):
    bridge.handle_message(forum_message())
    await fake.wait_sent(1)
    store.set_thread_status(THREAD_ID, "archived")

    bridge.handle_message(forum_message())

    assert store.get_thread(THREAD_ID).status == "active"
    await fake.wait_sent(2)


async def test_replayed_events_do_not_post_a_reply_twice(fake, store, port, bridge):
    bridge.handle_message(forum_message())
    await fake.wait_sent(1)
    session = session_of(store)
    sub = await fake.wait_subscribed(session)
    event = reply_event(session, "a-1", "一度だけ")
    await sub.push(event)
    await port.wait_posts(1)

    # The service reconnects; the new subscription replays the same reply.
    fake.script_subscribe(session, FakeSubscribeScript(replay=(event,)))
    await fake.end_subscriptions(session)
    await wait_until(lambda: [r.get("op") for r in fake.requests].count("subscribe_chat") == 2)
    await fake.wait_subscribed(session)
    await asyncio.sleep(0.02)

    assert [p.content for p in port.posts] == ["一度だけ"]


async def test_user_messages_echoed_by_the_side_chat_are_not_posted(fake, store, port, bridge):
    bridge.handle_message(forum_message())
    await fake.wait_sent(1)
    session = session_of(store)
    sub = await fake.wait_subscribed(session)
    echo = reply_event(session, "u-1", "[Discord] ...")
    echo["event"] = "message.user"
    echo["payload"]["role"] = "user"

    await sub.push(echo)
    await sub.push(reply_event(session, "a-2", "返答"))

    await port.wait_posts(1)
    await asyncio.sleep(0.02)
    assert [p.content for p in port.posts] == ["返答"]


# --- the retry table (design 10) ----------------------------------------------------------


async def test_a_send_that_surely_did_not_go_is_retried_until_it_goes(fake, store, port, bridge):
    fake.script_send(fail("not connected to the Muse"), fail(status=503))
    msg = forum_message()

    bridge.handle_message(msg)

    await fake.wait_sent(3)
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")
    record = store.get_inbound(msg.message_id)
    assert record.attempts == 3
    assert port.reactions == []
    await fake.wait_subscribed(session_of(store))


async def test_retries_stop_at_the_limit_and_the_post_gets_a_warning(fake, store, port, bridge):
    fake.script_send(*[fail("not connected to the Muse")] * 3)
    msg = forum_message()

    bridge.handle_message(msg)

    reactions = await port.wait_reactions(1)
    assert reactions == [(THREAD_ID, msg.message_id, "⚠️")]
    record = store.get_inbound(msg.message_id)
    assert (record.state, record.attempts) == ("failed", 3)
    assert len(fake.sent) == 3
    # Nothing reached the Muse, so the side chat does not exist: no subscription.
    assert "subscribe_chat" not in [r.get("op") for r in fake.requests]


async def test_a_rejected_send_fails_at_once_with_a_warning(fake, store, port, bridge):
    fake.script_send(fail(status=400))
    msg = forum_message()

    bridge.handle_message(msg)

    await port.wait_reactions(1)
    record = store.get_inbound(msg.message_id)
    assert (record.state, record.attempts) == ("failed", 1)
    assert len(fake.sent) == 1


async def test_a_send_that_may_have_gone_is_unknown_never_resent_and_warned(
    fake, store, port, bridge
):
    fake.script_send(NoReply())  # the ack never comes: ack_timeout_s runs out
    msg = forum_message()

    bridge.handle_message(msg)

    await port.wait_reactions(1)
    assert store.get_inbound(msg.message_id).state == "unknown"
    assert len(fake.sent) == 1
    # It may have reached the Muse, so the side chat is followed.
    fake.known_sessions.add(session_of(store))
    await fake.wait_subscribed(session_of(store))


async def test_a_failed_warning_reaction_does_not_stop_the_queue(fake, store, port, bridge):
    async def broken(*args):
        raise RuntimeError("discord is down")

    port.add_reaction = broken
    fake.script_send(fail(status=400))
    first, second = forum_message(), forum_message()

    bridge.handle_message(first)
    bridge.handle_message(second)

    await wait_until(lambda: store.get_inbound(second.message_id).state == "sent")
    assert store.get_inbound(first.message_id).state == "failed"


# --- ordering -----------------------------------------------------------------------------


async def test_posts_keep_their_order_within_a_thread_while_threads_run_in_parallel(
    fake, store, port, bridge
):
    # The first send of thread A is slow; thread B must not wait for it, and A's
    # second post must not overtake its first.
    fake.script_send(Reply(ack("slow").body, delay=0.2))
    a1 = forum_message(THREAD_ID, content="A1")
    a2 = forum_message(THREAD_ID, content="A2")
    b1 = forum_message(OTHER_THREAD_ID, content="B1")

    bridge.handle_message(a1)
    await fake.wait_sent(1)
    bridge.handle_message(a2)
    bridge.handle_message(b1)

    await wait_until(lambda: store.get_inbound(b1.message_id).state == "sent")
    assert store.get_inbound(a1.message_id).state == "sending"
    assert store.get_inbound(a2.message_id).state == "pending"
    await wait_until(lambda: store.get_inbound(a2.message_id).state == "sent")
    contents = [r["message"].rsplit("\n", 1)[-1] for r in fake.sent]
    assert contents == ["A1", "B1", "A2"]


# --- posting to Discord -------------------------------------------------------------------


async def subscribed(fake, store, bridge, thread_id: int = THREAD_ID):
    """Send one post so the thread has a live subscription; return it and the session."""
    bridge.handle_message(forum_message(thread_id))
    await wait_until(lambda: store.get_thread(thread_id) is not None)
    session = session_of(store, thread_id)
    return await fake.wait_subscribed(session), session


async def test_a_long_reply_is_posted_in_chunks_with_each_recorded(fake, store, port, bridge):
    sub, session = await subscribed(fake, store, bridge)
    text = "\n\n".join(["あ" * 1500, "い" * 1500, "う" * 1500])

    await sub.push(reply_event(session, "a-1", text))

    posts = await port.wait_posts(3)
    assert [p.content for p in posts] == ["あ" * 1500, "い" * 1500, "う" * 1500]
    await wait_until(lambda: outbound_state(store, "a-1") == "posted")
    assert store.get_outbound("a-1").discord_message_ids == [p.message_id for p in posts]


async def test_a_transient_discord_error_is_retried(fake, store, port, bridge):
    sub, session = await subscribed(fake, store, bridge)
    port.script_post(DiscordError("503 Service Unavailable", permanent=False))

    await sub.push(reply_event(session, "a-1", "返答"))

    await port.wait_posts(1)
    await wait_until(lambda: outbound_state(store, "a-1") == "posted")
    assert store.get_outbound("a-1").attempts == 1


async def test_a_retried_chunk_carries_the_same_nonce_so_discord_posts_it_once(
    fake, store, port, bridge
):
    # A post that timed out may have gone through; Discord drops a second message with the
    # same nonce (enforce_nonce).
    sub, session = await subscribed(fake, store, bridge)
    port.script_post(DiscordError("503", permanent=False))
    text = "\n\n".join(["あ" * 1500, "い" * 1500])

    await sub.push(reply_event(session, "a-1", text))

    posts = await port.wait_posts(2)
    first_try, retry, second = port.nonces
    assert first_try == retry == posts[0].nonce
    assert second == posts[1].nonce != first_try
    assert all(0 < len(n) <= 25 for n in port.nonces)


async def test_an_unexpected_error_while_posting_is_retried_like_a_transient_one(
    fake, store, port, bridge
):
    sub, session = await subscribed(fake, store, bridge)
    port.script_post(RuntimeError("unexpected"))

    await sub.push(reply_event(session, "a-1", "返答"))

    await port.wait_posts(1)
    await wait_until(lambda: outbound_state(store, "a-1") == "posted")
    assert store.get_outbound("a-1").attempts == 1


async def test_transient_discord_errors_give_up_at_the_limit(fake, store, port, bridge):
    sub, session = await subscribed(fake, store, bridge)
    port.script_post(*[DiscordError("503", permanent=False)] * FAST.post_max_attempts)

    await sub.push(reply_event(session, "a-1", "返答"))

    await wait_until(lambda: outbound_state(store, "a-1") == "failed")
    assert port.posts == []


async def test_a_permanent_discord_error_fails_the_reply_at_once(fake, store, port, bridge):
    sub, session = await subscribed(fake, store, bridge)
    port.script_post(DiscordError("403 Forbidden", permanent=True))

    await sub.push(reply_event(session, "a-1", "返答"))
    await sub.push(reply_event(session, "a-2", "次の返答"))

    await port.wait_posts(1)
    assert [p.content for p in port.posts] == ["次の返答"]
    assert outbound_state(store, "a-1") == "failed"
    assert store.get_outbound("a-1").attempts == 0


async def test_slow_discord_posting_does_not_stall_the_subscription(fake, store, port, bridge):
    # The service drops a subscriber that does not read for a while; posting must not block
    # reading.
    sub, session = await subscribed(fake, store, bridge)
    port.hold_posts()

    await sub.push(reply_event(session, "a-1", "一つ目"))
    await port.wait_posting(1)
    for n in range(2, 6):
        await sub.push(reply_event(session, f"a-{n}", f"{n} 番目"))

    # Every reply was read and recorded while the first post is still stuck.
    await wait_until(lambda: store.get_outbound("a-5") is not None)
    assert sub.open
    port.release_posts()
    posts = await port.wait_posts(5)
    assert [p.content for p in posts] == ["一つ目", "2 番目", "3 番目", "4 番目", "5 番目"]


# --- corrections (#16) --------------------------------------------------------------------


@pytest.fixture
async def editing(fake, store, port) -> AsyncIterator[Bridge]:
    """A bridge with BRIDGE_EDIT_CORRECTIONS on."""
    b = make_bridge(fake, store, port, edit_corrections=True)
    await b.start()
    yield b
    await b.stop()


async def test_corrections_are_not_edited_unless_turned_on(fake, store, port, bridge, caplog):
    caplog.set_level(logging.DEBUG)
    sub, session = await subscribed(fake, store, bridge)
    await sub.push(reply_event(session, "a-1", "最初"))
    await wait_until(lambda: outbound_state(store, "a-1") == "posted")

    await sub.push(reply_event(session, "a-1", "直した"))
    await sub.push(reply_event(session, "a-2", "次の返答"))

    await wait_until(lambda: outbound_state(store, "a-2") == "posted")
    assert port.edits == []
    assert store.get_outbound("a-1").text_sha256 == text_sha256("最初")
    assert any(r.getMessage() == "not editing a corrected reply" for r in caplog.records)


A = "あ" * 1500
I = "い" * 1500  # noqa: E741
U = "う" * 1500


def shown(port: FakeDiscordPort, store: Store, muse_message_id: str) -> list[str]:
    """What the reply's recorded Discord messages show now."""
    record = store.get_outbound(muse_message_id)
    assert record is not None
    return [port.shown[i] for i in record.discord_message_ids if i in port.shown]


async def posted_reply(sub, store, port, session: str, text: str, key: str = "a-1") -> list[int]:
    await sub.push(reply_event(session, key, text))
    await wait_until(lambda: outbound_state(store, key) == "posted")
    return store.get_outbound(key).discord_message_ids


async def wait_text(store: Store, key: str, text: str) -> None:
    def shows() -> bool:
        record = store.get_outbound(key)
        return record is not None and record.text_sha256 == text_sha256(text)

    await wait_until(shows)


async def test_a_corrected_reply_is_edited_in_place(fake, store, port, editing):
    sub, session = await subscribed(fake, store, editing)
    [first] = await posted_reply(sub, store, port, session, "最初の返答")

    await sub.push(reply_event(session, "a-1", "直した返答"))

    assert await port.wait_edits(1) == [(THREAD_ID, first, "直した返答")]
    await wait_text(store, "a-1", "直した返答")
    assert len(port.posts) == 1
    assert store.get_outbound("a-1").discord_message_ids == [first]


async def test_a_longer_correction_posts_the_extra_chunks_with_nonces_of_their_own(
    fake, store, port, editing
):
    sub, session = await subscribed(fake, store, editing)
    [first] = await posted_reply(sub, store, port, session, "短い返答")

    await sub.push(reply_event(session, "a-1", "\n\n".join([A, I, U])))

    await wait_text(store, "a-1", "\n\n".join([A, I, U]))
    assert shown(port, store, "a-1") == [A, I, U]
    assert store.get_outbound("a-1").discord_message_ids[0] == first
    extra_nonces = [p.nonce for p in port.posts[1:]]
    assert len(set(extra_nonces)) == 2
    # Not the nonces of the first posting: Discord would hand back an old message for those.
    assert not set(extra_nonces) & {chunk_nonce("a-1", i) for i in range(3)}
    assert all(0 < len(n) <= 25 for n in extra_nonces)


async def test_a_shorter_correction_deletes_the_surplus_chunks(fake, store, port, editing):
    sub, session = await subscribed(fake, store, editing)
    ids = await posted_reply(sub, store, port, session, "\n\n".join([A, I, U]))

    await sub.push(reply_event(session, "a-1", "短くした"))

    await wait_text(store, "a-1", "短くした")
    assert port.deletes == ids[:0:-1]  # last first: what is left is a prefix
    assert store.get_outbound("a-1").discord_message_ids == ids[:1]
    assert shown(port, store, "a-1") == ["短くした"]


async def test_a_chunk_deleted_by_a_moderator_is_skipped(fake, store, port, editing):
    sub, session = await subscribed(fake, store, editing)
    ids = await posted_reply(sub, store, port, session, "\n\n".join([A, I]))
    port.gone.add(ids[1])

    await sub.push(reply_event(session, "a-1", "\n\n".join([U, U])))

    await wait_text(store, "a-1", "\n\n".join([U, U]))
    assert port.edits == [(THREAD_ID, ids[0], U)]
    assert len(port.posts) == 2  # the deleted chunk is not posted again
    assert store.get_outbound("a-1").discord_message_ids == ids


async def test_a_correction_already_shown_is_not_applied_again_after_a_replay(
    fake, store, port, editing
):
    sub, session = await subscribed(fake, store, editing)
    ids = {"session_id": session, "message_id": "a-1"}
    streamed = [
        {"type": "event", "event": "delta.message_start", "seq": 1, "payload": dict(ids)},
        {
            "type": "event",
            "event": "delta.text_append",
            "seq": 2,
            "payload": {**ids, "text": "下書き"},
        },
        {"type": "event", "event": "delta.message_done", "seq": 3, "payload": dict(ids)},
    ]
    row = reply_event(session, "a-1", "清書")
    for event in [*streamed, row]:
        await sub.push(event)
    await wait_text(store, "a-1", "清書")
    assert len(port.edits) == 1

    # The service reconnects and replays the whole reply: the stream, then the row.
    fake.script_subscribe(session, FakeSubscribeScript(replay=(*streamed, row)))
    await fake.end_subscriptions(session)
    await wait_until(lambda: [r.get("op") for r in fake.requests].count("subscribe_chat") == 2)
    await fake.wait_subscribed(session)
    await asyncio.sleep(0.05)

    assert len(port.edits) == 1
    assert [p.content for p in port.posts] == ["下書き"]


async def test_a_correction_of_a_reply_still_being_posted_applies_after_it(
    fake, store, port, editing
):
    sub, session = await subscribed(fake, store, editing)
    port.hold_posts()
    await sub.push(reply_event(session, "a-1", "\n\n".join([A, I])))
    await port.wait_posting(1)

    await sub.push(reply_event(session, "a-1", "一通に収まる訂正"))
    port.release_posts()

    await wait_text(store, "a-1", "一通に収まる訂正")
    first, second = (p.message_id for p in port.posts)
    assert port.edits == [(THREAD_ID, first, "一通に収まる訂正")]
    assert port.deletes == [second]


async def test_a_transient_error_while_editing_is_retried(fake, store, port, editing):
    sub, session = await subscribed(fake, store, editing)
    await posted_reply(sub, store, port, session, "最初")
    port.script_edit(DiscordError("503", permanent=False))

    await sub.push(reply_event(session, "a-1", "直した"))

    await wait_text(store, "a-1", "直した")
    assert len(port.edits) == 1


async def test_editing_gives_up_at_the_retry_limit_and_keeps_the_old_hash(
    fake, store, port, editing
):
    sub, session = await subscribed(fake, store, editing)
    await posted_reply(sub, store, port, session, "最初")
    port.script_edit(*[DiscordError("503", permanent=False)] * FAST.post_max_attempts)

    await sub.push(reply_event(session, "a-1", "直した"))
    await sub.push(reply_event(session, "a-2", "次の返答"))

    await wait_until(lambda: outbound_state(store, "a-2") == "posted")
    assert port.edits == []
    assert store.get_outbound("a-1").text_sha256 == text_sha256("最初")


@pytest.mark.parametrize("operation", ["edit", "delete"])
async def test_a_permanent_error_while_editing_gives_up_at_once(
    fake, store, port, editing, operation
):
    sub, session = await subscribed(fake, store, editing)
    await posted_reply(sub, store, port, session, "\n\n".join([A, I]))
    error = DiscordError("403", permanent=True)
    port.script_edit(error) if operation == "edit" else port.script_delete(error)

    await sub.push(reply_event(session, "a-1", "直した"))
    await sub.push(reply_event(session, "a-2", "次の返答"))

    await wait_until(lambda: outbound_state(store, "a-2") == "posted")
    assert store.get_outbound("a-1").text_sha256 == text_sha256("\n\n".join([A, I]))
    assert len(port.edits) == (0 if operation == "edit" else 1)


async def test_a_correction_of_a_failed_reply_is_ignored(fake, store, port, editing):
    sub, session = await subscribed(fake, store, editing)
    port.script_post(DiscordError("403", permanent=True))
    await sub.push(reply_event(session, "a-1", "最初"))
    await wait_until(lambda: outbound_state(store, "a-1") == "failed")

    await sub.push(reply_event(session, "a-1", "直した"))
    await sub.push(reply_event(session, "a-2", "次の返答"))

    await wait_until(lambda: outbound_state(store, "a-2") == "posted")
    assert port.edits == []
    assert [p.content for p in port.posts] == ["次の返答"]


async def test_corrections_are_logged_without_their_text(fake, store, port, editing, caplog):
    caplog.set_level(logging.DEBUG)
    sub, session = await subscribed(fake, store, editing)
    await posted_reply(sub, store, port, session, "最初")

    await sub.push(reply_event(session, "a-1", "秘密の訂正"))

    await wait_text(store, "a-1", "秘密の訂正")
    edited = [r for r in caplog.records if r.getMessage() == "edited the reply on discord"]
    assert len(edited) == 1
    for record in caplog.records:
        assert "秘密の訂正" not in record.getMessage()
        assert "秘密の訂正" not in repr(record.__dict__)


# --- startup ------------------------------------------------------------------------------


def seed_thread(store: Store, thread_id: int = THREAD_ID) -> str:
    return store.ensure_thread(
        thread_id=thread_id, forum_channel_id=FORUM_ID, guild_id=GUILD_ID, title="質問スレッド"
    ).session_id


async def test_startup_sends_posts_left_pending_after_reading_them_again(fake, store, port):
    session = seed_thread(store)
    msg = forum_message()
    store.accept_inbound(msg.message_id, THREAD_ID)
    port.messages[msg.message_id] = msg
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        sent = await fake.wait_sent(1)
        assert sent == [{"message": format_for_muse(msg), "session_id": session}]
        assert port.fetches == [msg.message_id]
        await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")
        await fake.wait_subscribed(session)
    finally:
        await bridge.stop()


async def test_startup_fails_a_pending_post_that_was_deleted(fake, store, port):
    seed_thread(store)
    store.accept_inbound(5999, THREAD_ID)
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        await wait_until(lambda: store.get_inbound(5999).state == "failed")
        assert fake.sent == []
    finally:
        await bridge.stop()


async def test_startup_fails_a_pending_post_discord_cannot_give_back(fake, store, port):
    seed_thread(store)
    store.accept_inbound(5999, THREAD_ID)
    port.script_fetch(DiscordError("403 Forbidden", permanent=True))
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        await wait_until(lambda: store.get_inbound(5999).state == "failed")
        await port.wait_reactions(1)
    finally:
        await bridge.stop()


async def test_startup_does_not_send_a_pending_post_whose_author_is_refused_now(
    fake, store, port, caplog
):
    # Re-read posts pass the same checks as live ones (the allowlist, issue #29).
    caplog.set_level(logging.INFO)
    seed_thread(store)
    store.accept_inbound(5999, THREAD_ID)
    port.messages[5999] = Refused(reason="author_not_allowed", author_id=501)
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        await wait_until(lambda: store.get_inbound(5999).state == "failed")
        await asyncio.sleep(0.02)
        assert fake.sent == []
        assert port.reactions == []
        refused = [r for r in caplog.records if getattr(r, "reason", None) == "author_not_allowed"]
        assert [(r.levelno, r.author_id) for r in refused] == [(logging.INFO, 501)]
    finally:
        await bridge.stop()


async def test_startup_retries_reading_a_pending_post_after_a_transient_error(fake, store, port):
    seed_thread(store)
    msg = forum_message()
    store.accept_inbound(msg.message_id, THREAD_ID)
    port.messages[msg.message_id] = msg
    port.script_fetch(DiscordError("503", permanent=False))
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")
        assert port.fetches == [msg.message_id, msg.message_id]
        assert port.reactions == []
    finally:
        await bridge.stop()


async def test_startup_gives_up_reading_a_pending_post_at_the_limit(fake, store, port):
    seed_thread(store)
    store.accept_inbound(5999, THREAD_ID)
    port.script_fetch(*[DiscordError("503", permanent=False)] * 3)  # send_max_attempts
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        await wait_until(lambda: store.get_inbound(5999).state == "failed")
        assert len(port.fetches) == 3
        await port.wait_reactions(1)
    finally:
        await bridge.stop()


async def test_startup_marks_interrupted_sends_unknown_and_warns(fake, store, port):
    session = seed_thread(store)
    fake.known_sessions.add(session)
    store.accept_inbound(5998, THREAD_ID)
    store.mark_inbound_sending(5998)
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        assert store.get_inbound(5998).state == "unknown"
        assert await port.wait_reactions(1) == [(THREAD_ID, 5998, "⚠️")]
        assert fake.sent == []  # never resent
        # The side chat may know the message, so its replies are followed.
        await fake.wait_subscribed(session)
    finally:
        await bridge.stop()


async def test_startup_subscribes_to_every_side_chat_that_got_a_message(fake, store, port):
    first = seed_thread(store, THREAD_ID)
    second = seed_thread(store, OTHER_THREAD_ID)
    never_sent = seed_thread(store, 3000)
    for thread_id, message_id in ((THREAD_ID, 5991), (OTHER_THREAD_ID, 5992)):
        store.accept_inbound(message_id, thread_id)
        store.mark_inbound_sending(message_id)
        store.mark_inbound_sent(message_id, "m")
    fake.known_sessions.update({first, second})
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        await fake.wait_subscribed(first)
        await fake.wait_subscribed(second)
        await asyncio.sleep(0.02)
        sessions = [r.get("session_id") for r in fake.requests if r.get("op")]
        assert never_sent not in sessions
    finally:
        await bridge.stop()


async def test_startup_resumes_a_split_reply_after_the_chunks_already_posted(fake, store, port):
    session = seed_thread(store)
    text = "\n\n".join(["あ" * 1500, "い" * 1500, "う" * 1500])
    store.accept_outbound("a-1", session, text)
    store.record_outbound_chunk("a-1", 111)  # the first chunk went out before the crash
    store.accept_outbound("a-2", session, "次の返答")
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        posts = await port.wait_posts(3)
        assert [p.content for p in posts] == ["い" * 1500, "う" * 1500, "次の返答"]
        await wait_until(lambda: outbound_state(store, "a-2") == "posted")
        assert store.get_outbound("a-1").discord_message_ids == [111] + [
            p.message_id for p in posts[:2]
        ]
    finally:
        await bridge.stop()


async def test_startup_runs_once(fake, store, port):
    seed_thread(store)
    msg = forum_message()
    store.accept_inbound(msg.message_id, THREAD_ID)
    port.messages[msg.message_id] = msg
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    await bridge.start()  # Discord reconnected and said ready again
    try:
        await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")
        await asyncio.sleep(0.02)
        assert len(fake.sent) == 1
    finally:
        await bridge.stop()


async def test_posts_taken_before_startup_wait_for_it_and_go_oldest_first(fake, store, port):
    # discord.py delivers messages before on_ready. A live post must not be sent before
    # startup has recovered the last run's rows, or recovery would take its "sending" for an
    # interrupted send (and older pending posts would go after it).
    seed_thread(store)
    old = forum_message(content="前回の残り")
    store.accept_inbound(old.message_id, THREAD_ID)
    port.messages[old.message_id] = old
    live = forum_message(content="起動前の投稿")
    bridge = make_bridge(fake, store, port)
    fake.script_send(Reply(ack("m-old").body, delay=0.05), Reply(ack("m-live").body, delay=0.05))

    assert bridge.handle_message(live) is True
    await asyncio.sleep(0.02)
    assert fake.sent == []  # recorded, but held until startup
    assert store.get_inbound(live.message_id).state == "pending"
    await bridge.start()
    try:
        await wait_until(lambda: store.get_inbound(live.message_id).state == "sent")
        assert store.get_inbound(old.message_id).state == "sent"
        assert [r["message"].rsplit("\n", 1)[-1] for r in fake.sent] == [
            "前回の残り",
            "起動前の投稿",
        ]
        assert port.reactions == []
        assert port.fetches == [old.message_id]  # the live post is not read again
    finally:
        await bridge.stop()


async def test_start_after_stop_does_nothing(fake, store, port):
    seed_thread(store)
    msg = forum_message()
    store.accept_inbound(msg.message_id, THREAD_ID)
    port.messages[msg.message_id] = msg
    bridge = make_bridge(fake, store, port)

    await bridge.stop()
    await bridge.start()

    await asyncio.sleep(0.02)
    assert fake.sent == []
    assert store.get_inbound(msg.message_id).state == "pending"


# --- recording raw events ---------------------------------------------------------------


async def test_raw_events_are_appended_to_the_record_file(fake, store, port, tmp_path):
    path = tmp_path / "records" / "events.jsonl"
    bridge = make_bridge(fake, store, port, record_events_path=path)
    await bridge.start()
    try:
        sub, session = await subscribed(fake, store, bridge)
        status = {"type": "event", "event": "agent.status", "payload": {"state": "thinking"}}
        await sub.push(status)
        await sub.push(reply_event(session, "a-1", "返答"))
        await port.wait_posts(1)
    finally:
        await bridge.stop()

    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["event"] for line in lines] == [status, sub.delivered[1]]
    assert {line["session_id"] for line in lines} == {session}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


async def test_an_existing_record_file_is_made_private(fake, store, port, tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("")
    path.chmod(0o644)
    bridge = make_bridge(fake, store, port, record_events_path=path)
    await bridge.start()
    try:
        sub, _ = await subscribed(fake, store, bridge)
        await sub.push({"type": "event", "event": "agent.status", "payload": {}})
        await wait_until(lambda: path.read_text() != "")
    finally:
        await bridge.stop()

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


# --- stopping -----------------------------------------------------------------------------


async def test_stop_lets_a_send_in_flight_finish_and_leaves_the_queue_for_next_time(
    fake, store, port, bridge
):
    fake.script_send(Reply(ack("m-1").body, delay=0.1))
    first, second = forum_message(), forum_message()
    bridge.handle_message(first)
    bridge.handle_message(second)
    await fake.wait_sent(1)

    await bridge.stop()

    assert store.get_inbound(first.message_id).state == "sent"
    assert store.get_inbound(second.message_id).state == "pending"
    assert len(fake.sent) == 1


async def test_stop_gives_up_on_a_stuck_send_after_the_grace_period(fake, store, port):
    bridge = make_bridge(fake, store, port, timing=replace(FAST, shutdown_grace_s=0.1))
    bridge._muse.ack_timeout_s = 30  # the send would wait far longer than the grace period
    await bridge.start()
    fake.script_send(NoReply())
    msg = forum_message()
    bridge.handle_message(msg)
    await fake.wait_sent(1)

    began = time.monotonic()
    await bridge.stop()

    assert time.monotonic() - began < 1.0
    # It may have reached the Muse; the next start turns it into "unknown".
    assert store.get_inbound(msg.message_id).state == "sending"


async def test_stop_does_not_wait_out_a_retry_backoff(fake, store, port):
    slow = replace(FAST, send_retry=Backoff(30.0, 30.0), shutdown_grace_s=5.0)
    bridge = make_bridge(fake, store, port, timing=slow)
    await bridge.start()
    fake.script_send(fail("not connected to the Muse"))
    msg = forum_message()
    bridge.handle_message(msg)
    await wait_until(lambda: store.get_inbound(msg.message_id).attempts == 1)
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "pending")

    began = time.monotonic()
    await bridge.stop()

    assert time.monotonic() - began < 1.0
    assert store.get_inbound(msg.message_id).state == "pending"


async def test_stop_closes_the_subscriptions_and_takes_no_new_posts(fake, store, port, bridge):
    sub, _ = await subscribed(fake, store, bridge)

    await bridge.stop()

    await sub.wait_closed()
    msg = forum_message()
    assert bridge.handle_message(msg) is False
    assert store.get_inbound(msg.message_id) is None


# --- waiting for replies on stop, and telling about lost ones (#64) ------------------------
# The service never replays past replies, so one written while no subscription is open is
# lost: stop waits for the replies still expected, and startup marks the posts whose reply
# may have been lost meanwhile.

WAIT_FOR_REPLIES = replace(FAST, reply_wait_on_stop_s=2.0)


async def test_stop_waits_for_an_awaited_reply_and_posts_it(fake, store, port):
    bridge = make_bridge(fake, store, port, timing=WAIT_FOR_REPLIES)
    await bridge.start()
    sub, session = await subscribed(fake, store, bridge)

    stopping = asyncio.create_task(bridge.stop())
    await asyncio.sleep(0.05)
    assert not stopping.done()
    late = forum_message(content="止まる途中の投稿")
    assert bridge.handle_message(late) is False  # no new posts while waiting
    assert store.get_inbound(late.message_id) is None

    await sub.push(reply_event(session, "a-1", "間に合った返答"))

    await asyncio.wait_for(stopping, 1.0)
    assert [p.content for p in port.posts] == ["間に合った返答"]
    assert outbound_state(store, "a-1") == "posted"
    await sub.wait_closed()


async def test_stop_does_not_wait_once_every_reply_came(fake, store, port):
    bridge = make_bridge(fake, store, port, timing=replace(FAST, reply_wait_on_stop_s=30.0))
    await bridge.start()
    sub, session = await subscribed(fake, store, bridge)
    await sub.push(reply_event(session, "a-1", "返答"))
    await port.wait_posts(1)

    began = time.monotonic()
    await bridge.stop()

    assert time.monotonic() - began < 1.0


async def test_stop_waits_no_longer_than_reply_wait_on_stop_s(fake, store, port):
    bridge = make_bridge(fake, store, port, timing=replace(FAST, reply_wait_on_stop_s=0.2))
    await bridge.start()
    await subscribed(fake, store, bridge)

    began = time.monotonic()
    await bridge.stop()

    assert 0.2 <= time.monotonic() - began < 1.0


async def test_a_zero_reply_wait_turns_the_wait_off(fake, store, port):
    bridge = make_bridge(fake, store, port, timing=replace(FAST, reply_wait_on_stop_s=0.0))
    await bridge.start()
    await subscribed(fake, store, bridge)

    began = time.monotonic()
    await bridge.stop()

    assert time.monotonic() - began < 0.15


async def test_a_send_in_flight_is_waited_for_but_queued_posts_are_not_sent(fake, store, port):
    bridge = make_bridge(fake, store, port, timing=WAIT_FOR_REPLIES)
    await bridge.start()
    fake.script_send(Reply(ack("m-1").body, delay=0.1))
    first, second = forum_message(), forum_message()
    bridge.handle_message(first)
    bridge.handle_message(second)
    await fake.wait_sent(1)

    stopping = asyncio.create_task(bridge.stop())
    sub = await fake.wait_subscribed(session_of(store))
    await asyncio.sleep(0.05)
    assert not stopping.done()  # the send in flight went through: its reply is awaited
    await sub.push(reply_event(session_of(store), "a-1", "返答"))

    await asyncio.wait_for(stopping, 1.0)
    assert store.get_inbound(first.message_id).state == "sent"
    assert store.get_inbound(second.message_id).state == "pending"  # sent after the restart
    assert len(fake.sent) == 1
    assert [p.content for p in port.posts] == ["返答"]


async def test_a_thread_archived_before_the_stop_is_not_waited_for(fake, store, port):
    bridge = make_bridge(fake, store, port, timing=replace(FAST, reply_wait_on_stop_s=30.0))
    await bridge.start()
    sub, _ = await subscribed(fake, store, bridge)
    bridge.handle_thread_update(THREAD_ID, closed=True)
    await sub.wait_closed()

    began = time.monotonic()
    await bridge.stop()

    assert time.monotonic() - began < 1.0


async def test_a_send_acknowledged_after_its_thread_closed_is_not_waited_for(fake, store, port):
    # No subscription opens for an archived thread, so its reply could never come.
    bridge = make_bridge(fake, store, port, timing=replace(FAST, reply_wait_on_stop_s=30.0))
    await bridge.start()
    fake.script_send(Reply(ack("m-1").body, delay=0.1))
    msg = forum_message()
    bridge.handle_message(msg)
    await fake.wait_sent(1)
    bridge.handle_thread_update(THREAD_ID, closed=True)
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")

    began = time.monotonic()
    await bridge.stop()

    assert time.monotonic() - began < 1.0


async def test_a_send_acknowledged_longer_ago_than_the_window_is_not_waited_for(fake, store, port):
    # Muse may never answer, or its reply may have come before the acknowledgement: the
    # stops later in the process must not each wait the full time for it.
    timing = replace(FAST, reply_wait_on_stop_s=30.0, reply_wait_window_s=0.05)
    bridge = make_bridge(fake, store, port, timing=timing)
    await bridge.start()
    await subscribed(fake, store, bridge)
    await asyncio.sleep(0.1)

    began = time.monotonic()
    await bridge.stop()

    assert time.monotonic() - began < 1.0


async def test_two_sends_wait_for_two_replies(fake, store, port):
    bridge = make_bridge(fake, store, port, timing=WAIT_FOR_REPLIES)
    await bridge.start()
    sub, session = await subscribed(fake, store, bridge)  # the first send went through
    second = forum_message()
    bridge.handle_message(second)
    await wait_until(lambda: store.get_inbound(second.message_id).state == "sent")

    stopping = asyncio.create_task(bridge.stop())
    await sub.push(reply_event(session, "a-1", "一つ目"))
    await port.wait_posts(1)
    await asyncio.sleep(0.05)
    assert not stopping.done()  # one reply for each send
    await sub.push(reply_event(session, "a-2", "二つ目"))

    await asyncio.wait_for(stopping, 1.0)
    assert [p.content for p in port.posts] == ["一つ目", "二つ目"]


@pytest.mark.parametrize("event", ["archived", "deleted"])
async def test_closing_the_thread_during_the_wait_ends_it(fake, store, port, event):
    bridge = make_bridge(fake, store, port, timing=replace(FAST, reply_wait_on_stop_s=30.0))
    await bridge.start()
    await subscribed(fake, store, bridge)
    stopping = asyncio.create_task(bridge.stop())
    await asyncio.sleep(0.05)
    assert not stopping.done()

    if event == "archived":
        bridge.handle_thread_update(THREAD_ID, closed=True)
    else:
        bridge.handle_thread_delete(THREAD_ID)

    await asyncio.wait_for(stopping, 1.0)


async def test_the_wait_can_be_cut_short(fake, store, port):
    # A second SIGTERM / Ctrl-C does this (app.py).
    bridge = make_bridge(fake, store, port, timing=replace(FAST, reply_wait_on_stop_s=30.0))
    await bridge.start()
    await subscribed(fake, store, bridge)
    stopping = asyncio.create_task(bridge.stop())
    await asyncio.sleep(0.05)
    assert not stopping.done()

    bridge.cut_reply_wait_short()

    await asyncio.wait_for(stopping, 1.0)


async def test_stop_can_be_told_not_to_wait(fake, store, port):
    # When the Discord client has ended, no reply could be posted anyway.
    bridge = make_bridge(fake, store, port, timing=replace(FAST, reply_wait_on_stop_s=30.0))
    await bridge.start()
    await subscribed(fake, store, bridge)

    began = time.monotonic()
    await bridge.stop(wait_for_replies=False)

    assert time.monotonic() - began < 1.0


async def test_posts_left_from_the_last_run_are_not_read_again_while_waiting(fake, store, port):
    seed_thread(store)
    first, second = forum_message(content="一つ目"), forum_message(content="二つ目")
    for msg in (first, second):
        store.accept_inbound(msg.message_id, THREAD_ID)
        port.messages[msg.message_id] = msg
    fake.script_send(Reply(ack("m-1").body, delay=0.1))
    bridge = make_bridge(fake, store, port, timing=WAIT_FOR_REPLIES)
    await bridge.start()
    await fake.wait_sent(1)

    stopping = asyncio.create_task(bridge.stop())
    sub = await fake.wait_subscribed(session_of(store))
    await asyncio.sleep(0.05)
    assert port.fetches == [first.message_id]  # the second is not read while draining
    await sub.push(reply_event(session_of(store), "a-1", "返答"))

    await asyncio.wait_for(stopping, 1.0)
    assert store.get_inbound(second.message_id).state == "pending"


def sent_before(store: Store, thread_id: int = THREAD_ID) -> ForumMessage:
    """Record a post of the thread as acknowledged by the Muse, as a last run would have."""
    msg = forum_message(thread_id)
    store.accept_inbound(msg.message_id, thread_id)
    store.mark_inbound_sending(msg.message_id)
    store.mark_inbound_sent(msg.message_id, "m-1")
    return msg


async def test_startup_warns_once_on_a_post_whose_reply_may_have_been_lost(fake, store, port):
    seed_thread(store)
    msg = sent_before(store)

    bridge = make_bridge(fake, store, port)
    await bridge.start()
    try:
        assert await port.wait_reactions(1) == [(THREAD_ID, msg.message_id, "⚠️")]
    finally:
        await bridge.stop()

    again = make_bridge(fake, store, port)
    await again.start()
    await asyncio.sleep(0.05)
    await again.stop()
    assert len(port.reactions) == 1  # a later start does not mark it again


async def test_startup_does_not_warn_when_the_reply_came(fake, store, port):
    session = seed_thread(store)
    sent_before(store)
    store.accept_outbound("a-1", session, "返答")
    store.mark_outbound_posted("a-1", [70001])

    bridge = make_bridge(fake, store, port)
    await bridge.start()
    await asyncio.sleep(0.05)
    await bridge.stop()

    assert port.reactions == []


async def test_a_subscription_that_fails_to_open_is_tried_again(fake, store, port, bridge):
    msg = forum_message()
    bridge.handle_message(msg)
    await fake.wait_sent(1)
    session = session_of(store)
    sub = await fake.wait_subscribed(session)
    fake.script_subscribe(
        session,
        FakeSubscribeScript(fail="Muse chat subscription failed"),
        FakeSubscribeScript(fail="Muse chat subscription failed"),
    )

    await fake.end_subscriptions(session)
    await sub.wait_closed()

    sub = await fake.wait_subscribed(session)
    assert [r.get("op") for r in fake.requests].count("subscribe_chat") == 4
    await sub.push(reply_event(session, "a-9", "再接続の後の返答"))
    posts = await port.wait_posts(1)
    assert posts[0].content == "再接続の後の返答"


class RecordingBackoff(Backoff):
    def __init__(self) -> None:
        super().__init__(0.001, 0.002)
        object.__setattr__(self, "attempts", [])

    def delay(self, attempt: int, **kwargs: Any) -> float:
        self.attempts.append(attempt)
        return super().delay(attempt, **kwargs)


async def test_resubscribe_backoff_grows_and_resets_after_a_healthy_period(fake, store, port):
    backoff = RecordingBackoff()
    bridge = make_bridge(fake, store, port, timing=replace(FAST, resubscribe=backoff))
    await bridge.start()
    try:
        _, session = await subscribed(fake, store, bridge)
        fake.script_subscribe(session, FakeSubscribeScript(fail="Muse chat subscription failed"))
        await fake.end_subscriptions(session)  # at once: failure 1, then the open fails: 2
        await fake.wait_subscribed(session)
        await asyncio.sleep(FAST.healthy_after_s * 1.5)
        await fake.end_subscriptions(session)  # after a healthy run: back to the first delay
        await fake.wait_subscribed(session)

        assert backoff.attempts == [1, 2, 1]
    finally:
        await bridge.stop()


# --- side chats that may not exist (issue #18) --------------------------------------------

GAVE_UP = "giving up subscribing to a muse chat that may not exist"


def subscribe_count(fake: FakeMusegadget, session: str | None = None) -> int:
    return sum(
        1
        for r in fake.requests
        if r.get("op") == "subscribe_chat" and session in (None, r.get("session_id"))
    )


def logged(caplog: pytest.LogCaptureFixture, message: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == message]


async def test_a_side_chat_that_never_opens_is_given_up_after_a_few_tries(
    fake, store, port, bridge, caplog
):
    # The only send ended "unknown" and in fact never reached the Muse: the side chat does
    # not exist, and subscribing to it fails every time.
    caplog.set_level(logging.INFO)
    fake.script_send(fail(status=502))  # a gateway's answer: it may or may not have gone
    bridge.handle_message(forum_message())
    await port.wait_reactions(1)
    session = session_of(store)

    await wait_until(lambda: logged(caplog, GAVE_UP))
    await asyncio.sleep(0.03)

    assert subscribe_count(fake, session) == 5
    assert [(r.levelno, r.session_id) for r in logged(caplog, GAVE_UP)] == [
        (logging.WARNING, session)
    ]


async def test_refusals_before_the_time_floor_never_give_up(fake, store, port, caplog):
    # An upstream outage is answered like a missing side chat: past the count, but within the
    # floor, keep trying.
    caplog.set_level(logging.INFO)
    bridge = make_bridge(fake, store, port, timing=replace(FAST, subscribe_give_up_min_s=60.0))
    await bridge.start()
    try:
        fake.script_send(fail(status=502))
        bridge.handle_message(forum_message())
        session = session_of(store)  # never known: refused every time
        await wait_until(lambda: subscribe_count(fake, session) >= 12)
        assert logged(caplog, GAVE_UP) == []
    finally:
        await bridge.stop()


async def test_refusals_past_the_count_and_the_floor_give_up_once(fake, store, port, caplog):
    caplog.set_level(logging.INFO)
    floor = 0.15
    bridge = make_bridge(fake, store, port, timing=replace(FAST, subscribe_give_up_min_s=floor))
    await bridge.start()
    try:
        fake.script_send(fail(status=502))
        started = time.monotonic()
        bridge.handle_message(forum_message())
        session = session_of(store)
        await wait_until(lambda: logged(caplog, GAVE_UP))
        assert time.monotonic() - started >= floor
        tries = subscribe_count(fake, session)
        await asyncio.sleep(0.05)
        assert subscribe_count(fake, session) == tries  # stopped
        assert [r.levelno for r in logged(caplog, GAVE_UP)] == [logging.WARNING]
        assert tries > 5
    finally:
        await bridge.stop()


async def test_a_given_up_subscription_starts_again_on_the_next_send(
    fake, store, port, bridge, caplog
):
    caplog.set_level(logging.INFO)
    fake.script_send(fail(status=502))
    bridge.handle_message(forum_message())
    await wait_until(lambda: logged(caplog, GAVE_UP))
    session = session_of(store)

    bridge.handle_message(forum_message(content="2 通目"))  # acked: the side chat exists now

    sub = await fake.wait_subscribed(session)
    await sub.push(reply_event(session, "a-1", "やっと届いた返答"))
    assert [p.content for p in await port.wait_posts(1)] == ["やっと届いた返答"]


REFUSED = FakeSubscribeScript(fail="Muse chat subscription failed")  # no such side chat
OUTAGE = FakeSubscribeScript(fail="not connected to the Muse")  # the service lost the Muse


async def test_a_long_outage_never_gives_up_on_a_side_chat_that_may_not_exist(
    fake, store, port, bridge, caplog
):
    # The first send ended "unknown" because the service went away, yet the Muse got it: the
    # side chat exists, and its reply must reach Discord once the service is back.
    caplog.set_level(logging.INFO)
    fake.script_send(fail(status=502))
    bridge.handle_message(forum_message())
    session = session_of(store)
    fake.known_sessions.add(session)
    fake.script_subscribe(session, *[OUTAGE] * 10)

    sub = await fake.wait_subscribed(session)

    assert subscribe_count(fake, session) == 11
    assert logged(caplog, GAVE_UP) == []
    await sub.push(reply_event(session, "a-1", "復旧の後の返答"))
    assert [p.content for p in await port.wait_posts(1)] == ["復旧の後の返答"]


async def test_only_refusals_count_towards_giving_up(fake, store, port, bridge, caplog):
    caplog.set_level(logging.INFO)
    fake.script_send(fail(status=502))
    bridge.handle_message(forum_message())
    session = session_of(store)  # never known: after the script, refused every time
    fake.script_subscribe(session, REFUSED, OUTAGE, REFUSED, OUTAGE, OUTAGE, REFUSED, REFUSED)

    await wait_until(lambda: logged(caplog, GAVE_UP))
    await asyncio.sleep(0.03)

    assert subscribe_count(fake, session) == 8  # the fifth refusal is the eighth try


async def test_a_side_chat_known_to_exist_is_never_given_up(fake, store, port, bridge):
    # A send the Muse acknowledged proves the side chat exists: failures to subscribe are the
    # service's trouble (it restarts, it lost the Muse), so keep trying however long it takes.
    sub, session = await subscribed(fake, store, bridge)
    fake.script_subscribe(session, *[FakeSubscribeScript(fail="Muse chat subscription failed")] * 7)

    await fake.end_subscriptions(session)
    await sub.wait_closed()

    await fake.wait_subscribed(session)
    assert subscribe_count(fake, session) == 1 + 7 + 1


async def test_a_side_chat_that_opened_once_is_never_given_up(fake, store, port, bridge):
    fake.script_send(fail(status=502))
    bridge.handle_message(forum_message())
    await port.wait_reactions(1)
    session = session_of(store)
    fake.known_sessions.add(session)  # the unknown send did create it
    sub = await fake.wait_subscribed(session)
    fake.script_subscribe(session, *[FakeSubscribeScript(fail="Muse chat subscription failed")] * 7)

    await fake.end_subscriptions(session)
    await sub.wait_closed()

    await fake.wait_subscribed(session)


# --- thread lifecycle (issue #18) ---------------------------------------------------------


async def test_an_archived_thread_stops_its_subscription(fake, store, port, bridge):
    sub, session = await subscribed(fake, store, bridge)

    bridge.handle_thread_update(THREAD_ID, closed=True)

    assert store.get_thread(THREAD_ID).status == "archived"
    await sub.wait_closed()
    await asyncio.sleep(0.02)
    assert subscribe_count(fake, session) == 1  # not opened again


async def test_replies_taken_before_the_archive_are_still_posted(fake, store, port, bridge):
    sub, session = await subscribed(fake, store, bridge)
    port.hold_posts()
    await sub.push(reply_event(session, "a-1", "一つ目"))
    await sub.push(reply_event(session, "a-2", "二つ目"))
    await wait_until(lambda: store.get_outbound("a-2") is not None)

    bridge.handle_thread_update(THREAD_ID, closed=True)
    await sub.wait_closed()
    port.release_posts()

    posts = await port.wait_posts(2)
    assert [p.content for p in posts] == ["一つ目", "二つ目"]
    await wait_until(lambda: outbound_state(store, "a-2") == "posted")


async def test_an_unarchived_thread_is_subscribed_again(fake, store, port, bridge):
    sub, session = await subscribed(fake, store, bridge)
    bridge.handle_thread_update(THREAD_ID, closed=True)
    await sub.wait_closed()

    bridge.handle_thread_update(THREAD_ID, closed=False)

    assert store.get_thread(THREAD_ID).status == "active"
    sub = await fake.wait_subscribed(session)
    await sub.push(reply_event(session, "a-1", "戻った後の返答"))
    assert [p.content for p in await port.wait_posts(1)] == ["戻った後の返答"]


async def test_archiving_and_unarchiving_at_once_leaves_one_live_subscription(
    fake, store, port, bridge
):
    sub, session = await subscribed(fake, store, bridge)

    bridge.handle_thread_update(THREAD_ID, closed=True)
    bridge.handle_thread_update(THREAD_ID, closed=False)  # before the first one closed

    await sub.wait_closed()
    sub = await fake.wait_subscribed(session)
    await asyncio.sleep(0.02)
    assert len(fake.subscriptions(session)) == 1


async def test_unarchiving_a_thread_the_muse_never_got_does_not_subscribe(
    fake, store, port, bridge
):
    seed_thread(store)
    store.set_thread_status(THREAD_ID, "archived")

    bridge.handle_thread_update(THREAD_ID, closed=False)

    assert store.get_thread(THREAD_ID).status == "active"
    await asyncio.sleep(0.02)
    assert subscribe_count(fake) == 0


async def test_updates_of_threads_never_bridged_are_ignored(fake, store, port, bridge):
    bridge.handle_thread_update(THREAD_ID, closed=True)
    bridge.handle_thread_update(THREAD_ID, closed=False)
    bridge.handle_thread_delete(THREAD_ID)

    assert store.get_thread(THREAD_ID) is None


async def test_a_post_in_an_archived_thread_subscribes_again(fake, store, port, bridge):
    # Discord unarchives a thread when someone posts in it.
    sub, session = await subscribed(fake, store, bridge)
    bridge.handle_thread_update(THREAD_ID, closed=True)
    await sub.wait_closed()

    bridge.handle_message(forum_message(content="また来ました"))

    sub = await fake.wait_subscribed(session)
    await sub.push(reply_event(session, "a-1", "おかえりなさい"))
    assert [p.content for p in await port.wait_posts(1)] == ["おかえりなさい"]


async def test_a_send_that_finishes_after_the_archive_does_not_subscribe(fake, store, port, bridge):
    fake.script_send(Reply(ack("m-1").body, delay=0.05))
    msg = forum_message()
    bridge.handle_message(msg)
    await fake.wait_sent(1)

    bridge.handle_thread_update(THREAD_ID, closed=True)

    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")
    await asyncio.sleep(0.02)
    assert subscribe_count(fake) == 0


async def test_an_unarchive_before_startup_waits_for_it(fake, store, port):
    # Subscribing before startup would take replies startup is about to post again.
    session = seed_thread(store)
    store.accept_inbound(5991, THREAD_ID)
    store.mark_inbound_sending(5991)
    store.mark_inbound_sent(5991, "m")
    store.set_thread_status(THREAD_ID, "archived")
    fake.known_sessions.add(session)
    bridge = make_bridge(fake, store, port)

    bridge.handle_thread_update(THREAD_ID, closed=False)
    await asyncio.sleep(0.02)
    assert subscribe_count(fake) == 0
    await bridge.start()
    try:
        await fake.wait_subscribed(session)
        await asyncio.sleep(0.02)
        assert subscribe_count(fake) == 1
    finally:
        await bridge.stop()


async def test_a_deleted_thread_stops_and_fails_its_replies_without_posting(
    fake, store, port, bridge
):
    sub, session = await subscribed(fake, store, bridge)
    port.hold_posts()
    await sub.push(reply_event(session, "a-1", "一つ目"))
    await port.wait_posting(1)
    await sub.push(reply_event(session, "a-2", "二つ目"))
    await wait_until(lambda: store.get_outbound("a-2") is not None)

    bridge.handle_thread_delete(THREAD_ID)
    # The post in flight fails in a way that would be retried; the thread is gone, so not.
    port.script_post(DiscordError("503", permanent=False))
    port.release_posts()

    await wait_until(lambda: outbound_state(store, "a-2") == "failed")
    assert outbound_state(store, "a-1") == "failed"
    assert len(port.nonces) == 1  # a-1 once; a-2 never
    assert store.get_thread(THREAD_ID).status == "archived"
    await sub.wait_closed()


# --- idle subscriptions (issue #18) -------------------------------------------------------

IDLE = timedelta(hours=1)


class Clock:
    """The store's clock, moved by hand: activity times come from it."""

    def __init__(self) -> None:
        self.current = datetime(2026, 12, 15, 1, 2, 3, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> None:
        self.current += timedelta(**kwargs)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def clocked_store(db_path: Path, clock: Clock) -> Iterator[Store]:
    with Store(db_path, now=clock) as s:
        yield s


@pytest.fixture
async def idle_bridge(fake, clocked_store, port) -> AsyncIterator[Bridge]:
    b = make_bridge(fake, clocked_store, port, subscription_idle=IDLE)
    await b.start()
    yield b
    await b.stop()


def sent_thread(store: Store, thread_id: int, message_id: int) -> str:
    """A thread whose side chat got a message; its session."""
    session = seed_thread(store, thread_id)
    store.accept_inbound(message_id, thread_id)
    store.mark_inbound_sending(message_id)
    store.mark_inbound_sent(message_id, "m")
    return session


async def test_a_subscription_idle_for_too_long_is_closed_and_a_post_opens_it_again(
    fake, clocked_store, port, clock, idle_bridge, caplog
):
    caplog.set_level(logging.INFO)
    store = clocked_store
    sub, session = await subscribed(fake, store, idle_bridge)
    clock.advance(minutes=59)
    await asyncio.sleep(0.02)  # several checks
    assert sub.open

    clock.advance(minutes=2)

    await sub.wait_closed()
    closing = logged(caplog, "closing the muse subscription")
    assert [(r.session_id, r.reason) for r in closing] == [(session, "idle")]
    idle_bridge.handle_message(forum_message(content="久しぶりです"))
    sub = await fake.wait_subscribed(session)
    await sub.push(reply_event(session, "a-1", "お久しぶりです"))
    assert [p.content for p in await port.wait_posts(1)] == ["お久しぶりです"]


async def test_replies_from_the_muse_keep_a_subscription_open(
    fake, clocked_store, port, clock, idle_bridge
):
    store = clocked_store
    sub, session = await subscribed(fake, store, idle_bridge)
    clock.advance(minutes=50)
    await sub.push(reply_event(session, "a-1", "返答"))
    await port.wait_posts(1)

    clock.advance(minutes=50)  # 100 minutes after the post, 50 after the reply
    await asyncio.sleep(0.02)
    assert sub.open

    clock.advance(minutes=11)
    await sub.wait_closed()


async def test_startup_does_not_subscribe_to_idle_side_chats(fake, clocked_store, port, clock):
    store = clocked_store
    old = sent_thread(store, THREAD_ID, 5991)
    clock.advance(minutes=90)
    recent = sent_thread(store, OTHER_THREAD_ID, 5992)
    fake.known_sessions.update({old, recent})
    bridge = make_bridge(fake, store, port, subscription_idle=IDLE)

    await bridge.start()
    try:
        await fake.wait_subscribed(recent)
        await asyncio.sleep(0.02)
        assert subscribe_count(fake, old) == 0
    finally:
        await bridge.stop()


async def test_unarchiving_an_idle_thread_does_not_subscribe(
    fake, clocked_store, port, clock, idle_bridge
):
    store = clocked_store
    sub, session = await subscribed(fake, store, idle_bridge)
    idle_bridge.handle_thread_update(THREAD_ID, closed=True)
    await sub.wait_closed()
    clock.advance(hours=2)

    idle_bridge.handle_thread_update(THREAD_ID, closed=False)

    await asyncio.sleep(0.02)
    assert subscribe_count(fake, session) == 1


async def test_without_an_idle_limit_subscriptions_stay_open(fake, clocked_store, port, clock):
    store = clocked_store
    bridge = make_bridge(fake, store, port)  # subscription_idle=None
    await bridge.start()
    try:
        sub, _ = await subscribed(fake, store, bridge)
        clock.advance(days=1000)
        await asyncio.sleep(0.02)
        assert sub.open
    finally:
        await bridge.stop()


async def test_a_post_of_a_deleted_thread_still_queued_is_not_sent(fake, store, port, bridge):
    fake.script_send(Reply(ack("m-1").body, delay=0.05))
    first, second = forum_message(), forum_message()
    bridge.handle_message(first)
    bridge.handle_message(second)
    await fake.wait_sent(1)

    bridge.handle_thread_delete(THREAD_ID)

    await wait_until(lambda: store.get_inbound(second.message_id).state == "failed")
    assert store.get_inbound(first.message_id).state == "sent"  # it was on its way already
    assert len(fake.sent) == 1
    assert port.reactions == []  # there is nobody left to warn


# --- "typing…" while Muse works (#15) -------------------------------------------------------


def working_event(session_id: str) -> dict[str, Any]:
    return {
        "type": "event",
        "event": "agent.status",
        "seq": next(_seqs),
        "session_id": session_id,
        "payload": {"session_id": session_id, "activity_code": "thinking"},
    }


@pytest.fixture
def typing_clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
async def typing_bridge(
    fake, store, port, typing_clock
) -> AsyncIterator[tuple[Bridge, TypingIndicator]]:
    indicator = TypingIndicator(port, clock=typing_clock, sleep=typing_clock.sleep)
    b = make_bridge(fake, store, port, typing_indicator=indicator)
    await b.start()
    yield b, indicator
    await b.stop()


async def test_typing_shows_while_muse_works_and_stops_with_the_final_reply(
    fake, store, port, typing_clock, typing_bridge
):
    bridge, indicator = typing_bridge
    sub, session = await subscribed(fake, store, bridge)

    await sub.push(working_event(session))
    assert await port.wait_typings(1) == [THREAD_ID]
    await typing_clock.advance(8.0)
    assert port.typings == [THREAD_ID, THREAD_ID]

    await sub.push(reply_event(session, "a-1", "お返事です"))
    await port.wait_posts(1)
    assert not indicator.active
    await typing_clock.advance(8.0)
    assert port.typings == [THREAD_ID, THREAD_ID]


async def test_typing_stops_when_the_subscription_ends(
    fake, store, port, typing_clock, typing_bridge
):
    bridge, indicator = typing_bridge
    sub, session = await subscribed(fake, store, bridge)
    await sub.push(working_event(session))
    await port.wait_typings(1)

    await sub.end()

    await wait_until(lambda: not indicator.active)
    await typing_clock.advance(8.0)
    assert port.typings == [THREAD_ID]


async def test_stop_ends_typing(fake, store, port, typing_clock, typing_bridge):
    bridge, indicator = typing_bridge
    sub, session = await subscribed(fake, store, bridge)
    await sub.push(working_event(session))
    await port.wait_typings(1)

    await bridge.stop()

    assert not indicator.active
    assert typing_clock.sleeping == 0


async def test_a_stuck_typing_request_does_not_hold_up_the_reply(
    fake, store, port, typing_clock, typing_bridge
):
    bridge, indicator = typing_bridge
    stuck = asyncio.Event()

    async def typing(thread_id: int) -> None:
        stuck.set()
        await asyncio.Event().wait()

    port.typing = typing  # type: ignore[method-assign]
    sub, session = await subscribed(fake, store, bridge)

    await sub.push(working_event(session))
    async with asyncio.timeout(2.0):
        await stuck.wait()
    await sub.push(reply_event(session, "a-1", "お返事です"))

    posts = await port.wait_posts(1)
    assert [p.content for p in posts] == ["お返事です"]
    assert not indicator.active


async def test_archiving_the_thread_stops_typing(fake, store, port, typing_clock, typing_bridge):
    bridge, indicator = typing_bridge
    sub, session = await subscribed(fake, store, bridge)
    await sub.push(working_event(session))
    await port.wait_typings(1)

    bridge.handle_thread_update(THREAD_ID, closed=True)
    await sub.wait_closed()

    await wait_until(lambda: not indicator.active)
    await typing_clock.advance(8.0)
    assert port.typings == [THREAD_ID]


class SlowToClose:
    """A MuseClient whose first subscription, once closed, waits for ``release`` before its
    task can finish: the window in which the thread may be followed again."""

    def __init__(self, muse: MuseClient, release: asyncio.Event) -> None:
        self._muse = muse
        self._release = release
        self._held = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._muse, name)

    def subscribe(self, session_id: str | None = None) -> Any:
        inner = self._muse.subscribe(session_id)
        hold, self._held = not self._held, True
        release = self._release

        class _Subscription:
            async def __aenter__(self) -> Any:
                return await inner.__aenter__()

            async def __aexit__(self, *exc_info: object) -> None:
                await inner.__aexit__(*exc_info)
                if hold:
                    await release.wait()

        return _Subscription()


async def test_the_closing_subscription_does_not_stop_typing_of_the_one_that_replaced_it(
    fake, store, port, typing_clock
):
    release = asyncio.Event()
    muse = MuseClient(fake.path, ack_timeout_s=0.5, connect_timeout_s=0.5, ready_timeout_s=0.5)
    indicator = TypingIndicator(port, clock=typing_clock, sleep=typing_clock.sleep)
    bridge = Bridge(
        store,
        SlowToClose(muse, release),  # type: ignore[arg-type]
        port,
        timing=FAST,
        send_max_attempts=3,
        typing_indicator=indicator,
    )
    await bridge.start()
    try:
        old, session = await subscribed(fake, store, bridge)
        await old.push(working_event(session))
        await port.wait_typings(1)  # the old subscription is open and read
        bridge.handle_thread_update(THREAD_ID, closed=True)
        await old.wait_closed()  # its task is still finishing
        bridge.handle_thread_update(THREAD_ID, closed=False)
        new = await fake.wait_subscribed(session)
        await new.push(working_event(session))  # Muse is still at work on the side chat
        await asyncio.sleep(0.02)

        release.set()  # the old task finishes now
        await asyncio.sleep(0.02)

        assert indicator.active == {session}
    finally:
        release.set()
        await bridge.stop()


async def test_old_statuses_replayed_at_startup_do_not_show_typing(fake, store, port, typing_clock):
    session = seed_thread(store)
    store.accept_inbound(5993, THREAD_ID)
    store.mark_inbound_sending(5993)
    store.mark_inbound_sent(5993, "m")
    fake.known_sessions.add(session)
    indicator = TypingIndicator(port, clock=typing_clock, sleep=typing_clock.sleep)
    bridge = make_bridge(fake, store, port, typing_indicator=indicator)

    await bridge.start()
    try:
        sub = await fake.wait_subscribed(session)
        await sub.push(working_event(session))  # from before this run: nothing was sent since
        await asyncio.sleep(0.02)

        assert port.typings == []
    finally:
        await bridge.stop()


async def test_muse_working_again_after_a_reply_shows_typing(
    fake, store, port, typing_clock, typing_bridge
):
    bridge, indicator = typing_bridge
    sub, session = await subscribed(fake, store, bridge)
    await typing_clock.advance(250.0)
    await sub.push(reply_event(session, "a-1", "途中経過です"))
    await port.wait_posts(1)
    await typing_clock.advance(150.0)  # 400 s after the send, 150 s after the reply

    await sub.push(working_event(session))

    assert await port.wait_typings(1) == [THREAD_ID]


async def test_a_correction_of_an_earlier_reply_does_not_stop_typing(
    fake, store, port, typing_clock, typing_bridge, caplog
):
    # Only a new final reply ends Muse's turn; a fixed row of an old one says nothing about
    # the work Muse is doing now.
    caplog.set_level(logging.DEBUG, logger="muse_discord_bridge")
    bridge, indicator = typing_bridge
    sub, session = await subscribed(fake, store, bridge)
    await sub.push(reply_event(session, "a-1", "最初"))
    await wait_until(lambda: outbound_state(store, "a-1") == "posted")
    await sub.push(working_event(session))
    await port.wait_typings(1)

    await sub.push(reply_event(session, "a-1", "直した"))
    await wait_until(
        lambda: any(r.getMessage() == "not editing a corrected reply" for r in caplog.records)
    )

    assert indicator.active == {session}


# --- messages typed in the Muse app (#17) -------------------------------------------------


def user_event(session_id: str, message_id: str, text: str) -> dict[str, Any]:
    event = reply_event(session_id, message_id, text)
    event["event"] = "message.user"
    event["payload"]["role"] = "user"
    return event


@pytest.fixture
async def relaying(fake, store, port) -> AsyncIterator[Bridge]:
    """A bridge with BRIDGE_RELAY_MUSE_USER_MESSAGES on."""
    b = make_bridge(fake, store, port, relay_muse_user_messages=True)
    await b.start()
    yield b
    await b.stop()


async def test_a_person_typing_in_the_muse_app_is_posted_marked_and_quoted(
    fake, store, port, relaying
):
    sub, session = await subscribed(fake, store, relaying)

    await sub.push(user_event(session, "app-1", "アプリから\n二行目"))

    posts = await port.wait_posts(1)
    assert posts[0].thread_id == THREAD_ID
    assert posts[0].content == format_muse_user_message("アプリから\n二行目")
    assert posts[0].username == "Muse アプリ"  # not the Muse's name in webhook mode
    assert posts[0].content.startswith("**")
    assert "> アプリから\n> 二行目" in posts[0].content
    await wait_until(lambda: outbound_state(store, "user:app-1") == "posted")


async def test_the_echo_of_our_own_send_is_not_posted_by_its_acknowledged_id(
    fake, store, port, relaying
):
    msg = forum_message()
    relaying.handle_message(msg)
    await fake.wait_sent(1)
    session = session_of(store)
    sub = await fake.wait_subscribed(session)
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")
    ack_id = store.get_inbound(msg.message_id).muse_message_id

    await sub.push(user_event(session, ack_id, "(a different rendering of our text)"))
    await sub.push(reply_event(session, "a-1", "返答"))

    await port.wait_posts(1)
    await asyncio.sleep(0.02)
    assert [p.content for p in port.posts] == ["返答"]


async def test_the_echo_is_recognised_by_its_text_when_the_id_does_not_match(
    fake, store, port, relaying
):
    msg = forum_message()
    relaying.handle_message(msg)
    await fake.wait_sent(1)
    session = session_of(store)
    sub = await fake.wait_subscribed(session)
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")

    await sub.push(user_event(session, "some-other-id", format_for_muse(msg) + "  "))
    await sub.push(reply_event(session, "a-1", "返答"))

    await port.wait_posts(1)
    await asyncio.sleep(0.02)
    assert [p.content for p in port.posts] == ["返答"]


async def test_a_replayed_user_message_is_posted_once(fake, store, port, relaying):
    sub, session = await subscribed(fake, store, relaying)
    event = user_event(session, "app-1", "一度だけ")
    await sub.push(event)
    await port.wait_posts(1)
    await wait_until(lambda: outbound_state(store, "user:app-1") == "posted")

    fake.script_subscribe(session, FakeSubscribeScript(replay=(event,)))
    await fake.end_subscriptions(session)
    await wait_until(lambda: [r.get("op") for r in fake.requests].count("subscribe_chat") == 2)
    await fake.wait_subscribed(session)
    await asyncio.sleep(0.02)

    assert len(port.posts) == 1


async def test_user_messages_and_replies_are_posted_in_arrival_order(fake, store, port, relaying):
    sub, session = await subscribed(fake, store, relaying)

    await sub.push(user_event(session, "app-1", "質問"))
    await sub.push(reply_event(session, "a-1", "答え"))
    await sub.push(user_event(session, "app-2", "追加"))

    posts = await port.wait_posts(3)
    assert ["質問" in posts[0].content, posts[1].content, "追加" in posts[2].content] == [
        True,
        "答え",
        True,
    ]


async def test_nothing_is_posted_while_a_send_to_the_chat_is_unknown(
    fake, store, port, relaying, caplog
):
    caplog.set_level(logging.DEBUG)
    fake.script_send(NoReply())
    msg = forum_message()
    relaying.handle_message(msg)
    await port.wait_reactions(1)
    assert store.get_inbound(msg.message_id).state == "unknown"
    session = session_of(store)
    fake.known_sessions.add(session)
    sub = await fake.wait_subscribed(session)

    await sub.push(user_event(session, "maybe-ours", "who typed this?"))
    await sub.push(reply_event(session, "a-1", "返答"))

    await port.wait_posts(1)
    await asyncio.sleep(0.02)
    assert [p.content for p in port.posts] == ["返答"]
    assert store.get_outbound("user:maybe-ours") is None
    assert any("may be the echo" in r.getMessage() for r in caplog.records)


async def test_nothing_is_posted_when_an_acknowledgement_named_no_id(fake, store, port, relaying):
    fake.script_send(ack(None))
    msg = forum_message()
    relaying.handle_message(msg)
    await fake.wait_sent(1)
    session = session_of(store)
    sub = await fake.wait_subscribed(session)
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")

    await sub.push(user_event(session, "maybe-ours", "who typed this?"))
    await sub.push(reply_event(session, "a-1", "返答"))

    await port.wait_posts(1)
    await asyncio.sleep(0.02)
    assert [p.content for p in port.posts] == ["返答"]


async def test_user_messages_are_not_posted_unless_turned_on(fake, store, port, bridge):
    sub, session = await subscribed(fake, store, bridge)

    await sub.push(user_event(session, "app-1", "from the app"))
    await sub.push(reply_event(session, "a-1", "返答"))

    await port.wait_posts(1)
    await asyncio.sleep(0.02)
    assert [p.content for p in port.posts] == ["返答"]
    assert store.get_outbound("user:app-1") is None


async def test_an_unposted_user_message_is_posted_after_a_restart(fake, store, port, db_path):
    """A message accepted but not posted (pending) is picked up again at start."""
    sub_store = store
    sub_store.ensure_thread(
        thread_id=THREAD_ID, forum_channel_id=FORUM_ID, guild_id=GUILD_ID, title="t"
    )
    session = session_of(store)
    body = format_muse_user_message("途中")
    assert store.accept_outbound("app-9", session, body, user=True) is not None
    b = make_bridge(fake, store, port, relay_muse_user_messages=True)
    await b.start()
    try:
        posts = await port.wait_posts(1)
        assert posts[0].content == body
    finally:
        await b.stop()


async def test_the_replayed_echo_of_a_send_before_a_restart_is_not_posted(
    fake, store, port, db_path
):
    """After a restart nothing is in memory, and the replayed row has another id."""
    first = make_bridge(fake, store, port, relay_muse_user_messages=True)
    await first.start()
    msg = forum_message()
    first.handle_message(msg)
    await fake.wait_sent(1)
    session = session_of(store)
    await fake.wait_subscribed(session)
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")
    await first.stop()

    echo = user_event(session, "not-the-ack-id", format_for_muse(msg))
    fake.script_subscribe(session, FakeSubscribeScript(replay=(echo,)))
    fake.known_sessions.add(session)
    second = make_bridge(fake, store, port, relay_muse_user_messages=True)
    await second.start()
    try:
        await wait_until(lambda: [r.get("op") for r in fake.requests].count("subscribe_chat") == 2)
        sub = await fake.wait_subscribed(session)
        await sub.push(reply_event(session, "a-1", "返答"))
        await port.wait_posts(1)
        await asyncio.sleep(0.02)
        assert [p.content for p in port.posts] == ["返答"]
    finally:
        await second.stop()


async def test_the_first_block_by_an_unidentified_send_is_logged_at_info_once(
    fake, store, port, relaying, caplog
):
    caplog.set_level(logging.DEBUG)
    fake.script_send(NoReply())
    relaying.handle_message(forum_message())
    await port.wait_reactions(1)
    session = session_of(store)
    fake.known_sessions.add(session)
    sub = await fake.wait_subscribed(session)

    await sub.push(user_event(session, "x-1", "one"))
    await sub.push(user_event(session, "x-2", "two"))
    await sub.push(reply_event(session, "a-1", "返答"))
    await port.wait_posts(1)

    levels = [r.levelno for r in caplog.records if "may be the echo" in r.getMessage()]
    assert levels == [logging.INFO, logging.DEBUG]


def test_the_concrete_store_and_client_satisfy_the_ports():
    # Bridge is typed against the ports (#36); a method added to a port must exist on the
    # concrete class with the same parameters, or the real app would fail only at runtime.
    import inspect
    import typing

    from muse_discord_bridge.bridge import MusePort, StorePort
    from muse_discord_bridge.muse.client import MuseClient
    from muse_discord_bridge.store import Store

    for port, concrete in ((StorePort, Store), (MusePort, MuseClient)):
        for name in typing.get_protocol_members(port):
            assert hasattr(concrete, name), f"{concrete.__name__} lacks {name!r}"
            wanted = inspect.signature(getattr(port, name)).parameters
            actual = inspect.signature(getattr(concrete, name)).parameters
            assert list(wanted) == list(actual), name
            for key, parameter in wanted.items():
                assert parameter.kind == actual[key].kind, (name, key)
                has_default = parameter.default is not inspect.Parameter.empty
                assert has_default == (actual[key].default is not inspect.Parameter.empty), (
                    name,
                    key,
                )
            # CI has no type checker: a sync method turning async (or back) must fail here.
            assert inspect.iscoroutinefunction(getattr(port, name)) == (
                inspect.iscoroutinefunction(getattr(concrete, name))
            ), name


def test_the_bridge_calls_only_what_its_ports_declare():
    # The tests hand Bridge a real Store and MuseClient, so a call to a method missing from
    # the port would pass at runtime; read the source to catch it (#61).
    import inspect
    import re
    import typing

    from muse_discord_bridge import bridge as bridge_module
    from muse_discord_bridge.bridge import MusePort, StorePort

    source = inspect.getsource(bridge_module)
    for attribute, port in (("_store", StorePort), ("_muse", MusePort)):
        called = set(re.findall(rf"self\.{attribute}\.(\w+)", source))
        assert called, attribute  # the pattern still matches how Bridge holds the port
        assert called <= typing.get_protocol_members(port), sorted(
            called - typing.get_protocol_members(port)
        )


# --- the thread's title follows the side chat's name (#76) --------------------------------


def sessions_updated(session_id: str, title: Any) -> dict[str, Any]:
    """A ``sessions.updated`` event as a subscribed side chat gets it (seen on a device)."""
    return {
        "type": "event",
        "event": "sessions.updated",
        "payload": {
            "change": "activity",
            "session_id": session_id,
            "updated_at_ms": 1765843200000,
            "session": {
                "session_id": session_id,
                "title": title,
                "snippet": "…",
                "archived": False,
                "is_thread": True,
                "is_primary": False,
                "pinned": False,
                "status": "idle",
                "unread_count": 1,
            },
        },
    }


TITLE_TIMING = replace(FAST, title_rename_interval_s=0.2, title_rename_timeout_s=0.5)


async def subscribed_thread(fake: FakeMusegadget, store: Store, bridge: Bridge) -> tuple[str, Any]:
    bridge.handle_message(forum_message(is_starter=True))
    await fake.wait_sent(1)
    session = session_of(store)
    return session, await fake.wait_subscribed(session)


async def read_so_far(sub: Any, port: FakeDiscordPort, session: str, key: str) -> None:
    """Push a reply and wait for its post: every event pushed before it has been read."""
    await sub.push(reply_event(session, key, f"返答 {key}"))
    await wait_until(lambda: any(p.content == f"返答 {key}" for p in port.posts))


@pytest.fixture
async def title_bridge(fake, store, port) -> AsyncIterator[Bridge]:
    """A bridge with BRIDGE_SYNC_THREAD_TITLE on."""
    b = make_bridge(fake, store, port, sync_thread_title=True, timing=TITLE_TIMING)
    await b.start()
    yield b
    await b.stop()


async def test_the_thread_is_not_renamed_unless_the_setting_is_on(fake, store, port, bridge):
    session, sub = await subscribed_thread(fake, store, bridge)

    await sub.push(sessions_updated(session, "\N{SLEEPING SYMBOL} 旅行の計画"))
    await read_so_far(sub, port, session, "a-1")

    assert port.rename_attempts == 0
    assert store.applied_thread_title_sha256(THREAD_ID) is None


async def test_the_thread_is_renamed_once_to_the_side_chats_name(
    fake, store, port, title_bridge, caplog
):
    session, sub = await subscribed_thread(fake, store, title_bridge)

    with caplog.at_level(logging.DEBUG):
        await sub.push(sessions_updated(session, "\N{SLEEPING SYMBOL} 旅行の計画"))
        assert await port.wait_renames(1) == [(THREAD_ID, "旅行の計画")]
        # Every message updates the side chat; only the activity emoji changes.
        await sub.push(sessions_updated(session, "\N{SLEEPING SYMBOL} 旅行の計画"))
        await sub.push(sessions_updated(session, "\N{HIGH VOLTAGE SIGN} 旅行の計画"))
        await read_so_far(sub, port, session, "a-1")
        await asyncio.sleep(0.3)  # past the interval

    assert port.rename_attempts == 1
    assert store.applied_thread_title_sha256(THREAD_ID) == text_sha256("旅行の計画")
    assert all("旅行" not in str(r.__dict__) for r in caplog.records)


async def test_names_that_change_quickly_are_applied_newest_only(fake, store, port, title_bridge):
    session, sub = await subscribed_thread(fake, store, title_bridge)

    await sub.push(sessions_updated(session, "一つ目"))
    await port.wait_renames(1)
    await sub.push(sessions_updated(session, "二つ目"))
    await sub.push(sessions_updated(session, "三つ目"))
    renames = await port.wait_renames(2)
    await asyncio.sleep(0.3)

    assert renames == [(THREAD_ID, "一つ目"), (THREAD_ID, "三つ目")]


async def test_another_side_chats_name_and_emoji_only_names_are_ignored(
    fake, store, port, title_bridge
):
    session, sub = await subscribed_thread(fake, store, title_bridge)

    await sub.push(sessions_updated("another-session", "別のチャット"))
    await sub.push(sessions_updated(session, "\N{SLEEPING SYMBOL}"))
    await read_so_far(sub, port, session, "a-1")
    await asyncio.sleep(0.05)

    assert port.rename_attempts == 0


async def test_a_thread_archived_before_its_rename_is_due_is_not_renamed(
    fake, store, port, title_bridge
):
    session, sub = await subscribed_thread(fake, store, title_bridge)
    await sub.push(sessions_updated(session, "一つ目"))
    await port.wait_renames(1)
    await sub.push(sessions_updated(session, "二つ目"))  # waits for the interval
    await read_so_far(sub, port, session, "a-1")

    title_bridge.handle_thread_update(THREAD_ID, closed=True)
    await asyncio.sleep(0.3)

    assert port.renames == [(THREAD_ID, "一つ目")]


async def test_a_deleted_thread_is_not_renamed(fake, store, port, title_bridge):
    session, sub = await subscribed_thread(fake, store, title_bridge)
    await sub.push(sessions_updated(session, "一つ目"))
    await port.wait_renames(1)
    await sub.push(sessions_updated(session, "二つ目"))
    await read_so_far(sub, port, session, "a-1")

    title_bridge.handle_thread_delete(THREAD_ID)
    await asyncio.sleep(0.3)

    assert port.renames == [(THREAD_ID, "一つ目")]


async def test_a_failed_rename_is_only_a_warning(fake, store, port, title_bridge, caplog):
    port.script_rename(DiscordError("discord answered HTTP 403 (Forbidden)", permanent=True))
    session, sub = await subscribed_thread(fake, store, title_bridge)

    with caplog.at_level(logging.WARNING):
        await sub.push(sessions_updated(session, "旅行の計画"))
        await port.wait_rename_attempts(1)
        await read_so_far(sub, port, session, "a-1")  # replies still go

    [warning] = [r for r in caplog.records if "rename" in r.getMessage()]
    assert warning.thread_id == THREAD_ID
    assert store.applied_thread_title_sha256(THREAD_ID) is None

    await asyncio.sleep(0.25)  # the next update of the side chat tries again
    await sub.push(sessions_updated(session, "旅行の計画"))
    assert await port.wait_renames(1) == [(THREAD_ID, "旅行の計画")]


async def test_a_restart_does_not_rename_the_thread_again(fake, store, port):
    first = make_bridge(fake, store, port, sync_thread_title=True, timing=TITLE_TIMING)
    await first.start()
    session, sub = await subscribed_thread(fake, store, first)
    await sub.push(sessions_updated(session, "旅行の計画"))
    await port.wait_renames(1)
    await first.stop()

    fake.known_sessions.add(session)
    second = make_bridge(fake, store, port, sync_thread_title=True, timing=TITLE_TIMING)
    await second.start()
    try:
        await wait_until(lambda: [r.get("op") for r in fake.requests].count("subscribe_chat") == 2)
        sub = await fake.wait_subscribed(session)
        await sub.push(sessions_updated(session, "旅行の計画"))
        await read_so_far(sub, port, session, "a-2")
        await asyncio.sleep(0.05)
    finally:
        await second.stop()

    assert port.rename_attempts == 1


@pytest.mark.parametrize("update_first", [True, False])
async def test_a_moderator_post_does_not_reopen_a_locked_thread(
    fake, store, port, title_bridge, update_first
):
    session, sub = await subscribed_thread(fake, store, title_bridge)
    await sub.push(sessions_updated(session, "前の名前"))
    await port.wait_renames(1)
    await sub.push(sessions_updated(session, "ロック後には付けない"))
    await read_so_far(sub, port, session, "before-lock")
    if update_first:
        title_bridge.handle_thread_update(THREAD_ID, closed=True, locked=True)
    msg = replace(forum_message(), thread_locked=True)
    assert title_bridge.handle_message(msg)
    await sub.wait_closed()
    await fake.wait_sent(2)
    await asyncio.sleep(TITLE_TIMING.title_rename_interval_s + 0.05)
    assert store.get_thread(THREAD_ID).status == "archived"
    assert subscribe_count(fake, session) == 1
    assert port.renames == [(THREAD_ID, "前の名前")]

    title_bridge.handle_thread_update(THREAD_ID, closed=False)
    await fake.wait_subscribed(session)
    assert store.get_thread(THREAD_ID).status == "active"


async def test_renames_stop_when_draining_starts_without_logging_a_closed_thread(
    fake, store, port, caplog
):
    timing = replace(TITLE_TIMING, reply_wait_on_stop_s=3)
    b = make_bridge(fake, store, port, sync_thread_title=True, timing=timing)
    await b.start()
    session, sub = await subscribed_thread(fake, store, b)
    await sub.push(sessions_updated(session, "一つ目"))
    await port.wait_renames(1)
    await sub.push(sessions_updated(session, "二つ目"))
    await wait_until(lambda: THREAD_ID in b._titles._pending)
    with caplog.at_level(logging.INFO):
        stopping = asyncio.create_task(b.stop())
        try:
            await wait_until(lambda: b._draining)
            await sub.push(sessions_updated(session, "三つ目"))
            await asyncio.sleep(timing.title_rename_interval_s + 0.05)
            assert not stopping.done()
            assert port.renames == [(THREAD_ID, "一つ目")]
            assert "not renaming a closed thread" not in caplog.text
        finally:
            b.cut_reply_wait_short()
            await stopping
