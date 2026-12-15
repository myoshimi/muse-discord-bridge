"""Showing "typing…" in a Discord thread while Muse works on a reply (design 9.2).

Muse's status events say when it starts and stops working on a side chat. While it
works, the bridge triggers Discord's typing indicator in the thread. Nothing here reads
or logs message text.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from muse_discord_bridge.muse.events import event_name, event_session_id

log = logging.getLogger(__name__)

BUSY: Literal["busy"] = "busy"
IDLE: Literal["idle"] = "idle"

Activity = Literal["busy", "idle"]

# As upstream: the task statuses that end a task, and the activity codes that mean "not
# working". Any other code or status (including ones not known yet) counts as working.
_TERMINAL_TASK_STATUSES = frozenset(("completed", "failed", "errored", "cancelled", "canceled"))
_IDLE_ACTIVITY_CODES = frozenset(("", "online", "idle")) | _TERMINAL_TASK_STATUSES
_IDLE_TASK_STATUSES = frozenset(("", "idle")) | _TERMINAL_TASK_STATUSES
_STATUS_EVENTS = frozenset(("agent.status", "task.status"))
_STREAM_EVENTS = frozenset(("delta.message_start", "delta.text_append"))


def muse_activity(event: Any, session_id: str) -> Activity | None:
    """What a chat event says about Muse working on ``session_id``.

    :data:`BUSY` for an ``agent.status`` / ``task.status`` saying Muse is working and for an
    assistant reply being streamed; :data:`IDLE` for a status saying it stopped (idle, or a
    terminal task status); None for anything else, events of another chat included.
    """
    if not isinstance(event, dict) or event.get("type") != "event":
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict) or not _in_session(event, payload, session_id):
        return None
    name = event_name(event)
    if name in _STREAM_EVENTS:
        return BUSY if payload.get("role") in (None, "assistant") else None
    if name not in _STATUS_EVENTS:
        return None
    activity = payload.get("activity_code")
    if isinstance(activity, str):
        return IDLE if activity in _IDLE_ACTIVITY_CODES else BUSY
    task_status = payload.get("status")
    if isinstance(task_status, str):
        return IDLE if task_status in _IDLE_TASK_STATUSES else BUSY
    return None


def _in_session(event: dict, payload: dict, session_id: str) -> bool:
    if not (payload.get("session_id") or event.get("session_id")):
        return True  # Like upstream, an event that names no chat counts as this one.
    return event_session_id(event) == session_id


class TypingPort(Protocol):
    async def typing(self, thread_id: int) -> None:
        """Show "typing…" in the thread (Discord shows it for about 10 s).

        An exception with ``permanent = True`` says that trying again would fail the same way."""


@dataclass(eq=False)
class _Working:
    thread_id: int
    last_activity: float
    task: asyncio.Task[None] | None = field(default=None)


class TypingIndicator:
    """Keeps "typing…" up in a thread while Muse works on its side chat.

    Feed it every event of each subscription with :meth:`observe`; it never waits, so the
    subscription reader is never held up. Muse counts as working from a busy event (see
    :func:`muse_activity`) until an idle one, :meth:`stop` / :meth:`replied`, or
    ``idle_after_s`` without any busy event. While it works, a task per side chat
    triggers the indicator at once and then every ``refresh_s``.

    Typing only starts within ``start_within_s`` of :meth:`expect` (a post was sent to the
    side chat) or :meth:`replied` (Muse may go on working after a reply): a subscription
    opened at startup replays old statuses, which must not show typing. Busy events of a
    side chat already typing keep it going whenever they come.

    A failed trigger is logged at DEBUG and left to the next one. One that would fail the
    same way again (``permanent``) stops typing for that side chat until Muse is seen to
    stop working. ``clock`` and ``sleep`` are for tests.
    """

    def __init__(
        self,
        port: TypingPort,
        *,
        refresh_s: float = 8.0,
        idle_after_s: float = 120.0,
        start_within_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._port = port
        self._refresh_s = refresh_s
        self._idle_after_s = idle_after_s
        self._start_within_s = start_within_s
        self._clock = clock
        self._sleep = sleep
        self._working: dict[str, _Working] = {}
        self._refused: set[str] = set()  # side chats whose thread refused typing for good
        self._expected: dict[str, float] = {}  # side chat -> when Muse was last given work
        self._closed = False

    @property
    def active(self) -> frozenset[str]:
        """The side chats typing is shown for now."""
        return frozenset(self._working)

    def observe(self, thread_id: int, session_id: str, event: Any) -> None:
        """Read one event of ``session_id``'s subscription; its thread is ``thread_id``."""
        activity = muse_activity(event, session_id)
        if activity == IDLE:
            self._refused.discard(session_id)
            self._end(session_id, "muse_idle")
            return
        if activity != BUSY or self._closed or session_id in self._refused:
            return
        working = self._working.get(session_id)
        if working is not None:
            working.last_activity = self._clock()
            return
        expected_at = self._expected.get(session_id)
        if expected_at is None or self._clock() - expected_at > self._start_within_s:
            self._expected.pop(session_id, None)
            return
        working = self._working[session_id] = _Working(thread_id, self._clock())
        working.task = asyncio.create_task(self._run(session_id, working))
        log.debug("muse is working", extra={"thread_id": thread_id, "session_id": session_id})

    def expect(self, session_id: str) -> None:
        """Muse was given work on ``session_id``: typing may start for a while."""
        self._expected[session_id] = self._clock()

    def replied(self, session_id: str) -> None:
        """A reply of ``session_id`` became final: stop typing, but Muse may go on working."""
        self.stop(session_id)
        self.expect(session_id)

    def stop(self, session_id: str) -> None:
        """Stop typing for ``session_id`` until Muse is seen working again."""
        self._refused.discard(session_id)
        self._end(session_id, "stopped")

    async def close(self) -> None:
        """Stop typing everywhere and ignore later events."""
        self._closed = True
        tasks = [w.task for w in self._working.values() if w.task is not None]
        for session_id in list(self._working):
            self._end(session_id, "closed")
        await asyncio.gather(*tasks, return_exceptions=True)

    def _end(self, session_id: str, reason: str) -> None:
        working = self._working.pop(session_id, None)
        if working is None:
            return
        if working.task is not None:
            working.task.cancel()
        log.debug(
            "typing stopped",
            extra={"thread_id": working.thread_id, "session_id": session_id, "reason": reason},
        )

    async def _run(self, session_id: str, working: _Working) -> None:
        fields = {"thread_id": working.thread_id, "session_id": session_id}
        while True:
            quiet_for = self._clock() - working.last_activity
            if quiet_for >= self._idle_after_s:
                self._finish(session_id, working, "muse_quiet")
                return
            try:
                await self._port.typing(working.thread_id)
            except Exception as exc:
                log.debug("could not show typing", extra={**fields, "error": repr(exc)})
                if getattr(exc, "permanent", False) is True:
                    self._refused.add(session_id)
                    self._finish(session_id, working, "refused")
                    return
            await self._sleep(min(self._refresh_s, self._idle_after_s - quiet_for))

    def _finish(self, session_id: str, working: _Working, reason: str) -> None:
        """End typing from inside its own task (which then returns rather than being cancelled)."""
        if self._working.get(session_id) is working:
            working.task = None
            self._end(session_id, reason)
