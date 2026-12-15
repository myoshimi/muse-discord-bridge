"""Stand-ins for a forum channel's webhook API and a discord.Webhook.

Only what ``discord_io.webhook_poster`` touches is modelled. IDs are small fake numbers
and the token is a placeholder.
"""

from __future__ import annotations

import asyncio
import itertools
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


def http_error(
    cls: type[discord.HTTPException], status: int, code: int = 0
) -> discord.HTTPException:
    return cls(SimpleNamespace(status=status, reason="reason"), {"code": code, "message": "error"})


class FakeWebhook:
    """Stands in for discord.Webhook: records sends, can be scripted to fail."""

    def __init__(self, *, name: str = WEBHOOK_NAME, owner_id: int = BOT_USER_ID) -> None:
        self.id = next(_ids)
        self.name = name
        self.user = FakeMember(id=owner_id, bot=owner_id == BOT_USER_ID)
        self.token = WEBHOOK_TOKEN
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.messages: list[FakeMessage] = []
        self.errors: list[BaseException] = []

    async def send(self, content: str, **kwargs: Any) -> FakeMessage:
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((content, kwargs))
        username = kwargs["username"]
        message = FakeMessage(
            channel=FakeThread(id=kwargs["thread"].id),
            # A webhook's message has the webhook as its author.
            author=FakeMember(id=self.id, display_name=username, name=username, bot=False),
            content=content,
            webhook_id=self.id,
        )
        self.messages.append(message)
        return message


class FakeForum:
    """Stands in for the forum channel's webhook API."""

    def __init__(self, hooks: list[FakeWebhook] | None = None) -> None:
        self.id = FORUM_CHANNEL_ID
        self.hooks = list(hooks or [])
        self.listed = 0
        self.created: list[FakeWebhook] = []
        self.list_errors: list[BaseException] = []
        self.create_errors: list[BaseException] = []

    async def webhooks(self) -> list[FakeWebhook]:
        await asyncio.sleep(0)  # lets concurrent callers interleave
        self.listed += 1
        if self.list_errors:
            raise self.list_errors.pop(0)
        return list(self.hooks)

    async def create_webhook(self, *, name: str, reason: str | None = None) -> FakeWebhook:
        await asyncio.sleep(0)
        if self.create_errors:
            raise self.create_errors.pop(0)
        hook = FakeWebhook(name=name)
        self.created.append(hook)
        self.hooks.append(hook)
        return hook
