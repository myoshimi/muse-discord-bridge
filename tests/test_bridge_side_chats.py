"""Side chats made in the Muse app, synced to forum threads (#78).

The main chat's subscription (no ``session_id``) gets a ``sessions.updated`` for every other
side chat that gets a message (seen on a device). FakeMusegadget plays the service, a fake
Discord port the forum.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest

from muse_discord_bridge.bridge import Bridge, DiscordError
from muse_discord_bridge.discord_io.formatting import format_for_muse, format_muse_user_message
from muse_discord_bridge.side_chat_sync import starter_message
from muse_discord_bridge.store import Store
from tests.fakes.fake_musegadget import FakeMusegadget
from tests.fakes.fake_port import FakeDiscordPort
from tests.test_bridge import (
    FAST,
    THREAD_ID,
    forum_message,
    make_bridge,
    reply_event,
    session_of,
    user_event,
    wait_until,
)

APP_CHAT = "app-chat-1"
OTHER_APP_CHAT = "app-chat-2"
MARKER = "[discord]"
SECRET = "秘密の旅行の計画"  # never logged

SYNC_TIMING = replace(
    FAST, side_chat_retry_s=0.05, title_rename_interval_s=0.2, title_rename_timeout_s=0.5
)


def app_update(
    session_id: str = APP_CHAT,
    title: Any = f"\N{SLEEPING SYMBOL} {SECRET} {MARKER}",
    *,
    snippet: str = "最新のメッセージ",
    archived: bool = False,
    is_primary: bool = False,
) -> dict[str, Any]:
    """``sessions.updated`` as the main chat's subscription got it for another side chat."""
    return {
        "type": "event",
        "event": "sessions.updated",
        "payload": {
            "change": "activity",
            "session_id": session_id,
            "session": {
                "session_id": session_id,
                "title": title,
                "snippet": snippet,
                "archived": archived,
                "is_thread": not is_primary,
                "is_primary": is_primary,
            },
        },
    }


@pytest.fixture
async def fake() -> AsyncIterator[FakeMusegadget]:
    async with FakeMusegadget() as server:
        server.known_sessions.update({APP_CHAT, OTHER_APP_CHAT})  # made in the Muse app
        yield server


@pytest.fixture
def store(tmp_path) -> Any:
    with Store(tmp_path / "bridge.sqlite3") as s:
        yield s


@pytest.fixture
def port() -> FakeDiscordPort:
    return FakeDiscordPort()


def syncing_bridge(fake: FakeMusegadget, store: Store, port: FakeDiscordPort, **kwargs: Any):
    kwargs.setdefault("timing", SYNC_TIMING)
    return make_bridge(fake, store, port, sync_muse_side_chats=True, **kwargs)


@pytest.fixture
async def bridge(fake, store, port) -> AsyncIterator[Bridge]:
    b = syncing_bridge(fake, store, port)
    await b.start()
    yield b
    await b.stop()


async def synced_thread(fake, port, store, *, session_id: str = APP_CHAT) -> tuple[int, Any]:
    """Show the main chat a marked side chat; return its new thread and subscription."""
    main = await fake.wait_subscribed(None)
    await main.push(app_update(session_id))
    sub = await fake.wait_subscribed(session_id)
    await wait_until(lambda: store.get_thread_by_session(session_id) is not None)
    return store.get_thread_by_session(session_id).thread_id, sub


def subscribe_requests(fake: FakeMusegadget, session_id: str | None) -> int:
    return sum(
        1
        for r in fake.requests
        if r.get("op") == "subscribe_chat" and r.get("session_id") == session_id
    )


# --- finding side chats ---------------------------------------------------------------------


async def test_the_main_chat_is_not_followed_unless_the_setting_is_on(fake, store, port):
    b = make_bridge(fake, store, port)
    await b.start()
    try:
        b.handle_message(forum_message())
        await fake.wait_subscribed(session_of(store))
        await asyncio.sleep(0.02)
    finally:
        await b.stop()

    assert subscribe_requests(fake, None) == 0


async def test_a_marked_side_chat_gets_a_thread_and_its_replies(fake, store, port, bridge, caplog):
    caplog.set_level(logging.DEBUG)
    thread_id, sub = await synced_thread(fake, port, store)

    assert port.created_threads == [(SECRET, starter_message("最新のメッセージ", MARKER))]
    mapping = store.get_thread(thread_id)
    assert (mapping.session_id, mapping.origin, mapping.status) == (APP_CHAT, "muse", "active")
    assert mapping.title == SECRET

    await sub.push(reply_event(APP_CHAT, "a-1", "返答です"))

    posts = await port.wait_posts(1)
    assert [(p.thread_id, p.content) for p in posts] == [(thread_id, "返答です")]
    assert all(SECRET not in str(r.__dict__) for r in caplog.records)
    assert all("最新のメッセージ" not in str(r.__dict__) for r in caplog.records)


@pytest.mark.parametrize(
    "update",
    [
        pytest.param(app_update(title=SECRET), id="no-marker"),
        pytest.param(app_update(archived=True), id="archived-in-the-app"),
        pytest.param(app_update(is_primary=True), id="the-main-chat"),
        pytest.param(app_update(title=None), id="no-title"),
    ],
)
async def test_other_side_chats_are_left_alone(fake, store, port, bridge, update):
    main = await fake.wait_subscribed(None)

    await main.push(update)
    await main.push(app_update(OTHER_APP_CHAT))  # read after the first
    await port.wait_created_threads(1)
    await asyncio.sleep(0.02)

    assert len(port.created_threads) == 1
    assert store.get_thread_by_session(APP_CHAT) is None
    assert subscribe_requests(fake, APP_CHAT) == 0


async def test_a_side_chat_seen_twice_quickly_gets_one_thread(fake, store, port, bridge):
    port.hold_create_thread()
    main = await fake.wait_subscribed(None)

    await main.push(app_update())
    await port.wait_create_thread_attempts(1)
    await main.push(app_update())  # Muse's reply: another update while the thread is made
    await main.push(app_update(OTHER_APP_CHAT))
    await port.wait_create_thread_attempts(2)
    port.release_create_thread()
    await port.wait_created_threads(2)
    await main.push(app_update())  # once mapped
    await asyncio.sleep(0.05)

    assert port.create_thread_attempts == 2
    assert subscribe_requests(fake, APP_CHAT) == 1


async def test_a_reply_that_comes_while_the_thread_is_made_is_posted_to_it(
    fake, store, port, bridge
):
    # On a device the reply to the message that showed the side chat came about 1 s after
    # subscribing: the subscription opens first, and its events wait for the thread.
    port.hold_create_thread()
    main = await fake.wait_subscribed(None)
    await main.push(app_update())
    sub = await fake.wait_subscribed(APP_CHAT)

    await sub.push(reply_event(APP_CHAT, "a-1", "すぐの返答"))
    await asyncio.sleep(0.02)
    assert port.posts == []
    port.release_create_thread()

    posts = await port.wait_posts(1)
    assert posts[0].content == "すぐの返答"
    assert posts[0].thread_id == store.get_thread_by_session(APP_CHAT).thread_id


async def test_a_restart_follows_the_synced_side_chat_without_a_second_thread(fake, store, port):
    first = syncing_bridge(fake, store, port)
    await first.start()
    thread_id, old = await synced_thread(fake, port, store)
    await first.stop()
    await old.wait_closed()

    second = syncing_bridge(fake, store, port)
    await second.start()
    try:
        sub = await fake.wait_subscribed(APP_CHAT)
        main = await fake.wait_subscribed(None)
        await main.push(app_update())
        await sub.push(reply_event(APP_CHAT, "a-2", "再起動後"))
        posts = await port.wait_posts(1)
    finally:
        await second.stop()

    assert len(port.created_threads) == 1
    assert (posts[0].thread_id, posts[0].content) == (thread_id, "再起動後")


async def test_a_failed_thread_is_tried_again_on_a_later_update(fake, store, port, bridge, caplog):
    port.script_create_thread(DiscordError("discord answered HTTP 403 (Forbidden)", permanent=True))
    main = await fake.wait_subscribed(None)

    with caplog.at_level(logging.WARNING):
        await main.push(app_update())
        await port.wait_create_thread_attempts(1)
        await wait_until(lambda: not fake.subscriptions(APP_CHAT))
        await main.push(app_update())  # too soon: not tried yet
        await asyncio.sleep(0.01)
    assert port.create_thread_attempts == 1
    assert store.get_thread_by_session(APP_CHAT) is None
    [warning] = [r for r in caplog.records if "thread" in r.getMessage()]
    assert warning.session_id == APP_CHAT

    await asyncio.sleep(0.06)
    await main.push(app_update())
    await port.wait_created_threads(1)
    await wait_until(lambda: store.get_thread_by_session(APP_CHAT) is not None)


async def test_the_main_chat_is_followed_again_when_its_subscription_ends(
    fake, store, port, bridge
):
    await fake.wait_subscribed(None)
    await fake.end_subscriptions(None)

    main = await fake.wait_subscribed(None)
    await main.push(app_update())

    await port.wait_created_threads(1)
    assert subscribe_requests(fake, None) == 2


async def test_stop_closes_the_main_chat_subscription(fake, store, port):
    b = syncing_bridge(fake, store, port)
    await b.start()
    main = await fake.wait_subscribed(None)

    await b.stop()

    await main.wait_closed()


# --- relaying a synced side chat ------------------------------------------------------------


async def test_what_a_person_types_in_a_synced_side_chat_is_posted(fake, store, port, bridge):
    # Whatever BRIDGE_RELAY_MUSE_USER_MESSAGES says: syncing the side chat asked for it.
    thread_id, sub = await synced_thread(fake, port, store)

    await sub.push(user_event(APP_CHAT, "u-1", "アプリから"))

    posts = await port.wait_posts(1)
    assert (posts[0].thread_id, posts[0].content) == (
        thread_id,
        format_muse_user_message("アプリから"),
    )


async def test_a_post_in_a_synced_thread_goes_to_its_side_chat_and_does_not_echo(
    fake, store, port, bridge
):
    thread_id, sub = await synced_thread(fake, port, store)
    msg = forum_message(thread_id, title=SECRET)

    assert bridge.handle_message(msg) is True

    [sent] = await fake.wait_sent(1)
    assert sent == {"message": format_for_muse(msg), "session_id": APP_CHAT}
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")
    # The echo of our own send, by its id and by its text, is not posted back.
    ack_id = store.get_inbound(msg.message_id).muse_message_id
    await sub.push(user_event(APP_CHAT, ack_id, "(our text)"))
    await sub.push(user_event(APP_CHAT, "other-id", format_for_muse(msg)))
    await sub.push(reply_event(APP_CHAT, "a-1", "返答"))
    await port.wait_posts(1)
    await asyncio.sleep(0.02)
    assert [p.content for p in port.posts] == ["返答"]


async def test_user_messages_of_threads_started_in_discord_follow_the_setting(
    fake, store, port, bridge
):
    bridge.handle_message(forum_message())
    session = session_of(store)
    sub = await fake.wait_subscribed(session)

    await sub.push(user_event(session, "u-1", "アプリから"))
    await sub.push(reply_event(session, "a-1", "返答"))

    await port.wait_posts(1)
    await asyncio.sleep(0.02)
    assert [p.content for p in port.posts] == ["返答"]


# --- when the marker goes ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "update",
    [
        pytest.param(app_update(title=SECRET), id="marker-removed"),
        pytest.param(app_update(archived=True), id="archived-in-the-app"),
    ],
)
async def test_a_side_chat_no_longer_marked_is_not_synced_until_marked_again(
    fake, store, port, bridge, update
):
    thread_id, sub = await synced_thread(fake, port, store)
    main = await fake.wait_subscribed(None)

    await main.push(update)

    await sub.wait_closed()
    await wait_until(lambda: store.get_thread(thread_id).status == "archived")
    assert store.get_thread(thread_id).unsynced_at is not None
    # A post in the thread does not reach the side chat meanwhile, and is marked.
    msg = forum_message(thread_id)
    bridge.handle_message(msg)
    await port.wait_reactions(1)
    assert port.reactions[0][:2] == (thread_id, msg.message_id)
    assert fake.sent == []
    assert store.get_inbound(msg.message_id).state == "failed"
    # Discord reopening the thread does not sync it either.
    bridge.handle_thread_update(thread_id, closed=False)
    assert store.get_thread(thread_id).status == "archived"

    await main.push(app_update())

    sub = await fake.wait_subscribed(APP_CHAT)
    mapping = store.get_thread(thread_id)
    assert (mapping.status, mapping.unsynced_at) == ("active", None)
    await sub.push(reply_event(APP_CHAT, "a-1", "再開"))
    await port.wait_posts(1)
    assert len(port.created_threads) == 1


async def test_a_thread_closed_on_discord_is_taken_up_again_by_activity_in_the_app(
    fake, store, port, bridge
):
    # Forum threads archive themselves when idle; a new message in the side chat reopens it.
    thread_id, sub = await synced_thread(fake, port, store)
    main = await fake.wait_subscribed(None)
    bridge.handle_thread_update(thread_id, closed=True)
    await sub.wait_closed()

    await main.push(app_update())

    await fake.wait_subscribed(APP_CHAT)
    assert store.get_thread(thread_id).status == "active"


async def test_a_thread_deleted_on_discord_is_never_taken_up_again(fake, store, port, bridge):
    thread_id, sub = await synced_thread(fake, port, store)
    main = await fake.wait_subscribed(None)
    bridge.handle_thread_delete(thread_id)
    await sub.wait_closed()

    await main.push(app_update())
    await main.push(app_update(OTHER_APP_CHAT))
    await port.wait_created_threads(2)
    await asyncio.sleep(0.02)

    assert store.get_thread(thread_id).status == "archived"
    assert store.get_thread(thread_id).deleted_at is not None
    assert subscribe_requests(fake, APP_CHAT) == 1


async def test_the_marker_never_concerns_a_thread_started_in_discord(fake, store, port, bridge):
    bridge.handle_message(forum_message())
    session = session_of(store)
    await fake.wait_subscribed(session)
    main = await fake.wait_subscribed(None)

    await main.push(app_update(session, title="名前に目印なし"))
    await main.push(app_update(session, archived=True))
    await main.push(app_update(OTHER_APP_CHAT))
    await port.wait_created_threads(1)

    assert store.get_thread(THREAD_ID).status == "active"
    assert fake.subscriptions(session)
    assert port.created_threads == [(SECRET, starter_message("最新のメッセージ", MARKER))]


# --- thread titles (#76) ----------------------------------------------------------------------


async def test_title_sync_leaves_the_marker_out_of_a_synced_threads_name(fake, store, port):
    b = syncing_bridge(fake, store, port, sync_thread_title=True)
    await b.start()
    try:
        thread_id, sub = await synced_thread(fake, port, store)
        # The side chat's own update with the name the thread already has: no rename.
        await sub.push(app_update(title=f"\N{HIGH VOLTAGE SIGN} {SECRET} {MARKER}"))
        await sub.push(reply_event(APP_CHAT, "a-1", "x"))
        await port.wait_posts(1)
        assert port.rename_attempts == 0

        await sub.push(app_update(title=f"\N{SLEEPING SYMBOL} 新しい名前 {MARKER}"))
        assert await port.wait_renames(1) == [(thread_id, "新しい名前")]
    finally:
        await b.stop()


# --- review of #83 --------------------------------------------------------------------------


async def test_turned_off_a_synced_side_chat_is_neither_followed_nor_sent_to(fake, store, port):
    # C1: with the setting off, nothing of a side chat synced before is relayed either way.
    first = syncing_bridge(fake, store, port)
    await first.start()
    thread_id, old = await synced_thread(fake, port, store)
    await first.stop()
    await old.wait_closed()

    off = make_bridge(fake, store, port, timing=SYNC_TIMING)
    await off.start()
    try:
        await asyncio.sleep(0.02)
        assert subscribe_requests(fake, APP_CHAT) == 1
        assert subscribe_requests(fake, None) == 1  # only the first bridge's
        msg = forum_message(thread_id)
        assert off.handle_message(msg) is True
        await port.wait_reactions(1)
        assert port.reactions[0][:2] == (thread_id, msg.message_id)
        assert store.get_inbound(msg.message_id).state == "failed"
        off.handle_thread_update(thread_id, closed=True)
        off.handle_thread_update(thread_id, closed=False)
        await asyncio.sleep(0.02)
    finally:
        await off.stop()

    assert fake.sent == []
    assert subscribe_requests(fake, APP_CHAT) == 1


@pytest.mark.parametrize("unsynced", [True, False], ids=["unsynced", "turned-off"])
async def test_a_pending_post_of_a_synced_thread_not_relayed_now_fails_at_start(
    fake, store, port, unsynced
):
    # M4: a post left pending by the last run is not sent once its side chat is not synced.
    store.adopt_session(
        thread_id=3000, forum_channel_id=100, guild_id=10, title="t", session_id=APP_CHAT
    )
    store.accept_inbound(7001, 3000)
    if unsynced:
        store.unsync_thread(3000)
    b = (syncing_bridge if unsynced else make_bridge)(fake, store, port, timing=SYNC_TIMING)
    await b.start()
    try:
        await port.wait_reactions(1)
    finally:
        await b.stop()

    assert port.reactions[0][:2] == (3000, 7001)
    assert store.get_inbound(7001).state == "failed"
    assert port.fetches == []
    assert fake.sent == []


async def test_the_side_chats_own_update_without_the_marker_stops_it_at_once(
    fake, store, port, bridge
):
    # I1: the side chat's own socket may read a message before the main chat's socket reads
    # the update; what comes after the update on the same socket is not posted.
    thread_id, sub = await synced_thread(fake, port, store)

    await sub.push(app_update(title=SECRET))
    await sub.push(user_event(APP_CHAT, "u-1", "もう出さない"))
    await sub.push(reply_event(APP_CHAT, "a-1", "もう出さない"))

    await sub.wait_closed()
    await asyncio.sleep(0.05)
    assert port.posts == []
    assert store.get_thread(thread_id).unsynced_at is not None


async def test_a_marker_removed_while_the_thread_is_made_leaves_it_unsynced(
    fake, store, port, bridge
):
    # I2
    port.hold_create_thread()
    main = await fake.wait_subscribed(None)
    await main.push(app_update())
    sub = await fake.wait_subscribed(APP_CHAT)
    await port.wait_create_thread_attempts(1)

    await main.push(app_update(title=SECRET))
    await main.push(app_update(OTHER_APP_CHAT))  # read after the one above
    await port.wait_create_thread_attempts(2)
    await sub.push(user_event(APP_CHAT, "u-1", "出さない"))
    port.release_create_thread()

    await sub.wait_closed()
    await wait_until(lambda: store.get_thread_by_session(APP_CHAT) is not None)
    mapping = store.get_thread_by_session(APP_CHAT)
    assert (mapping.status, mapping.unsynced_at is not None) == ("archived", True)
    await asyncio.sleep(0.05)
    assert all(p.thread_id != mapping.thread_id for p in port.posts)


async def test_title_sync_never_names_a_thread_after_a_name_without_the_marker(fake, store, port):
    # I3
    b = syncing_bridge(fake, store, port, sync_thread_title=True)
    await b.start()
    try:
        thread_id, sub = await synced_thread(fake, port, store)
        await sub.push(app_update(title="\N{SLEEPING SYMBOL} 別の名前"))
        await sub.wait_closed()
        await asyncio.sleep(0.3)
    finally:
        await b.stop()

    assert port.rename_attempts == 0


async def test_making_a_thread_that_takes_too_long_is_given_up_without_retrying_at_once(
    fake, store, port, caplog
):
    # M1: it may have been made all the same, so it is not made again before the usual wait.
    b = syncing_bridge(
        fake, store, port, timing=replace(SYNC_TIMING, side_chat_create_timeout_s=0.05)
    )
    await b.start()
    try:
        port.hold_create_thread()
        main = await fake.wait_subscribed(None)
        with caplog.at_level(logging.WARNING):
            await main.push(app_update())
            await port.wait_create_thread_attempts(1)
            await wait_until(
                lambda: not fake.subscriptions(APP_CHAT) and "timed out" in caplog.text
            )
            await main.push(app_update())
            await asyncio.sleep(0.02)
    finally:
        port.release_create_thread()
        await b.stop()

    assert port.create_thread_attempts == 1
    [warning] = [r for r in caplog.records if "timed out" in r.getMessage()]
    assert warning.session_id == APP_CHAT


async def test_a_thread_made_but_not_recorded_is_logged_apart(fake, store, port, bridge, caplog):
    # M2: the thread exists on Discord; say so, with its ID.
    store.adopt_session(
        thread_id=3000, forum_channel_id=100, guild_id=10, title="t", session_id="other"
    )  # the ID the fake port gives first
    main = await fake.wait_subscribed(None)

    with caplog.at_level(logging.WARNING):
        await main.push(app_update())
        await port.wait_created_threads(1)
        await wait_until(lambda: "could not record" in caplog.text)

    [warning] = [r for r in caplog.records if "could not record" in r.getMessage()]
    assert (warning.session_id, warning.thread_id) == (APP_CHAT, 3000)


async def test_failures_are_forgotten_once_their_wait_is_over(fake, store, port, bridge):
    # M3
    port.script_create_thread(DiscordError("403", permanent=True))
    main = await fake.wait_subscribed(None)
    await main.push(app_update())
    await port.wait_create_thread_attempts(1)
    await wait_until(lambda: APP_CHAT in bridge._adopt_failed_at)

    await asyncio.sleep(0.06)
    await main.push(app_update(OTHER_APP_CHAT))
    await port.wait_created_threads(1)

    assert APP_CHAT not in bridge._adopt_failed_at


async def test_app_activity_cannot_reopen_a_locked_thread(fake, store, port, bridge):
    thread_id, sub = await synced_thread(fake, port, store)
    main = await fake.wait_subscribed(None)
    bridge.handle_thread_update(thread_id, closed=True, locked=True)
    await sub.wait_closed()
    await main.push(app_update())
    # A later update for another chat proves the first one was processed.
    await main.push(app_update(OTHER_APP_CHAT))
    await fake.wait_subscribed(OTHER_APP_CHAT)
    assert store.get_thread(thread_id).status == "archived"
    assert subscribe_requests(fake, APP_CHAT) == 1

    bridge.handle_thread_update(thread_id, closed=False)
    await fake.wait_subscribed(APP_CHAT)
    assert store.get_thread(thread_id).status == "active"
