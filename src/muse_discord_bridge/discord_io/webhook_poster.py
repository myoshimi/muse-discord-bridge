"""Posting replies through a forum webhook, under the Muse's name (#19, design 9.2).

Opt-in (``BRIDGE_POST_VIA_WEBHOOK=true``). :class:`WebhookPort` is the bridge's
:class:`~muse_discord_bridge.bridge.DiscordPort`: it posts through one webhook the bot owns
on the forum channel and leaves the rest of the port (reading, reacting) to the bot
(``inner``).

The bot needs **Manage Webhooks** on the forum channel to find or make the webhook.

Webhook posts are never relayed back to Muse: ``filters.skip_reason`` drops any message
with a ``webhook_id`` (design 10).

Discord's webhook API takes no ``nonce``, so the nonce the bridge passes is not used: a
post that went through but whose answer was lost (a timeout, a dropped connection) is
posted again on the retry.

The webhook's token is a credential; nothing here logs the webhook object, its URL or the
reply text.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import discord

from muse_discord_bridge.bridge import DiscordError, DiscordPort, Refused
from muse_discord_bridge.discord_io.bot import _NETWORK_ERRORS, BridgeBot, _discord_error
from muse_discord_bridge.discord_io.models import ForumMessage
from muse_discord_bridge.muse.client import MuseError

log = logging.getLogger(__name__)

# Discord refuses webhook names that contain "discord", so not the project's name.
WEBHOOK_NAME = "muse-bridge"
FALLBACK_NAME = "Muse"
MAX_USERNAME = 80
UNKNOWN_WEBHOOK = 10015  # Discord's JSON error code
_REFUSED_PARTS = ("discord", "clyde")
_REFUSED_NAMES = frozenset({"everyone", "here"})
MANAGE_WEBHOOKS_HINT = "give the bot Manage Webhooks on the forum channel"


class WebhookPermissionError(DiscordError):
    """The bot may not list or make the forum channel's webhooks (no Manage Webhooks)."""

    def __init__(self) -> None:
        super().__init__(
            f"discord refused to manage the forum's webhooks: {MANAGE_WEBHOOKS_HINT}",
            permanent=True,
        )


def _is_ours(hook: Any, bot_id: int | None) -> bool:
    """The bridge's webhook: made by this bot under WEBHOOK_NAME, and usable (has a token)."""
    owner = hook.user
    return (
        hook.name == WEBHOOK_NAME
        and owner is not None
        and owner.id == bot_id
        and hook.token is not None
    )


def webhook_username(name: str | None) -> str:
    """The name to post under: the Muse's name if Discord takes it, otherwise "Muse".

    Discord takes 1 to 80 characters and refuses names containing "discord" or "clyde",
    and the names "everyone" and "here".
    """
    name = (name or "").strip()[:MAX_USERNAME].strip()
    lowered = name.lower()
    if not name or lowered in _REFUSED_NAMES or any(p in lowered for p in _REFUSED_PARTS):
        return FALLBACK_NAME
    return name


class WebhookPort:
    """A :class:`~muse_discord_bridge.bridge.DiscordPort` that posts through a webhook.

    ``muse_name`` is asked at :meth:`prepare` and again on the first post an hour
    (``name_refresh_s``) later. A failed or slow (``name_timeout_s``) answer keeps the last
    name, or "Muse" when there is none yet.
    """

    def __init__(
        self,
        client: BridgeBot,
        inner: DiscordPort,
        *,
        forum_channel_id: int,
        muse_name: Callable[[], Awaitable[str | None]],
        name_refresh_s: float = 3600.0,
        name_timeout_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._inner = inner
        self._forum_channel_id = forum_channel_id
        self._muse_name = muse_name
        self._name_refresh_s = name_refresh_s
        self._name_timeout_s = name_timeout_s
        self._clock = clock
        self._hook: Any = None  # discord.Webhook; holds the token
        self._hook_lock = asyncio.Lock()
        self._name: str | None = None
        self._name_asked_at: float | None = None
        self._name_lock = asyncio.Lock()

    async def prepare(self) -> None:
        """Find or make the webhook and ask for the Muse's name, before the first reply.

        Raises :class:`WebhookPermissionError` without Manage Webhooks. Other failures are
        logged and left to the first post.
        """
        await self._username()
        try:
            await self._webhook()
        except WebhookPermissionError:
            raise
        except DiscordError as exc:
            log.warning(
                "could not set up the reply webhook yet; the first reply tries again",
                extra={"error": str(exc)},
            )

    async def fetch_message(self, thread_id: int, message_id: int) -> ForumMessage | Refused | None:
        return await self._inner.fetch_message(thread_id, message_id)

    async def add_reaction(self, thread_id: int, message_id: int, emoji: str) -> None:
        await self._inner.add_reaction(thread_id, message_id, emoji)

    def __getattr__(self, name: str) -> Any:
        # Only for what is not defined here: the rest of the port (reading, reacting, and
        # whatever DiscordPort gains later) stays with the bot.
        if name.startswith("_"):
            raise AttributeError(name)  # also ``_inner`` itself before __init__ set it
        return getattr(self._inner, name)

    async def post(self, thread_id: int, content: str, *, nonce: str) -> int:
        # ``nonce`` is not used: webhooks do not take one (see the module docstring).
        hook = await self._webhook()
        username = await self._username()
        try:
            message = await hook.send(
                content,
                username=username,
                thread=discord.Object(id=thread_id),
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
        except discord.NotFound as exc:
            if exc.code != UNKNOWN_WEBHOOK:
                raise _discord_error(exc) from exc
            # Someone deleted it: make a new one on the retry.
            self._hook = None
            log.warning("the reply webhook was deleted; making a new one")
            raise DiscordError("the reply webhook was deleted", permanent=False) from exc
        except (discord.HTTPException, *_NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        return message.id

    async def _webhook(self) -> Any:
        async with self._hook_lock:
            if self._hook is None:
                self._hook = await self._find_or_make()
            return self._hook

    async def _find_or_make(self) -> Any:
        bot_user = self._client.user
        bot_id = bot_user.id if bot_user else None
        try:
            forum: Any = self._client.get_channel(self._forum_channel_id)
            if forum is None:
                forum = await self._client.fetch_channel(self._forum_channel_id)
            for hook in await forum.webhooks():
                if _is_ours(hook, bot_id):
                    return hook
            hook = await forum.create_webhook(
                name=WEBHOOK_NAME, reason="muse-discord-bridge posts the Muse's replies"
            )
        except discord.Forbidden as exc:
            log.error(
                "discord refused to manage the forum's webhooks",
                extra={"channel_id": self._forum_channel_id, "hint": MANAGE_WEBHOOKS_HINT},
            )
            raise WebhookPermissionError() from exc
        except (discord.HTTPException, *_NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        log.info("made the reply webhook", extra={"channel_id": self._forum_channel_id})
        return hook

    async def _username(self) -> str:
        async with self._name_lock:
            now = self._clock()
            due = self._name_asked_at is None or now - self._name_asked_at >= self._name_refresh_s
            if due:
                self._name_asked_at = now
                try:
                    async with asyncio.timeout(self._name_timeout_s):
                        name = await self._muse_name()
                except (MuseError, TimeoutError) as exc:
                    log.warning(
                        "could not ask for the muse's name; keeping the last one",
                        extra={"error": type(exc).__name__},
                    )
                else:
                    if name is not None:
                        self._name = name
            return webhook_username(self._name)
