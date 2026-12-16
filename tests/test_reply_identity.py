"""Synthetic ID reuse must not turn another speaker's or chat's message into an edit (#87)."""

import logging

import pytest

from muse_discord_bridge.bridge import chunk_nonce
from muse_discord_bridge.correction_report import summarize
from muse_discord_bridge.logging_setup import JsonFormatter
from muse_discord_bridge.muse.events import (
    AssistantCorrection,
    AssistantReply,
    ReplyAssembler,
    UserMessage,
)
from muse_discord_bridge.store import Store, text_sha256
from tests.fakes.fake_musegadget import FakeMusegadget
from tests.fakes.fake_port import FakeDiscordPort
from tests.test_bridge import (
    OTHER_THREAD_ID,
    THREAD_ID,
    A,
    I,
    make_bridge,
    outbound_state,
    posted_reply,
    reply_event,
    subscribed,
    user_event,
    wait_text,
    wait_until,
)
from tests.test_muse_events import SESSION, ev


@pytest.mark.parametrize("user_first", [True, False])
def test_each_role_can_send_the_same_id_and_only_the_assistant_can_correct_it(user_first):
    assembler = ReplyAssembler(SESSION, relay_user_messages=True)
    roles = ["user", "assistant"] if user_first else ["assistant", "user"]
    for role in roles:
        row = ev("message." + role, message_id="same", content=role)
        [message] = assembler.feed(row)
        assert isinstance(message, UserMessage if role == "user" else AssistantReply)
        assert assembler.feed(row) == []
    assert not assembler.feed(ev("message.user", message_id="same", content="another user row"))
    assert assembler.feed(ev("message.assistant", message_id="same", content="fixed")) == [
        AssistantCorrection(SESSION, "same", "fixed")
    ]


def test_a_user_row_does_not_hide_a_stream_with_the_same_id():
    assembler = ReplyAssembler(SESSION, relay_user_messages=True)
    assembler.feed(ev("delta.message_start", message_id="same"))
    assembler.feed(ev("delta.text_append", message_id="same", text="reply"))
    assert assembler.feed(ev("message.user", message_id="same", content="user")) == [
        UserMessage(SESSION, "same", "user")
    ]
    assert assembler.feed(ev("delta.message_done", message_id="same")) == [
        AssistantReply(SESSION, "same", "reply", None)
    ]


@pytest.mark.parametrize("other_chat", [True, False], ids=["other-chat", "user-key"])
async def test_a_collision_is_posted_and_corrected_independently(other_chat, caplog):
    caplog.set_level(logging.INFO, logger="muse_discord_bridge")
    async with FakeMusegadget() as server:
        with Store(":memory:") as store:
            port = FakeDiscordPort()
            bridge = make_bridge(
                server, store, port, edit_corrections=True, relay_muse_user_messages=True
            )
            await bridge.start()
            try:
                first, sid = await subscribed(server, store, bridge)
                if other_chat:
                    key = "shared"
                    await posted_reply(first, store, port, sid, "元の返答", key=key)
                    sub, session = await subscribed(server, store, bridge, OTHER_THREAD_ID)
                else:
                    key = "user:shared"
                    await first.push(user_event(sid, "shared", "利用者の投稿"))
                    await wait_until(lambda: outbound_state(store, key) == "posted")
                    sub, session = first, sid
                original = store.get_outbound(key)
                assert store.find_outbound(key, session) is None
                await sub.push(reply_event(session, key, "元の返答"))
                corrected = A + "\n\n" + I
                await sub.push(reply_event(session, key, corrected))
                await port.wait_posts(3)
                later = store.find_outbound(key, session)
                await wait_text(store, later.muse_message_id, corrected)
                assert store.get_outbound(key) == original
                assert port.posts[1].username is None
                assert port.edits == [
                    (OTHER_THREAD_ID if other_chat else THREAD_ID, port.posts[1].message_id, A)
                ]
                assert not port.deletes
                report = summarize(JsonFormatter().format(r) for r in caplog.records)
                assert report["detected"] == report["completed"] == 1
                assert report["replies_posted"] == (2 if other_chat else 1)
                if other_chat:
                    # Identical original and corrected texts, different edit nonces.
                    await first.push(reply_event(sid, key, corrected))
                    await wait_text(store, key, corrected)
                    assert port.edits[-1] == (THREAD_ID, port.posts[0].message_id, A)
                    assert len(port.posts) == 4
                else:
                    assert port.posts[0].username == "Muse アプリ"
                assert len(set(port.nonces)) == len(port.nonces)
            finally:
                await bridge.stop()


@pytest.mark.parametrize("user", [True, False])
async def test_a_colliding_pending_post_resumes_with_the_same_nonce_and_role(tmp_path, user):
    path = tmp_path / "ledger.db"
    with Store(path) as store:
        a, b = [
            store.ensure_thread(thread_id=t, forum_channel_id=2, guild_id=3, title="t").session_id
            for t in (THREAD_ID, OTHER_THREAD_ID)
        ]
        first = store.accept_outbound("same", a, "first", user=user)
        store.mark_outbound_posted(first.muse_message_id, [10])
        second = store.accept_outbound("same", b, A + "\n\n" + I, user=user)
        key = second.muse_message_id
        store.record_outbound_chunk(key, 11)
        assert key != first.muse_message_id

    async with FakeMusegadget() as server:
        with Store(path) as store:
            port = FakeDiscordPort()
            bridge = make_bridge(server, store, port, relay_muse_user_messages=True)
            await bridge.start()
            try:
                await wait_until(lambda: outbound_state(store, key) == "posted")
                [post] = port.posts
                assert (post.thread_id, post.content) == (OTHER_THREAD_ID, I)
                assert post.username == ("Muse アプリ" if user else None)
                assert post.nonce == chunk_nonce(key, 1)
                assert store.find_outbound("same", b, user=user).discord_message_ids == [
                    11,
                    post.message_id,
                ]
                assert store.find_outbound("same", a, user=user).discord_message_ids == [10]
                for session in (a, b):
                    assert store.accept_outbound("same", session, "replay", user=user) is None
            finally:
                await bridge.stop()


async def test_a_wire_id_cannot_reuse_a_corrections_nonce():
    async with FakeMusegadget() as server:
        with Store(":memory:") as store:
            port = FakeDiscordPort()
            bridge = make_bridge(server, store, port, edit_corrections=True)
            await bridge.start()
            try:
                sub, sid = await subscribed(server, store, bridge)
                corrected = A + "\n\n" + I
                await posted_reply(sub, store, port, sid, "first", key="same")
                await sub.push(reply_event(sid, "same", corrected))
                await wait_text(store, "same", corrected)
                lookalike = f"same:{text_sha256('first')}>{text_sha256(corrected)}"
                await posted_reply(sub, store, port, sid, corrected, key=lookalike)
                assert len(set(port.nonces)) == len(port.nonces) == 4
            finally:
                await bridge.stop()
