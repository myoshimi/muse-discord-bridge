"""Stand-ins for a forum channel's webhook API and a discord.Webhook.

Only what ``discord_io.webhook_poster`` touches is modelled. IDs are small fake numbers
and the token is a placeholder.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import discord

from muse_discord_bridge.discord_io.webhook_poster import WEBHOOK_NAME
from tests.fakes.fake_discord import (
    BOT_USER_ID,
    FORUM_CHANNEL_ID,
    FakeMember,
    FakeMessage,
    FakeThread,
)

WEBHOOK_TOKEN = "webhook-token-that-must-never-be-logged"
OTHER_USER_ID = 501

_ids = itertools.count(7000)
_message_ids = itertools.count(1)


def _snowflake_now() -> int:
    """A message ID as Discord makes them: from the current time."""
    return discord.utils.time_snowflake(datetime.now(UTC)) + next(_message_ids)


class FakeHistoryThread(FakeThread):
    """A thread whose recent messages can be read back with ``history``."""

    def __init__(self, *, id: int) -> None:
        super().__init__(id=id)
        self.posted: list[FakeMessage] = []
        self.history_calls: list[tuple[int | None, int]] = []  # (limit, after ID)
        self.history_errors: list[BaseException] = []

    def history(self, *, limit: int | None = 100, after: Any = None) -> AsyncIterator[FakeMessage]:
        self.history_calls.append((limit, after.id))
        return self._history(limit, after.id)

    async def _history(self, limit: int | None, after_id: int) -> AsyncIterator[FakeMessage]:
        if self.history_errors:
            raise self.history_errors.pop(0)
        newer = [m for m in self.posted if m.id > after_id]
        for message in newer[:limit]:
            yield message


def http_error(
    cls: type[discord.HTTPException], status: int, code: int = 0
) -> discord.HTTPException:
    return cls(SimpleNamespace(status=status, reason="reason"), {"code": code, "message": "error"})


class FakeWebhook:
    """Stands in for discord.Webhook: records sends, can be scripted to fail."""

    def __init__(
        self,
        *,
        name: str = WEBHOOK_NAME,
        owner_id: int = BOT_USER_ID,
        threads: dict[int, FakeHistoryThread] | None = None,
    ) -> None:
        self.id = next(_ids)
        self.threads = threads if threads is not None else {}  # where its posts land
        self.name = name
        self.user = FakeMember(id=owner_id, bot=owner_id == BOT_USER_ID)
        self.token = WEBHOOK_TOKEN
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.messages: list[FakeMessage] = []
        self.errors: list[BaseException] = []
        self.lost_answers = 0  # the next posts go through, but the answer is lost
        self.edits: list[tuple[int, str, dict[str, Any]]] = []  # (message ID, content, kwargs)
        self.deletes: list[tuple[int, dict[str, Any]]] = []
        self.edit_errors: list[BaseException] = []
        self.delete_errors: list[BaseException] = []
        self.avatar: bytes | None = None
        self.profile_edits: list[dict[str, Any]] = []  # Webhook.edit calls
        self.profile_errors: list[BaseException] = []

    async def send(self, content: str, **kwargs: Any) -> FakeMessage:
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((content, kwargs))
        username = kwargs["username"]
        thread_id = kwargs["thread"].id
        thread = self.threads.setdefault(thread_id, FakeHistoryThread(id=thread_id))
        message = FakeMessage(
            channel=thread,
            # A webhook's message has the webhook as its author.
            author=FakeMember(id=self.id, display_name=username, name=username, bot=False),
            content=content,
            webhook_id=self.id,
            id=_snowflake_now(),
        )
        self.messages.append(message)
        thread.posted.append(message)
        if self.lost_answers:
            self.lost_answers -= 1
            raise TimeoutError()
        return message

    async def edit(self, **kwargs: Any) -> FakeWebhook:
        await asyncio.sleep(0)
        if self.profile_errors:
            raise self.profile_errors.pop(0)
        self.profile_edits.append(kwargs)
        if "avatar" in kwargs:
            self.avatar = kwargs["avatar"]
        return self

    def _own(self, message_id: int) -> FakeMessage:
        """A webhook can touch only its own messages: Discord answers 10008 for others."""
        for message in self.messages:
            if message.id == message_id:
                return message
        raise http_error(discord.NotFound, 404, 10008)

    async def edit_message(self, message_id: int, *, content: str, **kwargs: Any) -> FakeMessage:
        if self.edit_errors:
            raise self.edit_errors.pop(0)
        message = self._own(message_id)
        self.edits.append((message_id, content, kwargs))
        message.content = content
        return message

    async def delete_message(self, message_id: int, **kwargs: Any) -> None:
        if self.delete_errors:
            raise self.delete_errors.pop(0)
        self.messages.remove(self._own(message_id))
        self.deletes.append((message_id, kwargs))


class FakeForum:
    """Stands in for the forum channel's webhook API."""

    def __init__(self, hooks: list[FakeWebhook] | None = None) -> None:
        self.id = FORUM_CHANNEL_ID
        self.hooks = list(hooks or [])
        self.listed = 0
        self.created: list[FakeWebhook] = []
        self.list_errors: list[BaseException] = []
        self.create_errors: list[BaseException] = []
        self.threads: dict[int, FakeHistoryThread] = {}  # what the webhooks posted to

    async def webhooks(self) -> list[FakeWebhook]:
        await asyncio.sleep(0)  # lets concurrent callers interleave
        self.listed += 1
        if self.list_errors:
            raise self.list_errors.pop(0)
        return list(self.hooks)

    async def create_webhook(
        self, *, name: str, avatar: bytes | None = None, reason: str | None = None
    ) -> FakeWebhook:
        await asyncio.sleep(0)
        if self.create_errors:
            raise self.create_errors.pop(0)
        hook = FakeWebhook(name=name, threads=self.threads)
        hook.avatar = avatar
        self.created.append(hook)
        self.hooks.append(hook)
        return hook
