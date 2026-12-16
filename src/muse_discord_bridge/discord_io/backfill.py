"""Startup backfill (issue #13): forum posts made while the bot was down.

Run it on the first ``on_ready``, before ``Bridge.start``: the posts it hands over go through
the same accept path as live ones (``Bridge.handle_message``), are held until start, and start
queues them with the last run's pending rows, oldest first.

Which threads: the forum's active threads (discord.py's cache, filled by ``on_ready``) and
those archived within the age bound. A post unarchives its thread, so a thread archived
before the bound holds nothing newer. Which posts: the newest ``max_messages`` after the last
one recorded for the thread, none older than ``max_age``. A thread the bridge has recorded
nothing for is read only if it began within ``max_age``.

A thread the run does not finish (time-out, give-up, stop) is handed to ``on_unread`` with the
cursor it was read from, to be kept for the next start (#48); one read in full goes to
``on_read``. The next start passes the kept cursor in, so a live post since cannot hide what was
missed.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import discord

from muse_discord_bridge.bridge import Backoff, DiscordError
from muse_discord_bridge.discord_io.access import AUTHOR_NOT_ALLOWED
from muse_discord_bridge.discord_io.bot import (
    AUTHOR_LEFT,
    NETWORK_ERRORS,
    BridgeBot,
    _discord_error,
)
from muse_discord_bridge.discord_io.models import ForumMessage, to_forum_message

log = logging.getLogger(__name__)

_AUTHOR_REASONS = frozenset({AUTHOR_NOT_ALLOWED, AUTHOR_LEFT})


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _began(thread: discord.Thread) -> datetime:
    """When a forum thread began: it has the ID of its first post."""
    return discord.utils.snowflake_time(thread.id)


def _current_thread(client: BridgeBot, thread: discord.Thread) -> discord.Thread:
    """A listing or fetch can be stale after a live post or lock update (#48, #82)."""
    live = client.get_channel(thread.id)
    return live if isinstance(live, discord.Thread) else thread


class _GaveUp(Exception):
    """Discord refused (``error.permanent``) or kept failing until the attempts ran out."""

    def __init__(self, error: DiscordError, attempt: int) -> None:
        super().__init__(str(error))
        self.error = error
        self.attempt = attempt


class _Stopping(Exception):
    """The app is stopping: leave the rest unread."""


@dataclass
class _Read:
    """One thread's posts to hand over, oldest first, and what was left out."""

    posts: list[ForumMessage] = field(default_factory=list)
    too_old: int = 0
    more_left: bool = False


class Backfill:
    """Reads the bridged forum's threads after the last post recorded for each.

    ``cursors`` maps a thread to the newest message recorded for it
    (``Store.backfill_cursors``: the newest recorded message, or the cursor kept for a thread
    an earlier run left unread). Take it before Discord starts: a post that arrives live
    before ``on_ready`` would otherwise move the cursor past the posts missed while down.
    ``on_unread`` gets the threads left unread (thread ID -> cursor, 0 for a thread with none)
    when the run ends; ``on_read`` each thread read in full.
    ``on_thread_update`` is the bot's: a closed (archived or locked) thread whose posts were
    handed over is reported closed after them. Transient Discord errors are retried with
    ``retry`` up to ``max_attempts`` times; setting ``stopping`` ends the work, waits included.
    """

    def __init__(
        self,
        client: BridgeBot,
        *,
        forum_channel_id: int,
        cursors: Mapping[int, int],
        on_forum_message: Callable[[ForumMessage], object],
        on_thread_update: Callable[..., object],
        on_unread: Callable[[Mapping[int, int]], object] | None = None,
        on_read: Callable[[int], object] | None = None,
        max_messages: int,
        max_age: timedelta,
        retry: Backoff,
        max_attempts: int,
        timeout_s: float,
        stopping: asyncio.Event | None = None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._client = client
        self._forum_channel_id = forum_channel_id
        self._cursors = dict(cursors)
        self._on_forum_message = on_forum_message
        self._on_thread_update = on_thread_update
        self._on_unread = on_unread
        self._on_read = on_read
        self._unread: dict[int, int] = {}  # thread -> cursor, until the thread is read
        self._max_messages = max_messages
        self._max_age = max_age
        self._retry = retry
        self._max_attempts = max_attempts
        self._timeout_s = timeout_s
        self._threads_left: int | None = None  # known once the threads are listed
        self._stopping = stopping or asyncio.Event()
        self._now = now
        # Authors looked up during this run (each lookup is a request without the members
        # intent); None for one who left the server.
        self._members: dict[int, Any] = {}

    async def run(self) -> None:
        """Hand over the posts missed while down, within ``timeout_s``. Never raises: a
        failure here must not keep the bridge from starting; it is logged instead.

        The bridge waits for this before it starts, so it is cut short after ``timeout_s``
        (rate limits and slow requests are waited out without bound otherwise). The posts
        handed over by then stay; a thread's posts are handed over together, never in part.
        """
        if self._max_messages == 0 or self._stopping.is_set():
            return
        try:
            async with asyncio.timeout(self._timeout_s):
                try:
                    await self._run()
                except _Stopping:
                    log.info("backfill stopped")
                except Exception:
                    log.exception("backfill broke")
        except TimeoutError:
            log.warning(
                "backfill took too long; the rest is left unread",
                extra={"timeout_s": self._timeout_s, "threads_left": self._threads_left},
            )
        finally:
            self._keep_unread()

    def _keep_unread(self) -> None:
        if not self._unread or self._on_unread is None:
            return
        try:
            self._on_unread(dict(self._unread))
        except Exception:
            log.exception("could not keep the unread threads for the next start")

    async def _run(self) -> None:
        cutoff = self._now() - self._max_age
        # Until the threads are listed, every known thread counts as unread (#48): a run that
        # ends early, while Discord is unhealthy, must keep all their cursors.
        self._unread = dict(self._cursors)
        forum: Any = self._client.get_channel(self._forum_channel_id)
        if forum is None:
            log.warning(
                "the forum channel is not visible; nothing read back",
                extra={"forum_channel_id": self._forum_channel_id},
            )
            return
        threads = {thread.id: thread for thread in forum.threads}
        try:
            archived = await self._retrying(lambda: self._archived(forum, cutoff), {})
        except _GaveUp as exc:
            log.warning(
                "could not list the archived threads",
                extra={"attempt": exc.attempt, "error": str(exc)},
            )
            archived = []
            listed = False
        else:
            listed = True
        for thread in archived:
            threads.setdefault(thread.id, thread)

        candidates = []
        old_threads = 0
        for thread in threads.values():
            if not self._cursors.get(thread.id) and _began(thread) < cutoff:
                # Unknown to the bridge (or kept with cursor 0: never read) and begun before
                # the cutoff (say, from before the bridge was set up): its tail alone would
                # lack context.
                old_threads += 1
            else:
                candidates.append(thread)

        if listed:
            self._unread = {t.id: self._cursors.get(t.id, 0) for t in candidates}
        else:
            # Known threads that were not listed may be archived ones: not read either.
            for thread in candidates:
                self._unread.setdefault(thread.id, 0)
        read = relayed = 0
        self._threads_left = len(candidates)
        for thread in candidates:
            if self._stopping.is_set():
                raise _Stopping
            fields = {"thread_id": thread.id}
            try:
                found = await self._retrying(lambda t=thread: self._read(t, cutoff), fields)
            except _GaveUp as exc:
                self._threads_left -= 1
                log.warning(
                    "could not read a thread back",
                    extra={**fields, "attempt": exc.attempt, "error": str(exc)},
                )
                if exc.error.permanent:
                    continue
                # Discord itself seems unreachable; the rest would wait out the same retries.
                log.warning("giving up the backfill", extra={"threads_left": self._threads_left})
                break
            # No await from here to the next thread: a time-out never splits a thread's posts.
            self._threads_left -= 1
            del self._unread[thread.id]
            if self._on_read is not None:
                self._on_read(thread.id)
            current = _current_thread(self._client, thread)
            handed = sum(
                1
                for post in found.posts
                if self._on_forum_message(replace(post, thread_locked=current.locked))
            )
            if handed and (current.archived or current.locked):
                # Taking a post makes the mapping active again (a live post unarchives its
                # thread); this one is still closed, so its side chat is not followed (#18).
                self._on_thread_update(thread.id, closed=True, locked=current.locked)
            log.info(
                "read a thread back",
                extra={
                    **fields,
                    "relayed": handed,
                    "too_old": found.too_old,
                    "more_left": found.more_left,
                },
            )
            read += 1
            relayed += handed
        log.info(
            "backfill finished",
            extra={"threads": read, "old_threads": old_threads, "relayed": relayed},
        )

    async def _archived(self, forum: Any, cutoff: datetime) -> list[discord.Thread]:
        """The forum's threads archived since ``cutoff`` (Discord lists the newest first)."""
        archived = []
        async for thread in forum.archived_threads(limit=None):
            if thread.archive_timestamp < cutoff:
                break
            archived.append(thread)
        return archived

    async def _read(self, thread: discord.Thread, cutoff: datetime) -> _Read:
        """The thread's newest posts after its cursor that pass the live checks."""
        cursor = self._cursors.get(thread.id)
        after = discord.Object(id=cursor) if cursor is not None else None
        # Newest first, one more than the limit to tell whether older posts were left unread.
        messages = [
            message
            async for message in thread.history(
                limit=self._max_messages + 1, after=after, oldest_first=False
            )
        ]
        found = _Read(more_left=len(messages) > self._max_messages)
        del messages[self._max_messages :]
        for message in reversed(messages):
            if message.created_at < cutoff:
                found.too_old += 1
                continue
            reason = await self._client.refusal(message, members=self._members)
            if reason is not None:
                # Filter skips (the bridge's own replies among them) are routine; a refused
                # author is worth seeing, as on_message logs it.
                level = logging.INFO if reason in _AUTHOR_REASONS else logging.DEBUG
                log.log(
                    level,
                    "not relaying a post read back",
                    extra={
                        "thread_id": thread.id,
                        "message_id": message.id,
                        "author_id": message.author.id,
                        "reason": reason,
                    },
                )
                continue
            found.posts.append(to_forum_message(message))
        return found

    async def _retrying[T](
        self, call: Callable[[], Awaitable[T]], fields: Mapping[str, object]
    ) -> T:
        """``call()``, again after transient Discord errors; :class:`_GaveUp` when it fails
        for good or the attempts run out."""
        return await _retry_discord(
            call,
            fields,
            retry=self._retry,
            max_attempts=self._max_attempts,
            stopping=self._stopping,
            what="read back",
        )


async def _retry_discord[T](
    call: Callable[[], Awaitable[T]],
    fields: Mapping[str, object],
    *,
    retry: Backoff,
    max_attempts: int,
    stopping: asyncio.Event,
    what: str,
) -> T:
    attempt = 0
    while True:
        attempt += 1
        try:
            return await call()
        except (discord.HTTPException, *NETWORK_ERRORS) as exc:
            cause = exc
            error = _discord_error(exc)
        if error.permanent or attempt >= max_attempts:
            raise _GaveUp(error, attempt) from cause
        delay = retry.delay(attempt)
        log.info(
            f"will {what} again",
            extra={**fields, "attempt": attempt, "delay_s": round(delay, 3)},
        )
        try:
            async with asyncio.timeout(delay):
                await stopping.wait()
        except TimeoutError:
            continue
        raise _Stopping


class ThreadStateSync:
    """Applies what happened to mapped threads while the bot was down (issue #38).

    ``thread_ids()`` lists active threads and those app activity could reopen. After ``on_ready``
    the forum's active threads are in discord.py's cache, so a listed thread that is not
    there is archived, locked or deleted: fetch it once. An archived or locked thread goes to
    ``on_thread_update(closed=True)``; Discord's 404 means deleted, to ``on_thread_delete``.
    Any other refusal (403, say) proves nothing, so that thread is left as it is. Like the
    backfill it never raises, is cut short after ``timeout_s`` and retries transient errors.
    """

    def __init__(
        self,
        client: BridgeBot,
        *,
        forum_channel_id: int,
        thread_ids: Callable[[], Iterable[int]],
        on_thread_update: Callable[..., object],
        on_thread_delete: Callable[[int], object],
        retry: Backoff,
        max_attempts: int,
        timeout_s: float,
        stopping: asyncio.Event | None = None,
    ) -> None:
        self._client = client
        self._forum_channel_id = forum_channel_id
        self._thread_ids = thread_ids
        self._on_thread_update = on_thread_update
        self._on_thread_delete = on_thread_delete
        self._retry = retry
        self._max_attempts = max_attempts
        self._timeout_s = timeout_s
        self._stopping = stopping or asyncio.Event()

    async def run(self) -> None:
        if self._stopping.is_set():
            return
        try:
            async with asyncio.timeout(self._timeout_s):
                try:
                    await self._run()
                except _Stopping:
                    log.info("thread state check stopped")
                except Exception:
                    log.exception("thread state check broke")
        except TimeoutError:
            log.warning(
                "the thread state check took too long; the rest is left as it was",
                extra={"timeout_s": self._timeout_s},
            )

    async def _run(self) -> None:
        closed = deleted = unknown = 0
        for thread_id in list(self._thread_ids()):
            if self._stopping.is_set():
                raise _Stopping
            channel = self._client.get_channel(thread_id)
            fields = {"thread_id": thread_id}
            if channel is None:
                try:
                    channel = await _retry_discord(
                        lambda i=thread_id: self._client.fetch_channel(i),
                        fields,
                        retry=self._retry,
                        max_attempts=self._max_attempts,
                        stopping=self._stopping,
                        what="check the thread",
                    )
                except _GaveUp as exc:
                    if isinstance(exc.__cause__, discord.NotFound):
                        deleted += 1
                        self._on_thread_delete(thread_id)
                        continue
                    log.warning(
                        "could not check a thread's state",
                        extra={**fields, "attempt": exc.attempt, "error": str(exc)},
                    )
                    unknown += 1
                    if exc.error.permanent:
                        continue
                    log.warning("giving up the thread state check")
                    break
            if not isinstance(channel, discord.Thread):
                continue
            if channel.parent_id != self._forum_channel_id:
                continue
            current = _current_thread(self._client, channel)
            if current.archived or current.locked:
                closed += 1
                self._on_thread_update(thread_id, closed=True, locked=current.locked)
        log.info(
            "thread state checked",
            extra={"closed": closed, "deleted": deleted, "unknown": unknown},
        )
