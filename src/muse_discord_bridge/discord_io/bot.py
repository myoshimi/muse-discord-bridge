"""The discord.py client: hands forum posts to the bridge, and the bridge's DiscordPort.

Everything that touches discord.py objects lives here and in ``filters`` / ``models``;
the bridge core sees only :class:`ForumMessage` and :class:`DiscordClientPort`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
import discord

from muse_discord_bridge.bridge import DiscordError, NewThread, Refused
from muse_discord_bridge.discord_io.access import AUTHOR_NOT_ALLOWED, AccessPolicy
from muse_discord_bridge.discord_io.filters import skip_reason
from muse_discord_bridge.discord_io.models import ForumMessage, to_forum_message

log = logging.getLogger(__name__)

# What a Discord request may raise besides discord.HTTPException: a network failure. Used
# by the other discord_io modules too. OSError includes TimeoutError.
NETWORK_ERRORS = (aiohttp.ClientError, OSError)

AUTHOR_LEFT = "author_left"
# The audit log's reason for renaming a thread to the side chat's name (#76).
RENAME_REASON = "muse-discord-bridge: BRIDGE_SYNC_THREAD_TITLE"
# ... and for making a thread for a side chat made in the Muse app (#78).
SYNC_REASON = "muse-discord-bridge: BRIDGE_SYNC_MUSE_SIDE_CHATS"
_RATE_LIMITED = 429


def _intents() -> discord.Intents:
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True
    intents.message_content = True  # privileged: enable it in the Developer Portal
    return intents


class BridgeBot(discord.Client):
    """Hands each post of the bridged forum to ``on_forum_message``.

    ``on_first_ready`` runs once, on the first ``on_ready`` (not on reconnects): the
    bridge's startup work needs Discord to be ready. Changes to the forum's threads go to
    ``on_thread_update`` (``closed``: archived or locked) and ``on_thread_delete``.
    """

    def __init__(
        self,
        *,
        forum_channel_id: int,
        policy: AccessPolicy,
        on_forum_message: Callable[[ForumMessage], object],
        on_first_ready: Callable[[], Awaitable[None]],
        on_thread_update: Callable[..., object],
        on_thread_delete: Callable[[int], object],
    ) -> None:
        super().__init__(intents=_intents(), allowed_mentions=discord.AllowedMentions.none())
        self._forum_channel_id = forum_channel_id
        self._policy = policy
        self._on_forum_message = on_forum_message
        self._on_first_ready = on_first_ready
        self._on_thread_update = on_thread_update
        self._on_thread_delete = on_thread_delete
        self._was_ready = False
        # is_ready() can remain true during a reconnect. The gateway may return with
        # RESUMED instead of READY, in which case the bridge must not start again.
        self.gateway_connected = False

    async def on_disconnect(self) -> None:
        self.gateway_connected = False

    async def on_resumed(self) -> None:
        self.gateway_connected = True

    async def on_ready(self) -> None:
        self.gateway_connected = True
        if self._was_ready:
            log.info("discord ready again")
            return
        self._was_ready = True
        log.info(
            "discord ready",
            extra={"user_id": self.user.id if self.user else None, "guilds": len(self.guilds)},
        )
        await self._on_first_ready()

    async def on_message(self, message: discord.Message) -> None:
        reason = self._skip_reason(message)
        if reason == "not_a_thread" and await self._resolve_thread(message):
            reason = self._skip_reason(message)
        if reason is None:
            reason = self._policy.denial_reason(message.author)
            if reason is not None:
                log.info(
                    "not relaying a post",
                    extra={
                        "message_id": message.id,
                        "author_id": message.author.id,
                        "reason": reason,
                    },
                )
                return
        if reason is not None:
            log.debug("not relaying a message", extra={"message_id": message.id, "reason": reason})
            return
        forum_message = to_forum_message(message)
        log.info(
            "forum post received",
            extra={
                "thread_id": forum_message.thread_id,
                "message_id": forum_message.message_id,
                "length": len(forum_message.content),
                "attachments": len(forum_message.attachments),
            },
        )
        self._on_forum_message(forum_message)

    # The raw events come whether or not the thread is cached (an archived one often is not).
    # The guilds intent carries them.

    async def on_raw_thread_update(self, payload: discord.RawThreadUpdateEvent) -> None:
        if payload.parent_id != self._forum_channel_id:
            return
        metadata = payload.data.get("thread_metadata") or {}
        # A partial update with no thread state is not evidence of an unlock.
        if "archived" not in metadata and "locked" not in metadata:
            return
        locked = bool(metadata.get("locked"))
        closed = bool(metadata.get("archived")) or locked
        log.info(
            "forum thread updated",
            extra={"thread_id": payload.thread_id, "closed": closed},
        )
        self._on_thread_update(payload.thread_id, closed=closed, locked=locked)

    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        if payload.parent_id != self._forum_channel_id:
            return
        log.info("forum thread deleted", extra={"thread_id": payload.thread_id})
        self._on_thread_delete(payload.thread_id)

    async def refusal(
        self, message: discord.Message, *, members: dict[int, Any] | None = None
    ) -> str | None:
        """Why a message read back through the REST API is not relayed, or None.

        The same checks as :meth:`on_message`. REST gives the author as a plain ``User``
        without roles, so when the author's roles decide, the member is looked up; one who
        left the server is refused. An author allowed by user ID (or everyone allowed) is not
        looked up, nor is anyone when no role is allowed. ``members`` keeps the lookups
        (``None`` for one who left) for the next call. Lookup errors other than 404 propagate.
        """
        reason = self._skip_reason(message)
        if reason is not None:
            return reason
        author_id = message.author.id
        if self._policy.allows_by_id(author_id):
            return None
        if not self._policy.role_ids:
            return AUTHOR_NOT_ALLOWED
        members = {} if members is None else members
        if author_id not in members:
            members[author_id] = await self._member(message.channel.guild, author_id)
        member = members[author_id]
        if member is None:
            return AUTHOR_LEFT
        return self._policy.denial_reason(member)

    @staticmethod
    async def _member(guild: discord.Guild, user_id: int) -> discord.Member | None:
        """The member, or None if they left the server."""
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except discord.NotFound:
            return None

    def _skip_reason(self, message: discord.Message) -> str | None:
        return skip_reason(
            message,
            forum_channel_id=self._forum_channel_id,
            bot_user_id=self.user.id if self.user else None,
        )

    async def _resolve_thread(self, message: discord.Message) -> bool:
        """Put the real thread on a message whose thread is not cached yet.

        A forum post's first message can arrive before the thread itself, and discord.py
        then gives it a ``PartialMessageable``. True if the channel turned out to be a thread.
        """
        channel = message.channel
        if not isinstance(channel, discord.PartialMessageable) or channel.guild_id is None:
            return False
        thread = self.get_channel(channel.id)
        if thread is None:
            try:
                thread = await self.fetch_channel(channel.id)
            except (discord.HTTPException, *NETWORK_ERRORS) as exc:
                log.warning(
                    "could not look up the channel of a message",
                    extra={"message_id": message.id, "channel_id": channel.id, "error": repr(exc)},
                )
                return False
        if not isinstance(thread, discord.Thread):
            return False
        message.channel = thread
        return True


class DiscordClientPort:
    """The bridge's :class:`~muse_discord_bridge.bridge.DiscordPort` over a BridgeBot.

    ``forum_channel_id`` is the forum :meth:`create_thread` makes threads in."""

    def __init__(self, client: BridgeBot, *, forum_channel_id: int | None = None) -> None:
        self._client = client
        self._forum_channel_id = forum_channel_id

    async def fetch_message(self, thread_id: int, message_id: int) -> ForumMessage | Refused | None:
        try:
            thread = await self._thread(thread_id)
            message = await thread.fetch_message(message_id)
        except discord.NotFound:
            return None
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        try:
            reason = await self._client.refusal(message)
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        if reason is not None:
            return Refused(reason=reason, author_id=message.author.id)
        return to_forum_message(message)

    async def post(
        self, thread_id: int, content: str, *, nonce: str, username: str | None = None
    ) -> int:
        # ``username`` is for webhooks: the bot always posts as itself.
        try:
            thread = await self._thread(thread_id)
            # With a nonce, discord.py asks Discord to enforce it (no duplicate on a retry).
            message = await thread.send(
                content, allowed_mentions=discord.AllowedMentions.none(), nonce=nonce
            )
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        return message.id

    async def add_reaction(self, thread_id: int, message_id: int, emoji: str) -> None:
        try:
            thread = await self._thread(thread_id)
            await thread.get_partial_message(message_id).add_reaction(emoji)
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc

    async def typing(self, thread_id: int) -> None:
        try:
            thread = await self._thread(thread_id)
            await thread.typing()  # one trigger; Discord shows it for about 10 s
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc

    async def read_attachment(self, url: str) -> bytes:
        # What discord.Attachment.read() does, from the URL kept in ForumMessage. It reads
        # the whole body: get_from_cdn has no size limit, and the session under it is private
        # to discord.py. A second aiohttp session would have to copy discord.py's proxy
        # settings and be closed with the bot. Only attachments that Discord says are at most
        # 2 MiB are read, and the size is checked again after reading (discord_io/images.py).
        try:
            return await self._client.http.get_from_cdn(url)
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc

    async def edit_message(self, thread_id: int, message_id: int, content: str) -> bool:
        try:
            thread = await self._thread(thread_id)
            await thread.get_partial_message(message_id).edit(
                content=content, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.NotFound:
            return False  # the message, or its whole thread, was deleted
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        return True

    async def delete_message(self, thread_id: int, message_id: int) -> None:
        try:
            thread = await self._thread(thread_id)
            await thread.get_partial_message(message_id).delete()
        except discord.NotFound:
            return  # already gone
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc

    async def rename_thread(self, thread_id: int, name: str) -> None:
        # Needs Manage Threads: forum threads are started by people, not the bot. Discord
        # allows about 2 renames per thread in 10 minutes; discord.py waits out a 429 itself
        # unless the wait is too long, and the caller puts a time limit on it (#76).
        try:
            thread = await self._thread(thread_id)
            if thread.archived or thread.locked:
                raise DiscordError("the thread is archived or locked", permanent=True)
            if thread.name == name:
                return  # a previous edit may have succeeded just as the bridge stopped
            await thread.edit(name=name, reason=RENAME_REASON)
        except discord.RateLimited as exc:
            raise DiscordError(
                f"discord rate limited the rename for {exc.retry_after:.0f} s", permanent=False
            ) from exc
        except discord.HTTPException as exc:
            if exc.status == _RATE_LIMITED:
                raise DiscordError("discord rate limited the rename", permanent=False) from exc
            raise _discord_error(exc) from exc
        except NETWORK_ERRORS as exc:
            raise _discord_error(exc) from exc

    async def create_thread(self, name: str, content: str) -> NewThread:
        # Needs Create Posts (Send Messages) in the forum. A forum that requires a tag refuses
        # a post without one (400).
        forum_id = self._forum_channel_id
        if forum_id is None:
            raise DiscordError("no forum channel to make threads in", permanent=True)
        try:
            forum = self._client.get_channel(forum_id)
            if forum is None:
                forum = await self._client.fetch_channel(forum_id)
            if not isinstance(forum, discord.ForumChannel):
                raise DiscordError(f"channel {forum_id} is not a forum", permanent=True)
            created = await forum.create_thread(
                name=name,
                content=content,
                allowed_mentions=discord.AllowedMentions.none(),
                reason=SYNC_REASON,
            )
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            raise _discord_error(exc) from exc
        thread = created.thread
        return NewThread(thread_id=thread.id, forum_channel_id=forum_id, guild_id=thread.guild.id)

    async def _thread(self, thread_id: int) -> discord.Thread:
        channel = self._client.get_channel(thread_id)
        if channel is None:
            channel = await self._client.fetch_channel(thread_id)
        if not isinstance(channel, discord.Thread):
            raise DiscordError(f"channel {thread_id} is not a thread", permanent=True)
        return channel


def _discord_error(exc: BaseException) -> DiscordError:
    """5xx and network errors may pass; any other HTTP error (403, 404, …) will not.

    discord.py already waits out rate limits (429) itself.
    """
    if isinstance(exc, discord.HTTPException):
        return DiscordError(
            f"discord answered HTTP {exc.status} ({type(exc).__name__})",
            permanent=not 500 <= exc.status <= 599,
        )
    return DiscordError(f"discord could not be reached: {exc!r}", permanent=False)
