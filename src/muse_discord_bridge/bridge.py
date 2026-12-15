"""The bridge core: send queues, the subscription manager and reply posting (design 9, 10).

It knows Discord only through :class:`DiscordPort`, so tests drive it with fakes.
"""

from __future__ import annotations

import asyncio
import logging
import random as _random
from collections import deque
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import Protocol

from muse_discord_bridge.discord_io.formatting import format_for_muse, split_for_discord
from muse_discord_bridge.discord_io.models import ForumMessage
from muse_discord_bridge.muse.client import MuseClient, MuseError
from muse_discord_bridge.muse.events import AssistantReply, ReplyAssembler
from muse_discord_bridge.store import OutboundRecord, Store, ThreadMapping

log = logging.getLogger(__name__)


class DiscordPort(Protocol):
    """What the bridge needs from Discord."""

    async def fetch_message(self, thread_id: int, message_id: int) -> ForumMessage | None:
        """Read a message again; None when it (or its thread) no longer exists."""

    async def post(self, thread_id: int, content: str) -> int:
        """Post ``content`` to the thread with every mention disabled; the new message's ID."""

    async def add_reaction(self, thread_id: int, message_id: int, emoji: str) -> None:
        """React to a message in the thread."""


@dataclass(frozen=True)
class Backoff:
    """Exponential backoff from ``first_s`` up to ``max_s``; jitter takes off up to half."""

    first_s: float
    max_s: float

    def delay(self, attempt: int, *, random: Callable[[], float] = _random.random) -> float:
        """The pause after failure number ``attempt`` (1 for the first)."""
        ceiling = min(self.max_s, self.first_s * 2 ** max(attempt - 1, 0))
        return ceiling * (0.5 + 0.5 * random())


@dataclass(frozen=True)
class Timing:
    """Delays and limits; tests shrink them."""

    send_retry: Backoff = field(default_factory=lambda: Backoff(1.0, 30.0))
    resubscribe: Backoff = field(default_factory=lambda: Backoff(1.0, 60.0))
    post_retry: Backoff = field(default_factory=lambda: Backoff(1.0, 30.0))
    healthy_after_s: float = 60.0
    post_max_attempts: int = 5
    shutdown_grace_s: float = 10.0


class _SerialQueues:
    """One worker task per key; each runs its key's jobs in order, then exits when idle."""

    def __init__(self) -> None:
        self._jobs: dict[Hashable, deque[Callable[[], Awaitable[None]]]] = {}
        self.tasks: set[asyncio.Task[None]] = set()

    def submit(self, key: Hashable, job: Callable[[], Awaitable[None]]) -> None:
        jobs = self._jobs.get(key)
        if jobs is None:
            jobs = self._jobs[key] = deque()
            task = asyncio.create_task(self._run(key, jobs))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        jobs.append(job)

    async def _run(self, key: Hashable, jobs: deque[Callable[[], Awaitable[None]]]) -> None:
        try:
            while jobs:
                job = jobs.popleft()
                try:
                    await job()
                except Exception:
                    log.exception("a bridge job failed", extra={"key": str(key)})
        finally:
            # No await between the last check of ``jobs`` and this: a job submitted from
            # now on starts a new worker.
            del self._jobs[key]


class Bridge:
    def __init__(
        self,
        store: Store,
        muse: MuseClient,
        discord: DiscordPort,
        *,
        send_max_attempts: int = 5,
        timing: Timing | None = None,
    ) -> None:
        self._store = store
        self._muse = muse
        self._discord = discord
        self._send_max_attempts = send_max_attempts
        self._timing = timing or Timing()
        self._inbound = _SerialQueues()
        self._outbound = _SerialQueues()
        self._subscriptions: dict[str, asyncio.Task[None]] = {}

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        for task in self._subscriptions.values():
            task.cancel()
        tasks = [*self._subscriptions.values(), *self._inbound.tasks, *self._outbound.tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- Discord -> Muse ------------------------------------------------------------------

    def handle_message(self, msg: ForumMessage) -> bool:
        """Take a post from the bridged forum; False if it was seen before."""
        mapping = self._store.ensure_thread(
            thread_id=msg.thread_id,
            forum_channel_id=msg.forum_channel_id,
            guild_id=msg.guild_id,
            title=msg.thread_title,
        )
        if mapping.status != "active":
            # Discord unarchives a thread when someone posts in it.
            self._store.set_thread_status(msg.thread_id, "active")
        if not self._store.accept_inbound(msg.message_id, msg.thread_id):
            return False
        self._inbound.submit(msg.thread_id, lambda: self._deliver(msg))
        return True

    async def _deliver(self, msg: ForumMessage) -> None:
        mapping = self._store.get_thread(msg.thread_id)
        assert mapping is not None
        self._store.mark_inbound_sending(msg.message_id)
        ack = await self._muse.send(format_for_muse(msg), mapping.session_id)
        self._store.mark_inbound_sent(msg.message_id, ack.message_id)
        self._ensure_subscription(mapping)

    # --- Muse -> Discord ------------------------------------------------------------------

    def _ensure_subscription(self, mapping: ThreadMapping) -> None:
        task = self._subscriptions.get(mapping.session_id)
        if task is not None and not task.done():
            return
        self._subscriptions[mapping.session_id] = asyncio.create_task(
            self._follow(mapping.thread_id, mapping.session_id)
        )

    async def _follow(self, thread_id: int, session_id: str) -> None:
        """Keep one subscription to the side chat open, opening it again when it ends."""
        loop = asyncio.get_running_loop()
        failures = 0
        while True:
            opened_at: float | None = None
            try:
                async with self._muse.subscribe(session_id) as events:
                    opened_at = loop.time()
                    # Replies already relayed come again in a replay; the store drops them.
                    assembler = ReplyAssembler(session_id)
                    async for event in events:
                        for reply in assembler.feed(event):
                            self._accept_reply(thread_id, reply)
            except MuseError as exc:
                reason = str(exc)
            except Exception as exc:
                log.exception("muse subscription broke", extra={"session_id": session_id})
                reason = type(exc).__name__
            else:
                reason = "closed"
            if opened_at is not None and loop.time() - opened_at >= self._timing.healthy_after_s:
                failures = 0
            failures += 1
            delay = self._timing.resubscribe.delay(failures)
            log.info(
                "subscribing to the muse chat again",
                extra={
                    "session_id": session_id,
                    "attempt": failures,
                    "delay_s": round(delay, 3),
                    "reason": reason,
                },
            )
            await asyncio.sleep(delay)

    def _accept_reply(self, thread_id: int, reply: AssistantReply) -> None:
        record = self._store.accept_outbound(reply.message_id, reply.session_id, reply.text)
        if record is None:
            return
        self._outbound.submit(reply.session_id, lambda: self._post(thread_id, record))

    async def _post(self, thread_id: int, record: OutboundRecord) -> None:
        assert record.body is not None
        chunks = split_for_discord(record.body)
        for chunk in chunks[len(record.discord_message_ids) :]:
            message_id = await self._discord.post(thread_id, chunk)
            self._store.record_outbound_chunk(record.muse_message_id, message_id)
        self._store.mark_outbound_posted(record.muse_message_id)
