"""Renaming a Discord thread to the name Muse gave its side chat (#76, design 9.2).

Opt-in (``BRIDGE_SYNC_THREAD_TITLE=true``): it overwrites the title a person gave the thread.
The bridge reads each name from the side chat's ``sessions.updated`` events
(:func:`~muse_discord_bridge.muse.events.session_title`) and hands it to
:meth:`ThreadTitleSync.offer`, which never waits: the subscription reader is not held up.

Discord allows about 2 renames of a channel (a thread too) per 10 minutes, and Muse updates
the side chat on every message. So, per thread:

- a name that is the one applied last (kept as a hash in the store, across restarts) is
  dropped at once;
- renames are at least ``interval_s`` apart; until the next one is due only the newest name
  waits, the ones it replaced are never applied;
- each rename gets ``timeout_s`` (discord.py waits out a 429 itself, for minutes on a
  rename). A failure or a rename held back too long gives one WARNING and is tried again
  after the interval (at most ``max_attempts`` attempts in total per pending name);
  a refusal (403, 404, …) waits for a later event to offer the name again.

A person who renames the thread by hand keeps that name until Muse's name changes. Only
IDs are logged, never a name: names are what people and Muse wrote.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from muse_discord_bridge.store import text_sha256

log = logging.getLogger(__name__)

RENAME_INTERVAL_S = 600.0
RENAME_TIMEOUT_S = 30.0
RENAME_MAX_ATTEMPTS = 3


class RenamePort(Protocol):
    async def rename_thread(self, thread_id: int, name: str) -> None:
        """Rename the thread. An exception with ``permanent = True`` says that trying again
        would fail the same way."""


class TitleStore(Protocol):
    def applied_thread_title_sha256(self, thread_id: int) -> str | None: ...
    def record_applied_thread_title(self, thread_id: int, title: str) -> None: ...


@dataclass
class _Pending:
    title: str
    attempts: int = 0  # failed ones that may pass


class ThreadTitleSync:
    """Applies the newest name Muse gave each side chat to its thread, sparingly.

    ``thread_title(thread_id)`` is the thread's title as the bridge last saw it, or None when
    the thread must not be renamed (archived, locked, deleted, unknown, or the bridge is
    stopping); it is asked just before each rename. A first name that is already the
    thread's title is only recorded. ``clock`` and ``sleep`` are for tests.
    """

    def __init__(
        self,
        port: RenamePort,
        store: TitleStore,
        *,
        thread_title: Callable[[int], str | None],
        interval_s: float = RENAME_INTERVAL_S,
        timeout_s: float = RENAME_TIMEOUT_S,
        max_attempts: int = RENAME_MAX_ATTEMPTS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._port = port
        self._store = store
        self._thread_title = thread_title
        self._interval_s = interval_s
        self._timeout_s = timeout_s
        self._max_attempts = max_attempts
        self._clock = clock
        self._sleep = sleep
        self._pending: dict[int, _Pending] = {}  # thread -> the newest name not applied yet
        self._workers: dict[int, asyncio.Task[None]] = {}  # while a thread has a name pending
        self._not_before: dict[int, float] = {}  # thread -> when its next rename may start
        self._in_flight: set[int] = set()
        self._closed = False

    def offer(self, thread_id: int, title: str) -> None:
        """Muse's side chat of ``thread_id`` is named ``title`` (cleaned already). Never waits
        and never raises."""
        if self._closed:
            return
        try:
            pending = self._pending.get(thread_id)
            if pending is not None:
                if pending.title != title:
                    self._pending[thread_id] = _Pending(title)
                return  # its worker applies it in turn
            if text_sha256(title) == self._store.applied_thread_title_sha256(thread_id):
                return
            self._pending[thread_id] = _Pending(title)
            if thread_id not in self._workers:
                self._workers[thread_id] = asyncio.create_task(self._run(thread_id))
        except Exception:
            log.exception("could not take the side chat's name", extra={"thread_id": thread_id})

    def begin_close(self) -> list[asyncio.Task[None]]:
        """Stop taking names and drop those waiting. Give in-flight edits the same grace
        period as posts: Discord may already have applied the change, so keep its hash."""
        self._closed = True
        self._pending.clear()
        for thread_id, task in self._workers.items():
            if thread_id not in self._in_flight:
                task.cancel()
        return list(self._workers.values())

    async def close(self) -> None:
        """Wait for the last edits (each has its own timeout)."""
        await asyncio.gather(*self.begin_close(), return_exceptions=True)

    def prune(self) -> None:
        """Forget expired rename intervals even if the thread never gets another update."""
        now = self._clock()
        for thread_id, deadline in list(self._not_before.items()):
            if deadline <= now:
                del self._not_before[thread_id]

    async def _run(self, thread_id: int) -> None:
        """Apply the thread's pending name whenever its next rename is due, until none is left."""
        try:
            # No await between the last check and the exit: a later offer starts a new worker.
            while thread_id in self._pending:
                wait = self._not_before.get(thread_id, -math.inf) - self._clock()
                if wait > 0:
                    await self._sleep(wait)
                    continue
                pending = self._pending.pop(thread_id)
                self._in_flight.add(thread_id)
                try:
                    await self._apply(thread_id, pending)
                except Exception:
                    log.exception("renaming the thread broke", extra={"thread_id": thread_id})
                finally:
                    self._in_flight.discard(thread_id)
        finally:
            if self._workers.get(thread_id) is asyncio.current_task():
                del self._workers[thread_id]

    async def _apply(self, thread_id: int, pending: _Pending) -> None:
        title = pending.title
        applied = self._store.applied_thread_title_sha256(thread_id)
        if text_sha256(title) == applied:
            return  # changed back before its turn came
        current = self._thread_title(thread_id)
        if current is None:
            log.info("not renaming a closed thread", extra={"thread_id": thread_id})
            return
        if applied is None and current == title:
            self._store.record_applied_thread_title(thread_id, title)
            log.info("the thread already has the side chat's name", extra={"thread_id": thread_id})
            return
        self._not_before[thread_id] = self._clock() + self._interval_s
        pending.attempts += 1
        fields: dict[str, Any] = {"thread_id": thread_id, "attempt": pending.attempts}
        again = pending.attempts < self._max_attempts

        def retry_note() -> str:
            # Shutdown or a newer title may have arrived while Discord was answering.
            if self._closed:
                return "not retried during shutdown"
            if thread_id in self._pending:
                return "a newer update is waiting"
            return "tried again later" if again else "given up until the name comes again"

        limit = asyncio.timeout(self._timeout_s)
        try:
            async with limit:
                await self._port.rename_thread(thread_id, title)
        except TimeoutError:
            if limit.expired():
                log.warning(
                    f"discord held the thread rename back too long (a rate limit?); {retry_note()}",
                    extra={**fields, "timeout_s": self._timeout_s},
                )
            else:  # a time limit of discord.py or aiohttp, inside ours
                log.warning(
                    f"could not rename the thread; {retry_note()}",
                    extra={**fields, "error": "TimeoutError"},
                )
        except Exception as exc:
            if getattr(exc, "permanent", None) is not False:
                # Refused (or a bug): the same name would fail the same way.
                log.warning(
                    "could not rename the thread; not tried again until the name comes again",
                    extra={**fields, "error": str(exc) if hasattr(exc, "permanent") else repr(exc)},
                    exc_info=not hasattr(exc, "permanent"),
                )
                return
            log.warning(
                f"could not rename the thread; {retry_note()}", extra={**fields, "error": str(exc)}
            )
        else:
            self._store.record_applied_thread_title(thread_id, title)
            log.info("renamed the thread to the side chat's name", extra=fields)
            return
        if again and not self._closed and thread_id not in self._pending:
            self._pending[thread_id] = pending
