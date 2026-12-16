"""Posting replies through a forum webhook, under the Muse's name (#19, design 9.2).

Opt-in (``BRIDGE_POST_VIA_WEBHOOK=true``). :class:`WebhookPort` is the bridge's
:class:`~muse_discord_bridge.bridge.DiscordPort`: it posts through one webhook the bot owns
on the forum channel. Only the methods in :data:`BOT_SAFE_METHODS` (reading, reacting,
typing, renaming or making a thread) go to the bot (``inner``); every other part of the port must be
written here, because the bot cannot edit or delete a webhook's messages. Edits and deletes
of replies the bot posted before webhooks were turned on (the webhook answers 10008) go to
the bot.

The bot needs **Manage Webhooks** on the forum channel to find or make the webhook.

Webhook posts are never relayed back to Muse: ``filters.skip_reason`` drops any message
with a ``webhook_id`` (design 10).

Discord's webhook API takes no ``nonce``, so Discord cannot drop a retried post. Instead,
when a post with a given nonce ended in an error, the next post with that nonce first reads
the thread's recent messages and returns the one this webhook already posted with the same
text, if any (not one this port already returned, and the name only when the post used a
name of its own). That covers a retry by the bridge in this run. Not covered: a post retried
after a restart, and discord.py's own retries inside one ``send`` (up to 5 tries on 5xx,
and on a reset connection on macOS and Windows), either of which can post a reply twice.

The webhook's token is a credential; nothing here logs the webhook object, its URL or the
reply text.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import discord

from muse_discord_bridge.bridge import DiscordError, DiscordPort, NewThread, Refused
from muse_discord_bridge.discord_io.bot import NETWORK_ERRORS, BridgeBot, _discord_error
from muse_discord_bridge.discord_io.models import ForumMessage
from muse_discord_bridge.muse.client import MuseError

log = logging.getLogger(__name__)

# Discord refuses webhook names that contain "discord", so not the project's name.
WEBHOOK_NAME = "muse-bridge"
FALLBACK_NAME = "Muse"
MAX_USERNAME = 80
# A bot's own username: 2 to 32 characters, without these (Discord's username rules).
MIN_BOT_USERNAME = 2
MAX_BOT_USERNAME = 32
_REFUSED_BOT_PARTS = ("```", "@", "#", ":")
UNKNOWN_WEBHOOK = 10015  # Discord's JSON error code
_REFUSED_PARTS = ("discord", "clyde")
_REFUSED_NAMES = frozenset({"everyone", "here"})
MANAGE_WEBHOOKS_HINT = "give the bot Manage Webhooks on the forum channel"
FORUM_HINT = "check DISCORD_FORUM_CHANNEL_ID and that the bot can view that channel"
# How a retry finds a post whose answer was lost: the thread's newest messages since a
# little before the first try (Discord's clock and ours may differ a little).
HISTORY_LIMIT = 15
CLOCK_SKEW = timedelta(seconds=2)
FORGET_FAILED_AFTER = timedelta(hours=1)
# Finding or making the webhook gets this long; a hanging REST call would otherwise hold
# up start-up until aiohttp's own timeout (300 s). A timeout is a passing failure.
WEBHOOK_TIMEOUT_S = 15.0
# How many of the message IDs this port returned it remembers, so that a retry does not take
# an earlier reply with the same text for the lost one.
RECENT_IDS = 64

# The parts of DiscordPort that are the same through the bot whether or not replies go
# through a webhook. Anything else is written here (a test checks every Protocol member).
BOT_SAFE_METHODS = frozenset(
    {"fetch_message", "add_reaction", "typing", "read_attachment", "rename_thread", "create_thread"}
)


class WebhookSetupError(DiscordError):
    """The webhook cannot be found or made, and trying again will not help; ``hint`` says
    what to change."""

    def __init__(self, reason: str, hint: str) -> None:
        super().__init__(f"{reason}: {hint}", permanent=True)
        self.hint = hint


class WebhookPermissionError(WebhookSetupError):
    """The bot may not list or make the forum channel's webhooks (no Manage Webhooks)."""

    def __init__(self) -> None:
        super().__init__("discord refused to manage the forum's webhooks", MANAGE_WEBHOOKS_HINT)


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


def bot_username(name: str | None) -> str:
    """The bot's username for the Muse's name (``BRIDGE_BOT_NAME_FROM_MUSE``, #65).

    The webhook's rules (:func:`webhook_username`) and a user's: the characters Discord
    refuses in usernames are dropped, and the rest cut to 32 characters. A name that leaves
    fewer than 2 is "Muse", as one the webhook refuses is.
    """
    name = name or ""
    for part in _REFUSED_BOT_PARTS:
        name = name.replace(part, "")
    name = webhook_username(name.strip()[:MAX_BOT_USERNAME])
    return name if len(name) >= MIN_BOT_USERNAME else FALLBACK_NAME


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
        wall_clock: Callable[[], datetime] = discord.utils.utcnow,
    ) -> None:
        self._client = client
        self._inner: Any = inner  # may lack the methods later issues add to DiscordPort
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
        self._wall_clock = wall_clock
        # nonce -> when its first post began, for posts that ended in an error
        self._failed: dict[str, datetime] = {}
        self._recent_ids: collections.deque[int] = collections.deque(maxlen=RECENT_IDS)
        self._avatar: bytes | None = None  # for a webhook made from now on (#65)

    async def prepare(self) -> None:
        """Find or make the webhook and ask for the Muse's name, before the first reply.

        Raises :class:`WebhookSetupError` when the forum cannot be seen or the bot lacks
        Manage Webhooks. Other failures are logged and left to the first post.
        """
        hook, _ = await self._webhook_and_username()
        if isinstance(hook, WebhookSetupError):
            raise hook
        if isinstance(hook, DiscordError):
            log.warning(
                "could not set up the reply webhook yet; the first reply tries again",
                extra={"error": str(hook)},
            )

    # --- the webhook's avatar (#65) ----------------------------------------------------
    # The avatar is set on the webhook itself, once per image, rather than sent with every
    # post as ``avatar_url``: an image in a local file has no URL to send.

    def use_avatar(self, data: bytes) -> None:
        """Make any webhook made from now on (a deleted one remade) with this avatar."""
        self._avatar = data

    async def webhook_id(self) -> int:
        """The webhook's ID, finding or making it. Raises :class:`DiscordError`."""
        return (await self._webhook()).id

    async def set_avatar(self, data: bytes) -> None:
        """Set the webhook's avatar. Discord's errors (``discord.HTTPException``, including a
        rate limit) go to the caller, except a deleted webhook: a :class:`DiscordError`, and
        the next call makes a new one."""
        hook = await self._webhook()
        try:
            await hook.edit(avatar=data, reason="muse-discord-bridge: BRIDGE_BOT_AVATAR")
        except discord.NotFound as exc:
            if exc.code == UNKNOWN_WEBHOOK:
                raise self._webhook_was_deleted() from exc
            raise

    # --- DiscordPort ----------------------------------------------------------------------

    async def fetch_message(self, thread_id: int, message_id: int) -> ForumMessage | Refused | None:
        return await self._inner.fetch_message(thread_id, message_id)

    async def add_reaction(self, thread_id: int, message_id: int, emoji: str) -> None:
        await self._inner.add_reaction(thread_id, message_id, emoji)

    async def typing(self, thread_id: int) -> None:
        await self._inner.typing(thread_id)

    async def read_attachment(self, url: str) -> bytes:
        return await self._inner.read_attachment(url)

    async def rename_thread(self, thread_id: int, name: str) -> None:
        # A webhook cannot rename a thread (#76).
        await self._inner.rename_thread(thread_id, name)

    async def create_thread(self, name: str, content: str) -> NewThread:
        # The bot makes threads for side chats made in the Muse app (#78): its first post is
        # then the bot's own, which is never relayed back.
        return await self._inner.create_thread(name, content)

    async def post(
        self, thread_id: int, content: str, *, nonce: str, username: str | None = None
    ) -> int:
        """Post as ``username`` when given (the Muse's name otherwise)."""
        hook, muse_username = await self._webhook_and_username()
        own_name = bool(username)
        username = webhook_username(username) if username else muse_username
        if isinstance(hook, BaseException):
            raise hook
        first_try = self._failed.get(nonce)
        if first_try is not None:
            posted = await self._already_posted(
                hook,
                thread_id,
                content,
                since=first_try,
                # Only a post under a name of its own is told apart by it: the Muse's name
                # is asked again every hour and may differ between the tries.
                username=username if own_name else None,
            )
            if posted is not None:
                del self._failed[nonce]
                self._recent_ids.append(posted)
                log.info(
                    "the reply was posted before; not posting it again",
                    extra={"thread_id": thread_id, "message_id": posted},
                )
                return posted
        started = self._wall_clock()
        try:
            message_id = await self._send(hook, thread_id, content, username)
        except BaseException:
            self._remember_failed(nonce, started)
            raise
        self._failed.pop(nonce, None)
        self._recent_ids.append(message_id)
        return message_id

    async def edit_message(self, thread_id: int, message_id: int, content: str) -> bool:
        """Edit a reply through the webhook. A message the webhook did not post (a reply the
        bot posted before webhooks were turned on) is edited through the bot, which also
        says whether it is gone."""
        hook = await self._webhook()
        try:
            await hook.edit_message(
                message_id,
                content=content,
                allowed_mentions=discord.AllowedMentions.none(),
                thread=discord.Object(id=thread_id),
            )
        except discord.NotFound as exc:
            if exc.code == UNKNOWN_WEBHOOK:
                raise self._webhook_was_deleted() from exc
            return await self._inner.edit_message(thread_id, message_id, content)
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        return True

    async def delete_message(self, thread_id: int, message_id: int) -> None:
        """Delete a reply through the webhook, or through the bot as in :meth:`edit_message`."""
        hook = await self._webhook()
        try:
            await hook.delete_message(message_id, thread=discord.Object(id=thread_id))
        except discord.NotFound as exc:
            if exc.code == UNKNOWN_WEBHOOK:
                raise self._webhook_was_deleted() from exc
            await self._inner.delete_message(thread_id, message_id)
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc

    def _webhook_was_deleted(self) -> DiscordError:
        """Someone deleted the webhook: forget it, so that the retry makes a new one."""
        self._hook = None
        log.warning("the reply webhook was deleted; making a new one")
        return DiscordError("the reply webhook was deleted", permanent=False)

    async def _send(self, hook: Any, thread_id: int, content: str, username: str) -> int:
        try:
            message = await hook.send(
                content,
                username=username,
                thread=discord.Object(id=thread_id),
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
        except discord.NotFound as exc:
            if exc.code == UNKNOWN_WEBHOOK:
                raise self._webhook_was_deleted() from exc
            raise _discord_error(exc) from exc
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        return message.id

    async def _webhook_and_username(self) -> tuple[Any, str]:
        """The webhook (or the DiscordError that stopped it) and the name, looked up at
        the same time: a slow name lookup must not hold up the webhook."""
        hook, username = await asyncio.gather(
            self._webhook(), self._username(), return_exceptions=True
        )
        if isinstance(username, BaseException):
            raise username
        if isinstance(hook, BaseException) and not isinstance(hook, DiscordError):
            raise hook
        return hook, username

    def _remember_failed(self, nonce: str, started: datetime) -> None:
        self._failed.setdefault(nonce, started)
        too_old = started - FORGET_FAILED_AFTER
        for old in [n for n, at in self._failed.items() if at < too_old]:
            del self._failed[old]  # the bridge gave up on those

    async def _already_posted(
        self, hook: Any, thread_id: int, content: str, *, since: datetime, username: str | None
    ) -> int | None:
        """The ID of a message ``hook`` posted to the thread with ``content`` since
        ``since``, or None. Messages this port already returned are not it. With a ``username``
        the author's name must match too. A failed lookup is None too: a duplicate beats a
        lost reply."""
        after = discord.Object(id=discord.utils.time_snowflake(since - CLOCK_SKEW))
        try:
            thread: Any = self._client.get_channel(thread_id)
            if thread is None:
                thread = await self._client.fetch_channel(thread_id)
            async for message in thread.history(limit=HISTORY_LIMIT, after=after):
                if (
                    message.webhook_id == hook.id
                    and message.content == content
                    and message.id not in self._recent_ids
                    # A person's message and a reply with the same text are not each other's.
                    and (username is None or getattr(message.author, "name", username) == username)
                ):
                    return message.id
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            log.warning(
                "could not check whether a retried reply was posted; posting it",
                extra={"thread_id": thread_id, "error": repr(_discord_error(exc))},
            )
        return None

    async def _webhook(self) -> Any:
        async with self._hook_lock:
            if self._hook is None:
                try:
                    async with asyncio.timeout(WEBHOOK_TIMEOUT_S):
                        self._hook = await self._find_or_make()
                except TimeoutError as exc:
                    raise DiscordError(
                        "finding the reply webhook timed out", permanent=False
                    ) from exc
            return self._hook

    async def _find_or_make(self) -> Any:
        bot_user = self._client.user
        bot_id = bot_user.id if bot_user else None
        forum: Any = self._client.get_channel(self._forum_channel_id)
        if forum is None:
            try:
                forum = await self._client.fetch_channel(self._forum_channel_id)
            except (discord.Forbidden, discord.NotFound) as exc:
                log.error(
                    "cannot see the forum channel to post replies through a webhook",
                    extra={"channel_id": self._forum_channel_id, "hint": FORUM_HINT},
                )
                raise WebhookSetupError("cannot see the forum channel", FORUM_HINT) from exc
            except (discord.HTTPException, *NETWORK_ERRORS) as exc:
                raise _discord_error(exc) from exc
        try:
            for hook in await forum.webhooks():
                if _is_ours(hook, bot_id):
                    return hook
            hook = await forum.create_webhook(
                name=WEBHOOK_NAME,
                avatar=self._avatar,
                reason="muse-discord-bridge posts the Muse's replies",
            )
        except discord.Forbidden as exc:
            log.error(
                "discord refused to manage the forum's webhooks",
                extra={"channel_id": self._forum_channel_id, "hint": MANAGE_WEBHOOKS_HINT},
            )
            raise WebhookPermissionError() from exc
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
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
