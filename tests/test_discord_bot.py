"""The discord.py side: BridgeBot.on_message and the DiscordPort over a real discord.Client."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from muse_discord_bridge.bridge import DiscordError, NewThread, Refused
from muse_discord_bridge.discord_io.access import AccessPolicy
from muse_discord_bridge.discord_io.bot import BridgeBot, DiscordClientPort
from muse_discord_bridge.discord_io.models import ForumMessage
from tests.fakes.fake_discord import (
    BOT_USER_ID,
    FORUM_CHANNEL_ID,
    GUILD_ID,
    ROLE_ID,
    THREAD_ID,
    USER_ID,
    FakeForumChannel,
    FakeMember,
    FakeMessage,
    FakeRole,
    FakeThread,
)

SECRET_BODY = "本文は出さない"


class Recorder:
    def __init__(self) -> None:
        self.messages: list[ForumMessage] = []
        self.thread_events: list[tuple[str, int, bool | None]] = []
        self.started = 0

    def __call__(self, msg: ForumMessage) -> bool:
        self.messages.append(msg)
        return True

    def thread_update(self, thread_id: int, *, closed: bool, locked: bool) -> None:
        self.locked = locked
        self.thread_events.append(("update", thread_id, closed))

    def thread_delete(self, thread_id: int) -> None:
        self.thread_events.append(("delete", thread_id, None))

    async def start(self) -> None:
        self.started += 1


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
async def bot(recorder) -> Any:
    client = BridgeBot(
        forum_channel_id=FORUM_CHANNEL_ID,
        policy=AccessPolicy(user_ids=frozenset({USER_ID})),
        on_forum_message=recorder,
        on_first_ready=recorder.start,
        on_thread_update=recorder.thread_update,
        on_thread_delete=recorder.thread_delete,
    )
    client._connection.user = FakeMember(id=BOT_USER_ID, bot=True)
    yield client
    await client.close()


def http_error(cls: type[discord.HTTPException], status: int) -> discord.HTTPException:
    return cls(SimpleNamespace(status=status, reason="reason"), "error")


def test_the_bot_asks_for_the_intents_it_needs_and_disables_mentions(bot):
    assert bot.intents.guilds and bot.intents.guild_messages and bot.intents.message_content
    assert not bot.intents.members and not bot.intents.presences
    mentions = bot.allowed_mentions
    assert (mentions.everyone, mentions.users, mentions.roles, mentions.replied_user) == (
        False,
        False,
        False,
        False,
    )


async def test_a_users_post_in_the_forum_is_handed_to_the_bridge(bot, recorder):
    message = FakeMessage(channel=FakeThread(), content=SECRET_BODY)

    await bot.on_message(message)

    assert [m.message_id for m in recorder.messages] == [message.id]
    assert recorder.messages[0].thread_id == THREAD_ID
    assert recorder.messages[0].content == SECRET_BODY


@pytest.mark.parametrize(
    "author",
    [FakeMember(id=BOT_USER_ID, bot=True), FakeMember(id=777, bot=True)],
    ids=["own", "other-bot"],
)
async def test_bot_posts_are_never_relayed(bot, recorder, author):
    await bot.on_message(FakeMessage(channel=FakeThread(), author=author))

    assert recorder.messages == []


async def test_a_reply_the_bridge_posted_does_not_come_back(bot, recorder, monkeypatch):
    # End to end on the Discord side: post through the port, feed the result to on_message.
    thread = FakeThread()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)
    port = DiscordClientPort(bot)

    await port.post(THREAD_ID, "@everyone Muse の返答", nonce="n-1")

    content, kwargs = thread.sent[0]
    assert content == "@everyone Muse の返答"
    assert kwargs["nonce"] == "n-1"
    mentions = kwargs["allowed_mentions"]
    assert (mentions.everyone, mentions.users, mentions.roles) == (False, False, False)
    posted = FakeMessage(
        channel=thread, author=FakeMember(id=BOT_USER_ID, bot=True), content=content
    )
    await bot.on_message(posted)
    assert recorder.messages == []


async def test_an_author_not_on_the_allowlist_is_logged_without_the_body(bot, recorder, caplog):
    caplog.set_level(logging.DEBUG)
    message = FakeMessage(channel=FakeThread(), author=FakeMember(id=501), content=SECRET_BODY)

    await bot.on_message(message)

    assert recorder.messages == []
    denied = [r for r in caplog.records if getattr(r, "reason", None) == "author_not_allowed"]
    assert len(denied) == 1
    assert denied[0].levelno == logging.INFO
    assert denied[0].author_id == 501
    assert SECRET_BODY not in caplog.text


async def test_skipped_messages_are_logged_at_debug_without_the_body(bot, recorder, caplog):
    caplog.set_level(logging.DEBUG)

    await bot.on_message(FakeMessage(channel=FakeThread(parent_id=999), content=SECRET_BODY))

    assert recorder.messages == []
    skipped = [r for r in caplog.records if getattr(r, "reason", None) == "other_channel"]
    assert [r.levelno for r in skipped] == [logging.DEBUG]
    assert SECRET_BODY not in caplog.text


async def test_a_starter_post_of_an_uncached_thread_is_resolved_and_relayed(
    bot, recorder, monkeypatch
):
    thread = FakeThread()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: None)

    async def fetch_channel(channel_id: int) -> FakeThread:
        assert channel_id == THREAD_ID
        return thread

    monkeypatch.setattr(bot, "fetch_channel", fetch_channel)
    partial = discord.PartialMessageable(state=bot._connection, id=THREAD_ID, guild_id=GUILD_ID)
    message = FakeMessage(channel=partial, id=THREAD_ID)

    await bot.on_message(message)

    assert [m.message_id for m in recorder.messages] == [THREAD_ID]
    assert recorder.messages[0].is_starter is True


async def test_startup_work_runs_on_the_first_ready_only(bot, recorder):
    await bot.on_ready()
    await bot.on_ready()  # a reconnect

    assert recorder.started == 1


# --- the port -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (http_error(discord.Forbidden, 403), True),
        (http_error(discord.NotFound, 404), True),
        (http_error(discord.HTTPException, 400), True),
        (http_error(discord.DiscordServerError, 503), False),
        (OSError("connection reset"), False),
        (TimeoutError(), False),
    ],
)
async def test_post_failures_are_classified(bot, monkeypatch, error, permanent):
    thread = FakeThread()

    async def send(*args: Any, **kwargs: Any) -> None:
        raise error

    thread.send = send
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    with pytest.raises(DiscordError) as caught:
        await DiscordClientPort(bot).post(THREAD_ID, "x", nonce="n")
    assert caught.value.permanent is permanent


async def test_posting_to_a_thread_that_is_gone_fails_for_good(bot, monkeypatch):
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: None)

    async def fetch_channel(channel_id: int) -> None:
        raise http_error(discord.NotFound, 404)

    monkeypatch.setattr(bot, "fetch_channel", fetch_channel)

    with pytest.raises(DiscordError) as caught:
        await DiscordClientPort(bot).post(THREAD_ID, "x", nonce="n")
    assert caught.value.permanent is True


def thread_with_post(author: FakeMember, *members: FakeMember) -> tuple[FakeThread, FakeMessage]:
    """A thread holding one post by ``author`` as REST gives it back: a plain User, no roles."""
    thread = FakeThread()
    thread.guild.members.update({m.id: m for m in members})
    original = FakeMessage(channel=thread, author=author, content="もう一度")
    thread.messages[original.id] = original
    return thread, original


async def test_fetch_message_reads_a_post_again(bot, monkeypatch):
    thread, original = thread_with_post(FakeMember(id=USER_ID), FakeMember(id=USER_ID, roles=[]))
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    msg = await DiscordClientPort(bot).fetch_message(THREAD_ID, original.id)

    assert isinstance(msg, ForumMessage)
    assert (msg.message_id, msg.content) == (original.id, "もう一度")


async def test_a_post_read_again_is_allowed_by_the_authors_roles(recorder, monkeypatch):
    bot = BridgeBot(
        forum_channel_id=FORUM_CHANNEL_ID,
        policy=AccessPolicy(role_ids=frozenset({ROLE_ID})),
        on_forum_message=recorder,
        on_first_ready=recorder.start,
        on_thread_update=recorder.thread_update,
        on_thread_delete=recorder.thread_delete,
    )
    bot._connection.user = FakeMember(id=BOT_USER_ID, bot=True)
    # REST returns the author without roles; the member is looked up to see them.
    thread, original = thread_with_post(
        FakeMember(id=USER_ID), FakeMember(id=USER_ID, roles=[FakeRole(ROLE_ID)])
    )
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)
    try:
        msg = await DiscordClientPort(bot).fetch_message(THREAD_ID, original.id)
    finally:
        await bot.close()

    assert isinstance(msg, ForumMessage)
    assert thread.guild.fetched == [USER_ID]


async def test_a_post_read_again_by_an_author_not_allowed_is_refused(bot, monkeypatch):
    thread, original = thread_with_post(FakeMember(id=501), FakeMember(id=501, roles=[]))
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    msg = await DiscordClientPort(bot).fetch_message(THREAD_ID, original.id)

    assert msg == Refused(reason="author_not_allowed", author_id=501)


@pytest.fixture
async def role_bot(recorder) -> Any:
    """A bot that lets members of ROLE_ID through: roles need the member looked up."""
    client = BridgeBot(
        forum_channel_id=FORUM_CHANNEL_ID,
        policy=AccessPolicy(user_ids=frozenset({USER_ID}), role_ids=frozenset({ROLE_ID})),
        on_forum_message=recorder,
        on_first_ready=recorder.start,
        on_thread_update=recorder.thread_update,
        on_thread_delete=recorder.thread_delete,
    )
    client._connection.user = FakeMember(id=BOT_USER_ID, bot=True)
    yield client
    await client.close()


async def test_a_post_read_again_by_an_author_who_left_is_refused(role_bot, monkeypatch):
    thread, original = thread_with_post(FakeMember(id=501))  # no longer a member
    monkeypatch.setattr(role_bot, "get_channel", lambda channel_id: thread)

    msg = await DiscordClientPort(role_bot).fetch_message(THREAD_ID, original.id)

    assert msg == Refused(reason="author_left", author_id=501)


async def test_an_author_allowed_by_user_id_is_not_looked_up(role_bot, monkeypatch):
    # Roles cannot change the answer, so no request is spent on the member.
    thread, original = thread_with_post(FakeMember(id=USER_ID))
    monkeypatch.setattr(role_bot, "get_channel", lambda channel_id: thread)

    msg = await DiscordClientPort(role_bot).fetch_message(THREAD_ID, original.id)

    assert isinstance(msg, ForumMessage)
    assert thread.guild.fetched == []


async def test_with_everyone_allowed_no_author_is_looked_up(recorder, monkeypatch):
    client = BridgeBot(
        forum_channel_id=FORUM_CHANNEL_ID,
        policy=AccessPolicy(allow_everyone=True),
        on_forum_message=recorder,
        on_first_ready=recorder.start,
        on_thread_update=recorder.thread_update,
        on_thread_delete=recorder.thread_delete,
    )
    client._connection.user = FakeMember(id=BOT_USER_ID, bot=True)
    thread, original = thread_with_post(FakeMember(id=501))
    try:
        assert await client.refusal(original) is None
    finally:
        await client.close()
    assert thread.guild.fetched == []


async def test_without_allowed_roles_an_unlisted_author_is_refused_without_a_lookup(
    bot, monkeypatch
):
    thread, original = thread_with_post(FakeMember(id=501), FakeMember(id=501, roles=[]))

    assert await bot.refusal(original) == "author_not_allowed"
    assert thread.guild.fetched == []


async def test_looked_up_members_can_be_kept_for_the_next_post(role_bot):
    thread, first = thread_with_post(
        FakeMember(id=501), FakeMember(id=501, roles=[FakeRole(ROLE_ID)])
    )
    second = FakeMessage(channel=thread, author=FakeMember(id=501))
    gone = FakeMessage(channel=thread, author=FakeMember(id=502))
    members: dict[int, Any] = {}

    assert [await role_bot.refusal(m, members=members) for m in (first, second, gone, gone)] == [
        None,
        None,
        "author_left",
        "author_left",
    ]
    assert thread.guild.fetched == [501, 502]


async def test_a_bot_post_read_again_is_refused(bot, monkeypatch):
    thread, original = thread_with_post(FakeMember(id=777, bot=True))
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    msg = await DiscordClientPort(bot).fetch_message(THREAD_ID, original.id)

    assert msg == Refused(reason="bot_author", author_id=777)


async def test_fetch_message_of_a_deleted_post_is_none(bot, monkeypatch):
    thread = FakeThread()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    assert await DiscordClientPort(bot).fetch_message(THREAD_ID, 4242) is None


async def test_add_reaction_reacts_to_the_message(bot, monkeypatch):
    thread = FakeThread()
    original = FakeMessage(channel=thread)
    thread.messages[original.id] = original
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    await DiscordClientPort(bot).add_reaction(THREAD_ID, original.id, "⚠️")

    assert original.reactions == ["⚠️"]


async def test_read_attachment_downloads_from_discords_cdn(bot, monkeypatch):
    asked: list[str] = []

    async def get_from_cdn(url: str) -> bytes:
        asked.append(url)
        return b"\x89PNG\r\n\x1a\n"

    # What discord.Attachment.read() does: the client's HTTP session fetches the URL.
    monkeypatch.setattr(bot.http, "get_from_cdn", get_from_cdn)

    data = await DiscordClientPort(bot).read_attachment("https://cdn.example.com/a.png")

    assert data == b"\x89PNG\r\n\x1a\n"
    assert asked == ["https://cdn.example.com/a.png"]


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (http_error(discord.Forbidden, 403), True),
        (http_error(discord.NotFound, 404), True),
        (http_error(discord.DiscordServerError, 503), False),
        (OSError("connection reset"), False),
    ],
)
async def test_read_attachment_failures_are_classified(bot, monkeypatch, error, permanent):
    async def get_from_cdn(url: str) -> bytes:
        raise error

    monkeypatch.setattr(bot.http, "get_from_cdn", get_from_cdn)

    with pytest.raises(DiscordError) as caught:
        await DiscordClientPort(bot).read_attachment("https://cdn.example.com/a.png")
    assert caught.value.permanent is permanent


# --- thread lifecycle (issue #18) ---------------------------------------------------------


def thread_payload(parent_id: int = FORUM_CHANNEL_ID, **metadata: Any) -> dict[str, Any]:
    """A THREAD_UPDATE / THREAD_DELETE payload as the gateway sends it (fake IDs)."""
    return {
        "id": str(THREAD_ID),
        "type": discord.ChannelType.public_thread.value,
        "guild_id": str(GUILD_ID),
        "parent_id": str(parent_id),
        "thread_metadata": {"archived": False, "locked": False, **metadata},
    }


@pytest.mark.parametrize(
    ("metadata", "closed"),
    [
        ({"archived": True}, True),
        ({"locked": True}, True),  # nobody but moderators can post: treat it as archived
        ({"archived": True, "locked": True}, True),
        ({}, False),
    ],
)
async def test_thread_updates_in_the_forum_are_handed_on(bot, recorder, metadata, closed):
    await bot.on_raw_thread_update(discord.RawThreadUpdateEvent(thread_payload(**metadata)))

    assert recorder.thread_events == [("update", THREAD_ID, closed)]
    assert recorder.locked is metadata.get("locked", False)


async def test_thread_updates_elsewhere_are_ignored(bot, recorder):
    payload = thread_payload(parent_id=FORUM_CHANNEL_ID + 1, archived=True)

    await bot.on_raw_thread_update(discord.RawThreadUpdateEvent(payload))
    await bot.on_raw_thread_delete(discord.RawThreadDeleteEvent(payload))

    assert recorder.thread_events == []


async def test_a_deleted_thread_in_the_forum_is_handed_on(bot, recorder):
    await bot.on_raw_thread_delete(discord.RawThreadDeleteEvent(thread_payload()))

    assert recorder.thread_events == [("delete", THREAD_ID, None)]


def thread_with_bot_post(monkeypatch, bot) -> tuple[FakeThread, FakeMessage]:
    thread = FakeThread()
    posted = FakeMessage(channel=thread, author=FakeMember(id=BOT_USER_ID, bot=True))
    thread.messages[posted.id] = posted
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)
    return thread, posted


async def test_edit_message_replaces_the_content_with_mentions_disabled(bot, monkeypatch):
    _, posted = thread_with_bot_post(monkeypatch, bot)

    found = await DiscordClientPort(bot).edit_message(THREAD_ID, posted.id, "@everyone 直した")

    assert found is True
    [kwargs] = posted.edits
    assert kwargs["content"] == "@everyone 直した"
    mentions = kwargs["allowed_mentions"]
    assert (mentions.everyone, mentions.users, mentions.roles) == (False, False, False)


async def test_edit_message_of_a_deleted_message_is_false(bot, monkeypatch):
    _, posted = thread_with_bot_post(monkeypatch, bot)
    posted.deleted = True

    assert await DiscordClientPort(bot).edit_message(THREAD_ID, posted.id, "x") is False


async def test_edit_message_in_a_thread_that_is_gone_is_false(bot, monkeypatch):
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: None)

    async def fetch_channel(channel_id: int) -> None:
        raise http_error(discord.NotFound, 404)

    monkeypatch.setattr(bot, "fetch_channel", fetch_channel)

    assert await DiscordClientPort(bot).edit_message(THREAD_ID, 4242, "x") is False


async def test_typing_shows_typing_in_the_thread_once(bot, monkeypatch):
    thread = FakeThread()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    await DiscordClientPort(bot).typing(THREAD_ID)

    assert thread.typed == 1


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (http_error(discord.Forbidden, 403), True),
        (http_error(discord.HTTPException, 400), True),
        (http_error(discord.DiscordServerError, 503), False),
        (OSError("connection reset"), False),
    ],
)
@pytest.mark.parametrize("operation", ["edit", "delete"])
async def test_edit_and_delete_failures_are_classified(
    bot, monkeypatch, error, permanent, operation
):
    _, posted = thread_with_bot_post(monkeypatch, bot)

    async def fail(*args: Any, **kwargs: Any) -> None:
        raise error

    setattr(posted, operation, fail)
    port = DiscordClientPort(bot)

    with pytest.raises(DiscordError) as caught:
        if operation == "edit":
            await port.edit_message(THREAD_ID, posted.id, "x")
        else:
            await port.delete_message(THREAD_ID, posted.id)
    assert caught.value.permanent is permanent


async def test_delete_message_deletes_it(bot, monkeypatch):
    _, posted = thread_with_bot_post(monkeypatch, bot)

    await DiscordClientPort(bot).delete_message(THREAD_ID, posted.id)

    assert posted.deleted is True


async def test_delete_message_of_a_message_already_gone_is_not_an_error(bot, monkeypatch):
    _, posted = thread_with_bot_post(monkeypatch, bot)
    posted.deleted = True

    await DiscordClientPort(bot).delete_message(THREAD_ID, posted.id)


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (http_error(discord.Forbidden, 403), True),
        (http_error(discord.DiscordServerError, 503), False),
        (OSError("connection reset"), False),
    ],
)
async def test_typing_failures_are_classified(bot, monkeypatch, error, permanent):
    thread = FakeThread()

    def typing() -> Any:
        async def fail() -> None:
            raise error

        return fail()

    thread.typing = typing
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    with pytest.raises(DiscordError) as caught:
        await DiscordClientPort(bot).typing(THREAD_ID)
    assert caught.value.permanent is permanent


async def test_the_bots_own_port_ignores_a_username(bot, monkeypatch):
    thread = FakeThread()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    await DiscordClientPort(bot).post(THREAD_ID, "x", nonce="n", username="Muse アプリ")

    [(content, kwargs)] = thread.sent
    assert content == "x"
    assert "username" not in kwargs


async def test_rename_thread_edits_only_the_threads_name(bot, monkeypatch):
    # #76: the name Muse gave the side chat. An audit log reason says who renamed it.
    thread = FakeThread()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    await DiscordClientPort(bot).rename_thread(THREAD_ID, "旅行の計画")

    assert thread.name == "旅行の計画"
    [kwargs] = thread.edits
    assert set(kwargs) == {"name", "reason"}
    assert "BRIDGE_SYNC_THREAD_TITLE" in kwargs["reason"]


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (http_error(discord.Forbidden, 403), True),  # no Manage Threads
        (http_error(discord.NotFound, 404), True),
        (http_error(discord.HTTPException, 400), True),  # an archived thread
        (http_error(discord.HTTPException, 429), False),
        (http_error(discord.DiscordServerError, 503), False),
        (discord.RateLimited(600.0), False),
        (OSError("connection reset"), False),
    ],
)
async def test_rename_failures_are_classified(bot, monkeypatch, error, permanent):
    thread = FakeThread()

    async def edit(**kwargs: Any) -> None:
        raise error

    thread.edit = edit
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)

    with pytest.raises(DiscordError) as caught:
        await DiscordClientPort(bot).rename_thread(THREAD_ID, "x")
    assert caught.value.permanent is permanent


# --- threads for side chats made in the Muse app (#78) -------------------------------------


async def test_create_thread_starts_a_forum_post_without_mentions(bot, monkeypatch):
    forum = FakeForumChannel()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: forum)
    port = DiscordClientPort(bot, forum_channel_id=FORUM_CHANNEL_ID)

    created = await port.create_thread("旅行の計画", "最初の投稿 @everyone")

    [thread] = forum.made_threads
    assert created == NewThread(
        thread_id=thread.id, forum_channel_id=FORUM_CHANNEL_ID, guild_id=GUILD_ID
    )
    [kwargs] = forum.created
    assert (kwargs["name"], kwargs["content"]) == ("旅行の計画", "最初の投稿 @everyone")
    mentions = kwargs["allowed_mentions"]
    assert (mentions.everyone, mentions.users, mentions.roles) == (False, False, False)
    assert "BRIDGE_SYNC_MUSE_SIDE_CHATS" in kwargs["reason"]


async def test_create_thread_fetches_a_forum_not_in_the_cache(bot, monkeypatch):
    forum = FakeForumChannel()
    fetched: list[int] = []

    async def fetch_channel(channel_id: int) -> Any:
        fetched.append(channel_id)
        return forum

    monkeypatch.setattr(bot, "get_channel", lambda channel_id: None)
    monkeypatch.setattr(bot, "fetch_channel", fetch_channel)

    await DiscordClientPort(bot, forum_channel_id=FORUM_CHANNEL_ID).create_thread("n", "c")

    assert fetched == [FORUM_CHANNEL_ID]
    assert len(forum.made_threads) == 1


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (http_error(discord.Forbidden, 403), True),  # cannot make posts in the forum
        (http_error(discord.HTTPException, 400), True),  # the forum requires a tag
        (http_error(discord.DiscordServerError, 503), False),
        (OSError("connection reset"), False),
    ],
)
async def test_create_thread_failures_are_classified(bot, monkeypatch, error, permanent):
    forum = FakeForumChannel()
    forum.errors.append(error)
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: forum)

    with pytest.raises(DiscordError) as caught:
        await DiscordClientPort(bot, forum_channel_id=FORUM_CHANNEL_ID).create_thread("n", "c")
    assert caught.value.permanent is permanent


async def test_create_thread_refuses_a_channel_that_is_not_a_forum(bot, monkeypatch):
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: FakeThread())

    with pytest.raises(DiscordError) as caught:
        await DiscordClientPort(bot, forum_channel_id=FORUM_CHANNEL_ID).create_thread("n", "c")
    assert caught.value.permanent is True


async def test_the_first_post_of_a_thread_the_bot_made_is_not_relayed(bot, recorder, monkeypatch):
    # The bridge's own starter post comes back through on_message like any other.
    forum = FakeForumChannel()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: forum)
    await DiscordClientPort(bot, forum_channel_id=FORUM_CHANNEL_ID).create_thread("n", "同期した")
    [starter] = forum.made_threads[0].messages.values()

    await bot.on_message(starter)

    assert recorder.messages == []
    assert await bot.refusal(starter) == "own_message"


async def test_create_thread_refuses_any_channel_that_is_not_a_forum(bot, monkeypatch):
    # A text channel has create_thread too, with other arguments.
    async def create_thread(**kwargs: Any) -> Any:
        raise TypeError("unexpected keyword argument 'content'")

    channel = SimpleNamespace(id=FORUM_CHANNEL_ID, create_thread=create_thread)
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: channel)

    with pytest.raises(DiscordError) as caught:
        await DiscordClientPort(bot, forum_channel_id=FORUM_CHANNEL_ID).create_thread("n", "c")
    assert caught.value.permanent is True


async def test_a_moderator_post_carries_the_lock_even_after_unarchiving(bot, recorder):
    thread = FakeThread()
    thread.locked = True
    await bot.on_message(FakeMessage(channel=thread))
    assert recorder.messages[0].thread_locked


async def test_a_rename_already_applied_on_discord_needs_no_second_edit(bot, monkeypatch):
    thread = FakeThread()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)
    await DiscordClientPort(bot).rename_thread(THREAD_ID, thread.name)
    assert thread.edits == []


@pytest.mark.parametrize("flag", ["archived", "locked"])
async def test_a_thread_closed_just_before_edit_is_not_renamed(bot, monkeypatch, flag):
    thread = FakeThread()
    setattr(thread, flag, True)
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: thread)
    with pytest.raises(DiscordError) as exc:
        await DiscordClientPort(bot).rename_thread(THREAD_ID, "変更")
    assert exc.value.permanent
    assert thread.edits == []


async def test_a_partial_thread_update_does_not_signal_an_unlock(bot, recorder):
    payload = thread_payload()
    del payload["thread_metadata"]
    await bot.on_raw_thread_update(discord.RawThreadUpdateEvent(payload))
    assert recorder.thread_events == []
