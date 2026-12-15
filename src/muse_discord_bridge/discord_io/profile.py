"""The bot's avatar and username, applied from the settings (#65, design 10).

Runs once, in the background, after the first ``on_ready``: it never holds up the read back
or the bridge's start. Each part that fails gives a WARNING and the rest goes on; the bridge
relays all the same.

- ``BRIDGE_BOT_AVATAR``: the image's SHA-256 is compared with the one last applied (kept in
  the store under :data:`BOT_AVATAR_KEY`, with the bot's user ID), and the avatar is set only
  when they differ. Discord limits avatar changes tightly, so they are not made on every
  start. With replies going through a webhook, the webhook gets the same image the same way
  (:data:`WEBHOOK_AVATAR_KEY`, with the webhook's ID).
- ``BRIDGE_BOT_NAME_FROM_MUSE``: the username is set to the Muse's name, cleaned up as
  :func:`~muse_discord_bridge.discord_io.webhook_poster.bot_username` does, only when it
  differs from the bot's current one. Discord allows about 2 username changes an hour.

discord.py waits out a rate limit (HTTP 429) itself, so each change gets
:data:`EDIT_TIMEOUT_S`; a change still held back then is given up with a WARNING, and the
next start tries again. Nothing logged holds the image, the URL's query or any token.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import discord

from muse_discord_bridge.bridge import DiscordError
from muse_discord_bridge.config import avatar_source_for_logs
from muse_discord_bridge.discord_io.avatar import AvatarError, load_avatar
from muse_discord_bridge.discord_io.bot import NETWORK_ERRORS
from muse_discord_bridge.discord_io.webhook_poster import bot_username
from muse_discord_bridge.muse.client import MuseError

log = logging.getLogger(__name__)

BOT_AVATAR_KEY = "bot_avatar_sha256"  # "<bot user ID>:<SHA-256 of the image>"
WEBHOOK_AVATAR_KEY = "webhook_avatar_sha256"  # "<webhook ID>:<SHA-256 of the image>"
EDIT_TIMEOUT_S = 30.0
NAME_TIMEOUT_S = 5.0
_RATE_LIMITED = 429


class StateStore(Protocol):
    def get_state(self, key: str) -> str | None: ...

    def set_state(self, key: str, value: str) -> None: ...


class WebhookAvatar(Protocol):
    """What :class:`~muse_discord_bridge.discord_io.webhook_poster.WebhookPort` offers."""

    def use_avatar(self, data: bytes) -> None: ...

    async def webhook_id(self) -> int: ...

    async def set_avatar(self, data: bytes) -> None: ...


class ProfileSync:
    """Applies the avatar and username settings to ``client.user`` (and the webhook)."""

    def __init__(
        self,
        client: Any,
        *,
        state: StateStore,
        avatar_source: str | None,
        name_from_muse: bool,
        muse_name: Callable[[], Awaitable[str | None]],
        webhook: WebhookAvatar | None = None,
        load: Callable[[str], Awaitable[bytes]] = load_avatar,
        edit_timeout_s: float = EDIT_TIMEOUT_S,
        name_timeout_s: float = NAME_TIMEOUT_S,
    ) -> None:
        self._client = client
        self._state = state
        self._avatar_source = avatar_source
        self._name_from_muse = name_from_muse
        self._muse_name = muse_name
        self._webhook = webhook
        self._load = load
        self._edit_timeout_s = edit_timeout_s
        self._name_timeout_s = name_timeout_s

    @property
    def enabled(self) -> bool:
        """Whether there is anything to do."""
        return self._avatar_source is not None or self._name_from_muse

    async def run(self) -> None:
        """Apply the settings. Never raises (but lets cancellation through)."""
        try:
            if self._avatar_source is not None:
                await self._sync_avatar(self._avatar_source)
            if self._name_from_muse:
                await self._sync_name()
        except Exception:
            log.exception("could not update the bot's profile")

    async def _sync_avatar(self, source: str) -> None:
        try:
            data = await self._load(source)
        except AvatarError as exc:
            log.warning(
                "cannot use BRIDGE_BOT_AVATAR; the avatar is left as it is",
                extra={"source": avatar_source_for_logs(source), "error": str(exc)},
            )
            return
        digest = hashlib.sha256(data).hexdigest()
        user = self._client.user
        if user is None:
            log.warning("the bot's user is not known yet; the avatar is left as it is")
        else:
            await self._apply(
                BOT_AVATAR_KEY, f"{user.id}:{digest}", "bot", lambda: user.edit(avatar=data)
            )
        if self._webhook is not None:
            await self._sync_webhook_avatar(self._webhook, data, digest)

    async def _sync_webhook_avatar(self, webhook: WebhookAvatar, data: bytes, digest: str) -> None:
        webhook.use_avatar(data)
        try:
            hook_id = await webhook.webhook_id()
        except DiscordError as exc:
            log.warning(
                "could not find the reply webhook to set its avatar", extra={"error": str(exc)}
            )
            return
        await self._apply(
            WEBHOOK_AVATAR_KEY, f"{hook_id}:{digest}", "webhook", lambda: webhook.set_avatar(data)
        )

    async def _apply(
        self, key: str, marker: str, target: str, change: Callable[[], Awaitable[Any]]
    ) -> None:
        """Make ``change`` unless ``marker`` is what was applied last; then keep it."""
        if self._state.get_state(key) == marker:
            log.info("the avatar is up to date", extra={"target": target})
            return
        if await self._edit(change, target=target, what="avatar"):
            self._state.set_state(key, marker)
            log.info("set the avatar", extra={"target": target})

    async def _sync_name(self) -> None:
        user = self._client.user
        if user is None:
            log.warning("the bot's user is not known yet; the username is left as it is")
            return
        try:
            async with asyncio.timeout(self._name_timeout_s):
                name = await self._muse_name()
        except (MuseError, TimeoutError) as exc:
            log.warning(
                "could not ask for the muse's name; the bot's username is left as it is",
                extra={"error": type(exc).__name__},
            )
            return
        if name is None:
            log.info("the muse has no name yet; the bot's username is left as it is")
            return
        wanted = bot_username(name)
        if user.name == wanted:
            log.info("the bot's username is up to date")
            return
        if await self._edit(lambda: user.edit(username=wanted), target="bot", what="username"):
            log.info("set the bot's username to the muse's name")

    async def _edit(self, change: Callable[[], Awaitable[Any]], *, target: str, what: str) -> bool:
        """Await ``change`` within the time limit. False (with a WARNING) if it failed."""
        fields: dict[str, Any] = {"target": target, "what": what}
        limit = asyncio.timeout(self._edit_timeout_s)
        try:
            async with limit:
                await change()
        except TimeoutError:
            if limit.expired():
                log.warning(
                    "discord held the profile change back too long (a rate limit?); "
                    "the next start tries again",
                    extra={**fields, "timeout_s": self._edit_timeout_s},
                )
            else:  # a time limit of discord.py or aiohttp, inside ours
                log.warning(
                    "could not change the profile", extra={**fields, "error": "TimeoutError"}
                )
        except discord.RateLimited as exc:
            log.warning(
                "discord rate limited the profile change; the next start tries again",
                extra={**fields, "retry_after_s": exc.retry_after},
            )
        except discord.HTTPException as exc:
            message = (
                "discord rate limited the profile change; the next start tries again"
                if exc.status == _RATE_LIMITED
                else "discord refused the profile change"
            )
            log.warning(message, extra={**fields, "status": exc.status, "code": exc.code})
        except DiscordError as exc:
            log.warning("could not change the profile", extra={**fields, "error": str(exc)})
        except (ValueError, *NETWORK_ERRORS) as exc:
            log.warning(
                "could not change the profile", extra={**fields, "error": type(exc).__name__}
            )
        else:
            return True
        return False
