"""Lightweight stand-ins for the discord.py objects the bridge reads.

Only the attributes the bridge touches are modelled. `FakeThread` subclasses
`discord.Thread` so that production code can keep the real
`isinstance(channel, discord.Thread)` check instead of duck typing on
`parent_id`; every other fake is a plain object, because the bridge only reads
attributes from them.

IDs here are small, obviously fake numbers. Never put real Discord IDs in tests.
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import discord

GUILD_ID = 10
FORUM_CHANNEL_ID = 100
OTHER_CHANNEL_ID = 200
THREAD_ID = 1000
BOT_USER_ID = 900
USER_ID = 500
ROLE_ID = 300
CREATED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

_message_ids = itertools.count(5000)


@dataclass
class FakeGuild:
    """Members are looked up in ``members``; fetch_member of anyone else is a 404."""

    id: int = GUILD_ID
    members: dict[int, FakeMember] = field(default_factory=dict)
    fetched: list[int] = field(default_factory=list)

    def get_member(self, user_id: int, /) -> FakeMember | None:
        return None

    async def fetch_member(self, member_id: int, /) -> FakeMember:
        self.fetched.append(member_id)
        if member_id not in self.members:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "Unknown Member"
            )
        return self.members[member_id]


@dataclass
class FakeRole:
    id: int = ROLE_ID


@dataclass
class FakeMember:
    """Stands in for discord.Member / discord.User.

    `roles=None` (the default) models a plain `discord.User`, which has no
    member information; give a list of roles to model a `discord.Member`.
    """

    id: int = USER_ID
    display_name: str = "Alice"
    name: str = "alice"
    bot: bool = False
    roles: list[FakeRole] | None = None


@dataclass
class FakeAttachment:
    filename: str = "photo.png"
    url: str = "https://cdn.example.com/attachments/photo.png"
    size: int = 1234
    content_type: str | None = "image/png"


@dataclass
class FakeTextChannel:
    """A channel that is not a thread (a text channel, a DM, ...)."""

    id: int = OTHER_CHANNEL_ID
    guild: FakeGuild = field(default_factory=FakeGuild)


class FakeThread(discord.Thread):
    """A forum (or text-channel) thread. Records what is sent to it."""

    def __init__(
        self,
        *,
        id: int = THREAD_ID,
        name: str = "質問スレッド",
        parent_id: int = FORUM_CHANNEL_ID,
        guild: FakeGuild | None = None,
    ) -> None:
        # discord.Thread.__init__ needs a gateway payload and connection state;
        # set the slots the bridge reads directly instead.
        self.id = id
        self.name = name
        self.locked = False
        self.archived = False
        self.parent_id = parent_id
        self.guild = guild if guild is not None else FakeGuild()  # type: ignore[assignment]
        self.sent: list[tuple[str | None, dict[str, Any]]] = []
        self.messages: dict[int, FakeMessage] = {}  # what fetch_message finds
        self.typed = 0  # times "typing…" was triggered
        self.edits: list[dict[str, Any]] = []  # keyword arguments of each Thread.edit

    def __repr__(self) -> str:
        return f"<FakeThread id={self.id} name={self.name!r} parent_id={self.parent_id}>"

    async def fetch_message(self, id: int, /) -> FakeMessage:  # type: ignore[override]
        if id not in self.messages:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
            )
        return self.messages[id]

    def get_partial_message(self, message_id: int, /) -> FakeMessage:  # type: ignore[override]
        return self.messages[message_id]

    async def edit(self, **kwargs: Any) -> FakeThread:  # type: ignore[override]
        self.edits.append(kwargs)
        if "name" in kwargs:
            self.name = kwargs["name"]
        return self

    def typing(self) -> Any:  # type: ignore[override]
        """Like discord.py: awaiting the result triggers "typing…" once."""

        async def trigger() -> None:
            self.typed += 1

        return trigger()

    async def send(self, content: str | None = None, **kwargs: Any) -> FakeMessage:  # type: ignore[override]
        self.sent.append((content, kwargs))
        return FakeMessage(
            channel=self,
            author=FakeMember(id=BOT_USER_ID, display_name="bridge", name="bridge", bot=True),
            content=content or "",
        )


@dataclass
class FakeMessage:
    """Stands in for discord.Message.

    `clean_content` defaults to `content`; set it explicitly to model mentions
    that discord.py would render as `@name` / `#channel`.
    """

    channel: Any = field(default_factory=FakeThread)
    author: FakeMember = field(default_factory=FakeMember)
    content: str = "こんにちは"
    clean_content: str | None = None
    attachments: list[FakeAttachment] = field(default_factory=list)
    type: discord.MessageType = discord.MessageType.default
    webhook_id: int | None = None
    created_at: datetime = CREATED_AT
    id: int = field(default_factory=lambda: next(_message_ids))
    reactions: list[str] = field(default_factory=list)
    edits: list[dict[str, Any]] = field(default_factory=list)
    deleted: bool = False  # deleted on Discord: edits and deletes get a 404

    def __post_init__(self) -> None:
        if self.clean_content is None:
            self.clean_content = self.content

    @property
    def guild(self) -> FakeGuild | None:
        return getattr(self.channel, "guild", None)

    async def add_reaction(self, emoji: str) -> None:
        self.reactions.append(emoji)

    async def edit(self, **kwargs: Any) -> FakeMessage:
        self._found()
        self.edits.append(kwargs)
        self.content = kwargs.get("content", self.content)
        return self

    async def delete(self, *, delay: float | None = None) -> None:
        self._found()
        self.deleted = True

    def _found(self) -> None:
        if self.deleted:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
            )


class FakeForumChannel(discord.ForumChannel):
    """A forum channel: ``create_thread`` makes a :class:`FakeThread` whose first message is
    the bot's (#78). ``errors`` are raised by the next calls, in order. It subclasses
    ``discord.ForumChannel`` (like :class:`FakeThread`) for the port's type check."""

    def __init__(self, *, id: int = FORUM_CHANNEL_ID, guild: FakeGuild | None = None) -> None:
        # discord.ForumChannel.__init__ needs a gateway payload; set what the port reads.
        self.id = id
        self.guild = guild if guild is not None else FakeGuild()  # type: ignore[assignment]
        self.created: list[dict[str, Any]] = []  # keyword arguments of each create_thread
        self.made_threads: list[FakeThread] = []
        self.errors: list[BaseException] = []
        self._ids = itertools.count(3000)

    def __repr__(self) -> str:
        return f"<FakeForumChannel id={self.id}>"

    async def create_thread(self, **kwargs: Any) -> Any:  # type: ignore[override]
        await asyncio.sleep(0)
        if self.errors:
            raise self.errors.pop(0)
        self.created.append(kwargs)
        thread = FakeThread(
            id=next(self._ids), name=kwargs["name"], parent_id=self.id, guild=self.guild
        )
        message = FakeMessage(
            channel=thread,
            author=FakeMember(id=BOT_USER_ID, display_name="bridge", name="bridge", bot=True),
            content=kwargs.get("content") or "",
        )
        thread.messages[message.id] = message
        self.made_threads.append(thread)
        return SimpleNamespace(thread=thread, message=message)


class FakeClientUser:
    """Stands in for discord.ClientUser: records ``edit`` calls, can fail or hang."""

    def __init__(self, *, id: int = BOT_USER_ID, name: str = "bridge-bot") -> None:
        self.id = id
        self.name = name
        self.edits: list[dict[str, Any]] = []
        self.errors: list[BaseException] = []
        self.hang = False

    async def edit(self, **kwargs: Any) -> FakeClientUser:
        await asyncio.sleep(0)
        if self.hang:
            await asyncio.Event().wait()
        if self.errors:
            raise self.errors.pop(0)
        self.edits.append(kwargs)
        if "username" in kwargs:
            self.name = kwargs["username"]
        return self
