"""Posting replies through a forum webhook under the Muse's name (#19).

The forum channel and its webhooks are fakes; the client is a real BridgeBot, so the
loop-prevention test runs the real ``on_message``.
"""

from __future__ import annotations

import asyncio
import logging
import typing
from datetime import timedelta
from typing import Any

import aiohttp
import discord
import pytest

from muse_discord_bridge.bridge import DiscordError, DiscordPort
from muse_discord_bridge.discord_io import webhook_poster
from muse_discord_bridge.discord_io.access import AccessPolicy
from muse_discord_bridge.discord_io.bot import BridgeBot
from muse_discord_bridge.discord_io.models import ForumMessage
from muse_discord_bridge.discord_io.webhook_poster import (
    BOT_SAFE_METHODS,
    FALLBACK_NAME,
    MANAGE_WEBHOOKS_HINT,
    WEBHOOK_NAME,
    WebhookPermissionError,
    WebhookPort,
    WebhookSetupError,
    bot_username,
    webhook_username,
)
from muse_discord_bridge.logging_setup import JsonFormatter
from muse_discord_bridge.muse.client import MuseError
from tests.fakes.fake_discord import (
    BOT_USER_ID,
    FORUM_CHANNEL_ID,
    THREAD_ID,
    USER_ID,
    FakeMember,
    FakeMessage,
)
from tests.fakes.fake_port import FakeDiscordPort
from tests.fakes.fake_webhook import (
    OTHER_USER_ID,
    WEBHOOK_TOKEN,
    FakeForum,
    FakeHistoryThread,
    FakeWebhook,
    http_error,
)

BODY = "本文はログに出さない"


class Names:
    """The ``muse_name`` callable: scripted answers, counted calls."""

    def __init__(self, *answers: str | None | BaseException) -> None:
        self.answers = list(answers)
        self.calls = 0
        self.delay = 0.0

    async def __call__(self) -> str | None:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Recorder:
    def __init__(self) -> None:
        self.messages: list[ForumMessage] = []

    def __call__(self, msg: ForumMessage) -> bool:
        self.messages.append(msg)
        return True

    async def start(self) -> None:
        pass

    def thread_update(self, *args: Any) -> None:
        pass

    def thread_delete(self, *args: Any) -> None:
        pass


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
def forum() -> FakeForum:
    return FakeForum()


@pytest.fixture
async def bot(recorder, forum, monkeypatch) -> Any:
    client = BridgeBot(
        forum_channel_id=FORUM_CHANNEL_ID,
        policy=AccessPolicy(user_ids=frozenset({USER_ID})),
        on_forum_message=recorder,
        on_first_ready=recorder.start,
        on_thread_update=recorder.thread_update,
        on_thread_delete=recorder.thread_delete,
    )
    client._connection.user = FakeMember(id=BOT_USER_ID, bot=True)
    monkeypatch.setattr(
        client,
        "get_channel",
        lambda channel_id: (
            forum
            if channel_id == FORUM_CHANNEL_ID
            else forum.threads.setdefault(channel_id, FakeHistoryThread(id=channel_id))
        ),
    )
    yield client
    await client.close()


@pytest.fixture
def inner() -> FakeDiscordPort:
    return FakeDiscordPort()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def make_port(bot: Any, inner: FakeDiscordPort, names: Names, clock: Clock) -> WebhookPort:
    return WebhookPort(
        bot,
        inner,
        forum_channel_id=FORUM_CHANNEL_ID,
        muse_name=names,
        name_refresh_s=3600.0,
        name_timeout_s=0.05,
        clock=clock,
    )


# --- posting ------------------------------------------------------------------------------


async def test_the_first_post_creates_the_webhook_and_posts_under_the_muse_name(
    bot, forum, inner, clock
):
    port = make_port(bot, inner, Names("Mira"), clock)

    message_id = await port.post(THREAD_ID, BODY, nonce="n0")

    [hook] = forum.created
    assert hook.name == WEBHOOK_NAME
    [(content, kwargs)] = hook.sent
    assert content == BODY
    assert kwargs["thread"].id == THREAD_ID
    assert kwargs["username"] == "Mira"
    assert kwargs["wait"] is True
    mentions = kwargs["allowed_mentions"]
    assert (mentions.everyone, mentions.users, mentions.roles, mentions.replied_user) == (
        False,
        False,
        False,
        False,
    )
    assert message_id == hook.messages[0].id
    assert inner.posts == []  # the bot itself posts nothing


async def test_the_bots_own_webhook_is_reused(bot, inner, clock, monkeypatch):
    someone_elses = FakeWebhook(owner_id=OTHER_USER_ID)
    other_name = FakeWebhook(name="something-else")
    ours = FakeWebhook()
    forum = FakeForum([someone_elses, other_name, ours])
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: forum)
    port = make_port(bot, inner, Names("Mira"), clock)

    await port.post(THREAD_ID, "a", nonce="n0")
    await port.post(THREAD_ID, "b", nonce="n1")

    assert forum.created == []
    assert forum.listed == 1  # looked up once, then cached
    assert [content for content, _ in ours.sent] == ["a", "b"]
    assert someone_elses.sent == other_name.sent == []


async def test_an_uncached_forum_is_fetched(bot, forum, inner, clock, monkeypatch):
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: None)

    async def fetch_channel(channel_id: int) -> FakeForum:
        assert channel_id == FORUM_CHANNEL_ID
        return forum

    monkeypatch.setattr(bot, "fetch_channel", fetch_channel)
    port = make_port(bot, inner, Names("Mira"), clock)

    await port.post(THREAD_ID, "a", nonce="n0")

    assert len(forum.created[0].sent) == 1


async def test_concurrent_first_posts_make_one_webhook(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)

    await asyncio.gather(
        port.post(THREAD_ID, "a", nonce="n0"), port.post(THREAD_ID + 1, "b", nonce="n1")
    )

    assert len(forum.created) == 1
    assert len(forum.created[0].sent) == 2


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (http_error(discord.Forbidden, 403, 50013), True),
        (http_error(discord.NotFound, 404, 10003), True),  # the thread is gone
        (http_error(discord.HTTPException, 400, 50035), True),
        (http_error(discord.DiscordServerError, 503), False),
        (aiohttp.ClientConnectionError("reset"), False),
        (TimeoutError(), False),
    ],
)
async def test_send_failures_are_classified(bot, forum, inner, clock, error, permanent):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    forum.created[0].errors.append(error)

    with pytest.raises(DiscordError) as info:
        await port.post(THREAD_ID, "a", nonce="n0")

    assert info.value.permanent is permanent


async def test_a_deleted_webhook_is_made_again_on_the_next_try(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    first = forum.created[0]
    forum.hooks.remove(first)  # someone deleted it in the server settings
    first.errors.append(http_error(discord.NotFound, 404, 10015))  # Unknown Webhook

    with pytest.raises(DiscordError) as info:
        await port.post(THREAD_ID, "a", nonce="n0")
    assert info.value.permanent is False  # the bridge tries again

    await port.post(THREAD_ID, "a", nonce="n0")

    assert len(forum.created) == 2
    assert [content for content, _ in forum.created[1].sent] == ["a"]


# --- the Manage Webhooks permission ------------------------------------------------------


async def test_without_manage_webhooks_prepare_fails_clearly(bot, forum, inner, clock):
    forum.list_errors.append(http_error(discord.Forbidden, 403, 50013))
    port = make_port(bot, inner, Names("Mira"), clock)

    with pytest.raises(WebhookPermissionError) as info:
        await port.prepare()

    assert "Manage Webhooks" in str(info.value)
    assert info.value.permanent is True


async def test_without_permission_to_create_one_prepare_fails_clearly(bot, forum, inner, clock):
    forum.create_errors.append(http_error(discord.Forbidden, 403, 50013))
    port = make_port(bot, inner, Names("Mira"), clock)

    with pytest.raises(WebhookPermissionError):
        await port.prepare()


async def test_without_manage_webhooks_a_post_fails_for_good(bot, forum, inner, clock):
    forum.list_errors.append(http_error(discord.Forbidden, 403, 50013))
    port = make_port(bot, inner, Names("Mira"), clock)

    with pytest.raises(WebhookPermissionError) as info:
        await port.post(THREAD_ID, "a", nonce="n0")

    assert info.value.permanent is True


@pytest.mark.parametrize(
    "error",
    [http_error(discord.Forbidden, 403, 50001), http_error(discord.NotFound, 404, 10003)],
    ids=["not visible", "no such channel"],
)
async def test_a_forum_the_bot_cannot_see_fails_with_its_own_hint(
    bot, inner, clock, monkeypatch, error
):
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: None)

    async def fetch_channel(channel_id: int) -> FakeForum:
        raise error

    monkeypatch.setattr(bot, "fetch_channel", fetch_channel)
    port = make_port(bot, inner, Names("Mira"), clock)

    with pytest.raises(WebhookSetupError) as info:
        await port.prepare()

    assert not isinstance(info.value, WebhookPermissionError)
    assert "DISCORD_FORUM_CHANNEL_ID" in info.value.hint
    assert info.value.hint != MANAGE_WEBHOOKS_HINT
    assert info.value.permanent is True


async def test_a_slow_name_lookup_does_not_hold_up_finding_the_webhook(bot, forum, inner):
    names = Names("Mira")
    names.delay = 0.2
    port = WebhookPort(
        bot, inner, forum_channel_id=FORUM_CHANNEL_ID, muse_name=names, name_timeout_s=5.0
    )
    preparing = asyncio.create_task(port.prepare())

    async with asyncio.timeout(0.1):  # well before the name comes
        while not forum.created:  # noqa: ASYNC110 - polls the fake
            await asyncio.sleep(0.005)

    await preparing


async def test_prepare_leaves_a_passing_failure_to_the_first_post(bot, forum, inner, clock):
    forum.list_errors.append(http_error(discord.DiscordServerError, 503))
    port = make_port(bot, inner, Names("Mira"), clock)

    await port.prepare()  # logs, does not raise
    await port.post(THREAD_ID, "a", nonce="n0")

    assert len(forum.created[0].sent) == 1


# --- the Muse's name ---------------------------------------------------------------------


async def test_prepare_asks_for_the_name_and_posts_reuse_it_within_the_hour(
    bot, forum, inner, clock
):
    names = Names("Mira")
    port = make_port(bot, inner, names, clock)

    await port.prepare()
    clock.now += 3599
    await port.post(THREAD_ID, "a", nonce="n0")

    assert names.calls == 1


async def test_the_name_is_asked_again_after_an_hour(bot, forum, inner, clock):
    names = Names("Mira", "Nova")
    port = make_port(bot, inner, names, clock)
    await port.post(THREAD_ID, "a", nonce="n0")

    clock.now += 3600
    await port.post(THREAD_ID, "b", nonce="n1")

    assert [kwargs["username"] for _, kwargs in forum.created[0].sent] == ["Mira", "Nova"]


async def test_an_unknown_name_falls_back_to_muse(bot, forum, inner, clock):
    port = make_port(bot, inner, Names(None), clock)

    await port.post(THREAD_ID, "a", nonce="n0")

    assert forum.created[0].sent[0][1]["username"] == FALLBACK_NAME == "Muse"


async def test_a_failed_lookup_falls_back_to_muse(bot, forum, inner, clock):
    port = make_port(bot, inner, Names(MuseError("socket gone")), clock)

    await port.post(THREAD_ID, "a", nonce="n0")

    assert forum.created[0].sent[0][1]["username"] == "Muse"


async def test_a_failed_refresh_keeps_the_last_name(bot, forum, inner, clock):
    names = Names("Mira", MuseError("socket gone"))
    port = make_port(bot, inner, names, clock)
    await port.post(THREAD_ID, "a", nonce="n0")

    clock.now += 3600
    await port.post(THREAD_ID, "b", nonce="n1")
    await port.post(THREAD_ID, "c", nonce="n2")

    assert [kwargs["username"] for _, kwargs in forum.created[0].sent] == ["Mira"] * 3
    assert names.calls == 2  # a failed refresh waits for the next hour too


async def test_a_slow_lookup_does_not_hold_up_the_post(bot, forum, inner, clock):
    names = Names("Mira")
    names.delay = 5.0
    port = make_port(bot, inner, names, clock)

    async with asyncio.timeout(1):
        await port.post(THREAD_ID, "a", nonce="n0")

    assert forum.created[0].sent[0][1]["username"] == "Muse"


@pytest.mark.parametrize(
    ("name", "username"),
    [
        ("Mira", "Mira"),
        ("  Mira  ", "Mira"),
        (None, "Muse"),
        ("   ", "Muse"),
        ("x" * 100, "x" * 80),  # Discord takes 80 characters at most
        ("My Discord Muse", "Muse"),  # Discord refuses names containing "discord"
        ("clyde", "Muse"),
        ("everyone", "Muse"),
        ("Here", "Muse"),
    ],
)
def test_webhook_username(name, username):
    assert webhook_username(name) == username


@pytest.mark.parametrize(
    ("name", "username"),
    [
        ("Mira", "Mira"),
        ("  Mira  ", "Mira"),
        (None, "Muse"),
        ("x" * 40, "x" * 32),  # a bot's username is 2 to 32 characters
        ("M", "Muse"),
        ("M@i#r:a", "Mira"),  # characters Discord refuses in usernames are dropped
        ("Mi```ra", "Mira"),
        ("@#:", "Muse"),
        ("My Discord Muse", "Muse"),  # the webhook's refusals hold too
        ("everyone", "Muse"),
    ],
)
def test_bot_username(name, username):
    assert bot_username(name) == username


# --- the webhook's avatar (#65) ------------------------------------------------------------

AVATAR = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


async def test_set_avatar_finds_the_webhook_and_sets_its_avatar(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)

    await port.set_avatar(AVATAR)

    [hook] = forum.created
    assert await port.webhook_id() == hook.id
    [edit] = hook.profile_edits
    assert edit["avatar"] == AVATAR
    assert set(edit) <= {"avatar", "reason"}  # the name stays WEBHOOK_NAME


async def test_a_webhook_made_after_use_avatar_is_made_with_it(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    port.use_avatar(AVATAR)

    await port.post(THREAD_ID, "a", nonce="n0")

    [hook] = forum.created
    assert hook.avatar == AVATAR
    assert hook.profile_edits == []


async def test_set_avatar_on_a_deleted_webhook_forgets_it(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    first_id = await port.webhook_id()
    forum.hooks.clear()  # someone deleted it
    forum.created[0].profile_errors.append(http_error(discord.NotFound, 404, 10015))

    with pytest.raises(DiscordError):
        await port.set_avatar(AVATAR)

    assert await port.webhook_id() != first_id  # a new webhook is made


async def test_set_avatar_lets_other_discord_errors_through(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.webhook_id()
    forum.created[0].profile_errors.append(http_error(discord.HTTPException, 429))

    with pytest.raises(discord.HTTPException):
        await port.set_avatar(AVATAR)


# --- the rest of the port ----------------------------------------------------------------


async def test_reading_and_reacting_go_through_the_bot(bot, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)

    assert await port.fetch_message(THREAD_ID, 1) is None  # FakeDiscordPort has none
    await port.add_reaction(THREAD_ID, 1, "x")

    assert inner.fetches == [1]
    assert inner.reactions == [(THREAD_ID, 1, "x")]


def test_every_part_of_the_port_is_decided_for_webhooks():
    # A method added to DiscordPort later must be implemented for webhooks or declared safe
    # to leave to the bot; it is never handed to the bot silently (the bot cannot edit or
    # delete a webhook's messages).
    for name in typing.get_protocol_members(DiscordPort):
        assert name in vars(WebhookPort), f"WebhookPort does not decide {name!r}"
    assert "__getattr__" not in vars(WebhookPort)
    assert set(BOT_SAFE_METHODS) <= set(vars(WebhookPort))
    assert "post" not in BOT_SAFE_METHODS


async def test_renaming_a_thread_goes_through_the_bot(bot, inner, clock):
    # A webhook cannot rename a thread; the bot can (#76).
    port = make_port(bot, inner, Names("Mira"), clock)

    await port.rename_thread(THREAD_ID, "旅行の計画")

    assert inner.renames == [(THREAD_ID, "旅行の計画")]
    assert "rename_thread" in BOT_SAFE_METHODS


async def test_making_a_thread_goes_through_the_bot(bot, inner, clock):
    # #78: the bot makes the thread, so its first post is the bot's and is never relayed.
    port = make_port(bot, inner, Names("Mira"), clock)

    created = await port.create_thread("旅行の計画", "同期しました")

    assert inner.created_threads == [("旅行の計画", "同期しました")]
    assert created.thread_id == inner.created_thread_ids[0]
    assert "create_thread" in BOT_SAFE_METHODS


async def test_typing_and_reading_attachments_go_through_the_bot(bot, inner, clock):
    calls: list[tuple[str, object]] = []

    async def typing_(thread_id: int) -> None:
        calls.append(("typing", thread_id))

    async def read_attachment(url: str) -> bytes:
        calls.append(("read", url))
        return b"data"

    inner.typing = typing_
    inner.read_attachment = read_attachment
    port = make_port(bot, inner, Names("Mira"), clock)

    await port.typing(THREAD_ID)
    assert await port.read_attachment("https://cdn.example.com/a.png") == b"data"

    assert calls == [("typing", THREAD_ID), ("read", "https://cdn.example.com/a.png")]
    with pytest.raises(AttributeError):
        port.edit_anything  # noqa: B018


# --- editing and deleting replies (#16) --------------------------------------------------

BOT_REPLY_ID = 42  # posted by the bot before replies went through the webhook


def no_mentions(kwargs: dict[str, Any]) -> bool:
    m = kwargs["allowed_mentions"]
    return not (m.everyone or m.users or m.roles or m.replied_user)


async def test_a_reply_the_webhook_posted_is_edited_through_the_webhook(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    message_id = await port.post(THREAD_ID, "古い返答", nonce="n0")

    assert await port.edit_message(THREAD_ID, message_id, "直した返答") is True

    [(edited_id, content, kwargs)] = forum.created[0].edits
    assert (edited_id, content, kwargs["thread"].id) == (message_id, "直した返答", THREAD_ID)
    assert no_mentions(kwargs)
    assert inner.edits == []


async def test_a_reply_the_bot_posted_is_edited_through_the_bot(bot, forum, inner, clock):
    # Replies from before BRIDGE_POST_VIA_WEBHOOK was turned on: the webhook answers 10008.
    inner.shown[BOT_REPLY_ID] = "古い返答"
    port = make_port(bot, inner, Names("Mira"), clock)

    assert await port.edit_message(THREAD_ID, BOT_REPLY_ID, "直した返答") is True

    assert inner.edits == [(THREAD_ID, BOT_REPLY_ID, "直した返答")]
    assert forum.created[0].edits == []


async def test_editing_a_message_gone_from_both_is_false(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)

    assert await port.edit_message(THREAD_ID, 43, "直した返答") is False


@pytest.mark.parametrize("operation", ["edit", "delete"])
async def test_a_deleted_webhook_makes_edits_and_deletes_try_again(
    bot, forum, inner, clock, operation
):
    port = make_port(bot, inner, Names("Mira"), clock)
    message_id = await port.post(THREAD_ID, "返答", nonce="n0")
    hook = forum.created[0]
    errors = hook.edit_errors if operation == "edit" else hook.delete_errors
    errors.append(http_error(discord.NotFound, 404, 10015))

    with pytest.raises(DiscordError) as info:
        if operation == "edit":
            await port.edit_message(THREAD_ID, message_id, "直した返答")
        else:
            await port.delete_message(THREAD_ID, message_id)

    assert info.value.permanent is False
    forum.hooks.remove(hook)
    await port.post(THREAD_ID, "次の返答", nonce="n1")
    assert len(forum.created) == 2  # the cache was dropped
    assert inner.edits == [] and inner.deletes == []  # not handed to the bot


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (http_error(discord.Forbidden, 403, 50013), True),
        (http_error(discord.DiscordServerError, 503), False),
        (aiohttp.ClientConnectionError("reset"), False),
    ],
)
@pytest.mark.parametrize("operation", ["edit", "delete"])
async def test_edit_and_delete_failures_are_classified(
    bot, forum, inner, clock, operation, error, permanent
):
    port = make_port(bot, inner, Names("Mira"), clock)
    message_id = await port.post(THREAD_ID, "返答", nonce="n0")
    hook = forum.created[0]
    (hook.edit_errors if operation == "edit" else hook.delete_errors).append(error)

    with pytest.raises(DiscordError) as info:
        if operation == "edit":
            await port.edit_message(THREAD_ID, message_id, "直した返答")
        else:
            await port.delete_message(THREAD_ID, message_id)

    assert info.value.permanent is permanent


async def test_a_reply_the_webhook_posted_is_deleted_through_the_webhook(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    message_id = await port.post(THREAD_ID, "返答", nonce="n0")

    await port.delete_message(THREAD_ID, message_id)

    [(deleted_id, kwargs)] = forum.created[0].deletes
    assert (deleted_id, kwargs["thread"].id) == (message_id, THREAD_ID)
    assert inner.deletes == []


async def test_a_reply_the_bot_posted_is_deleted_through_the_bot(bot, forum, inner, clock):
    inner.shown[BOT_REPLY_ID] = "古い返答"
    port = make_port(bot, inner, Names("Mira"), clock)

    await port.delete_message(THREAD_ID, BOT_REPLY_ID)

    assert inner.deletes == [BOT_REPLY_ID]
    assert forum.created[0].deletes == []


# --- retries after a lost answer ---------------------------------------------------------


async def test_a_retry_after_a_lost_answer_returns_the_post_that_went_through(
    bot, forum, inner, clock
):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    hook.lost_answers = 1

    with pytest.raises(DiscordError) as info:
        await port.post(THREAD_ID, BODY, nonce="n0")
    assert info.value.permanent is False
    message_id = await port.post(THREAD_ID, BODY, nonce="n0")

    assert len(hook.sent) == 1  # not posted twice
    assert message_id == forum.threads[THREAD_ID].posted[0].id


async def test_a_retry_after_a_failure_posts_again(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    hook.errors.append(http_error(discord.DiscordServerError, 503))

    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n0")
    message_id = await port.post(THREAD_ID, BODY, nonce="n0")

    assert len(hook.sent) == 1
    assert message_id == hook.messages[0].id


async def test_only_the_same_text_from_our_webhook_counts_as_posted(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    other = FakeWebhook(name="someone-else", threads=forum.threads)
    await other.send(BODY, username="x", thread=discord.Object(id=THREAD_ID))
    await hook.send("別の返答", username="Mira", thread=discord.Object(id=THREAD_ID))
    hook.errors.append(http_error(discord.DiscordServerError, 503))

    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n0")
    await port.post(THREAD_ID, BODY, nonce="n0")

    assert [content for content, _ in hook.sent] == ["別の返答", BODY]


async def test_the_history_is_read_only_on_a_retry(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)

    await port.post(THREAD_ID, BODY, nonce="n0")
    await port.post(THREAD_ID, BODY, nonce="n1")

    assert forum.threads[THREAD_ID].history_calls == []
    assert len(forum.created[0].sent) == 2


async def test_a_retry_looks_only_at_messages_since_the_first_try(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    thread = forum.threads.setdefault(THREAD_ID, FakeHistoryThread(id=THREAD_ID))
    a_minute_ago = discord.utils.utcnow() - timedelta(minutes=1)
    older_reply = FakeMessage(
        channel=thread,
        content=BODY,
        webhook_id=hook.id,
        id=discord.utils.time_snowflake(a_minute_ago),
    )
    thread.posted.append(older_reply)
    tried_at = discord.utils.utcnow()
    hook.errors.append(http_error(discord.DiscordServerError, 503))

    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n0")
    await port.post(THREAD_ID, BODY, nonce="n0")

    [(limit, after)] = forum.threads[THREAD_ID].history_calls
    assert 10 <= limit <= 20
    assert discord.utils.snowflake_time(after) <= tried_at  # a little before, for clock skew
    assert discord.utils.snowflake_time(after) > a_minute_ago
    assert len(hook.sent) == 1  # the older reply with the same text is not taken for this one


async def test_a_failed_history_read_posts_anyway(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    hook.lost_answers = 1
    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n0")
    forum.threads[THREAD_ID].history_errors.append(http_error(discord.Forbidden, 403, 50013))

    await port.post(THREAD_ID, BODY, nonce="n0")  # a duplicate rather than a lost reply

    assert len(hook.sent) == 2


async def test_the_webhook_token_and_the_body_are_never_logged(bot, forum, inner, clock, caplog):
    caplog.set_level(logging.DEBUG)
    caplog.handler.setFormatter(JsonFormatter())
    forum.list_errors.append(http_error(discord.DiscordServerError, 503))
    port = make_port(bot, inner, Names(MuseError("socket gone")), clock)

    await port.prepare()
    await port.post(THREAD_ID, BODY, nonce="n0")

    assert caplog.records  # it did log
    assert WEBHOOK_TOKEN not in caplog.text
    assert BODY not in caplog.text


# --- loop prevention (design 10) ---------------------------------------------------------


async def test_a_reply_posted_through_the_webhook_does_not_come_back(
    bot, forum, inner, clock, recorder, caplog
):
    caplog.set_level(logging.DEBUG)
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.post(THREAD_ID, "Muse の返答", nonce="n0")
    [posted] = forum.created[0].messages
    assert not posted.author.bot  # caught as a webhook post, not as a bot's

    await bot.on_message(posted)

    assert recorder.messages == []
    skipped = [r for r in caplog.records if getattr(r, "message_id", None) == posted.id]
    assert [r.reason for r in skipped] == ["webhook"]


async def test_a_post_with_a_username_is_not_posted_as_the_muse(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()

    await port.post(THREAD_ID, BODY, nonce="n0", username="Muse アプリ")
    await port.post(THREAD_ID, BODY, nonce="n1")

    assert [kw["username"] for _, kw in forum.created[0].sent] == ["Muse アプリ", "Mira"]


async def test_a_retry_does_not_mistake_a_reply_for_a_person_message_with_the_same_text(
    bot, forum, inner, clock
):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    hook.lost_answers = 1
    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n0")  # the Muse's reply, its answer lost
    hook.lost_answers = 0

    await port.post(THREAD_ID, BODY, nonce="n0", username="Muse アプリ")

    assert [kw["username"] for _, kw in hook.sent] == ["Mira", "Muse アプリ"]


# --- #55: duplicate lookup and the bounded setup ------------------------------------------


async def test_a_retry_does_not_mistake_an_earlier_identical_reply_for_the_lost_one(
    bot, forum, inner, clock
):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    first = await port.post(THREAD_ID, BODY, nonce="n0")
    hook.errors.append(http_error(discord.DiscordServerError, 503))
    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n1")  # the same text again; nothing posted

    second = await port.post(THREAD_ID, BODY, nonce="n1")

    assert len(hook.sent) == 2  # the second reply was posted, not dropped
    assert second != first


async def test_a_lost_answer_is_still_found_when_an_identical_reply_came_before(
    bot, forum, inner, clock
):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    first = await port.post(THREAD_ID, BODY, nonce="n0")
    hook.lost_answers = 1
    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n1")  # went through, answer lost

    second = await port.post(THREAD_ID, BODY, nonce="n1")

    assert len(hook.sent) == 2  # not posted a third time
    assert second == hook.messages[1].id != first


async def test_a_name_change_between_the_tries_does_not_break_the_match(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira", "Nova"), clock)
    await port.prepare()
    hook = forum.created[0]
    hook.lost_answers = 1
    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n0")
    clock.now += 3601  # the name is asked again and has changed

    await port.post(THREAD_ID, BODY, nonce="n0")

    assert len(hook.sent) == 1


async def test_a_user_message_username_is_compared_on_a_retry(bot, forum, inner, clock):
    port = make_port(bot, inner, Names("Mira"), clock)
    await port.prepare()
    hook = forum.created[0]
    hook.lost_answers = 1
    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n0", username="Muse アプリ")

    await port.post(THREAD_ID, BODY, nonce="n0", username="Muse アプリ")
    assert len(hook.sent) == 1  # found by text and name

    hook.errors.append(http_error(discord.DiscordServerError, 503))
    with pytest.raises(DiscordError):
        await port.post(THREAD_ID, BODY, nonce="n1", username="別の名前")
    await port.post(THREAD_ID, BODY, nonce="n1", username="別の名前")
    assert len(hook.sent) == 2  # same text under another name is not the same post


async def test_a_hanging_webhook_lookup_does_not_hold_up_prepare(
    bot, forum, inner, clock, monkeypatch, caplog
):
    monkeypatch.setattr(webhook_poster, "WEBHOOK_TIMEOUT_S", 0.05)

    async def hang() -> list:
        await asyncio.sleep(10)
        return []

    monkeypatch.setattr(forum, "webhooks", hang)
    port = make_port(bot, inner, Names("Mira"), clock)

    async with asyncio.timeout(2):
        await port.prepare()  # logs, does not raise

    assert any("could not set up" in r.getMessage() for r in caplog.records)
