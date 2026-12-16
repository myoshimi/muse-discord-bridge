"""The bridge core: send queues, the subscription manager and reply posting (design 9, 10).

It knows Discord only through :class:`DiscordPort`, so tests drive it with fakes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random as _random
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Protocol, TextIO

from muse_discord_bridge.discord_io.formatting import (
    format_for_muse,
    format_muse_user_message,
    is_bridge_send,
    split_for_discord,
)
from muse_discord_bridge.discord_io.images import load_image
from muse_discord_bridge.discord_io.models import ForumMessage
from muse_discord_bridge.muse.client import (
    ImagePayload,
    MuseError,
    MuseNotSent,
    MuseRejected,
    MuseSendUnknown,
    MuseSubscriptionError,
    SendAck,
)
from muse_discord_bridge.muse.events import (
    AssistantCorrection,
    AssistantReply,
    ReplyAssembler,
    SideChatUpdate,
    UserMessage,
    comparable_text,
    session_title,
    side_chat_update,
)
from muse_discord_bridge.side_chat_sync import (
    DEFAULT_SIDE_CHAT_MARKER,
    has_marker,
    starter_message,
    thread_name,
)
from muse_discord_bridge.store import (
    USER_MESSAGE_KEY_PREFIX,
    InboundRecord,
    OutboundRecord,
    ThreadMapping,
    text_sha256,
)
from muse_discord_bridge.thread_title import (
    RENAME_INTERVAL_S,
    RENAME_TIMEOUT_S,
    ThreadTitleSync,
)
from muse_discord_bridge.typing_indicator import TypingIndicator

log = logging.getLogger(__name__)

WARNING_EMOJI = "\N{WARNING SIGN}\N{VARIATION SELECTOR-16}"


class DiscordError(Exception):
    """A Discord request failed. ``permanent``: trying again would fail the same way
    (403, 404 and other 4xx); otherwise (5xx, network) it may work later."""

    def __init__(self, reason: str, *, permanent: bool) -> None:
        super().__init__(reason)
        self.permanent = permanent


@dataclass(frozen=True)
class Refused:
    """A post read again from Discord that must not be relayed: it fails the checks a live
    post goes through (``reason`` is a log token such as ``author_not_allowed``)."""

    reason: str
    author_id: int


@dataclass(frozen=True)
class NewThread:
    """A thread :meth:`DiscordPort.create_thread` made in the bridged forum."""

    thread_id: int
    forum_channel_id: int
    guild_id: int


class DiscordPort(Protocol):
    """What the bridge needs from Discord."""

    async def fetch_message(self, thread_id: int, message_id: int) -> ForumMessage | Refused | None:
        """Read a message again; None when it (or its thread) no longer exists.

        It must pass the same checks as a live post (filters and the author allowlist);
        :class:`Refused` says it does not.

        Raises :class:`DiscordError` when Discord cannot be asked."""

    async def post(
        self, thread_id: int, content: str, *, nonce: str, username: str | None = None
    ) -> int:
        """Post ``content`` to the thread with every mention disabled; the new message's ID.

        ``username`` names who the post is from when the port can choose (a webhook); the
        bot's own port ignores it. None: the usual name (the Muse's).

        ``nonce`` is enforced by Discord: a second post with the same nonce shortly after the
        first is not created again, so a retry after a lost answer does not post twice.

        Raises :class:`DiscordError` when the post failed."""

    async def add_reaction(self, thread_id: int, message_id: int, emoji: str) -> None:
        """React to a message in the thread."""

    async def typing(self, thread_id: int) -> None:
        """Show "typing…" in the thread once (Discord shows it for about 10 s).

        Raises :class:`DiscordError` when it failed."""

    async def read_attachment(self, url: str) -> bytes:
        """Download an attachment by its URL (they expire: use one read recently).

        Raises :class:`DiscordError` when the download failed."""

    async def edit_message(self, thread_id: int, message_id: int, content: str) -> bool:
        """Replace the content of a message the bot posted, with every mention disabled.

        False when the message (or its thread) no longer exists, as when a moderator deleted it.

        Raises :class:`DiscordError` when the edit failed."""

    async def delete_message(self, thread_id: int, message_id: int) -> None:
        """Delete a message the bot posted; one that no longer exists counts as deleted.

        Raises :class:`DiscordError` when the delete failed."""

    async def rename_thread(self, thread_id: int, name: str) -> None:
        """Rename the thread (#76). A rate limit (429) is a :class:`DiscordError` that may
        pass; the caller limits how long the call may take.

        Raises :class:`DiscordError` when the rename failed."""

    async def create_thread(self, name: str, content: str) -> NewThread:
        """Start a thread named ``name`` in the bridged forum, with ``content`` as its first
        post and every mention disabled (#78). The bot makes it, so its first post is never
        relayed back. Discord takes no nonce for it: a retry after a lost answer may make a
        second thread.

        Raises :class:`DiscordError` when it failed."""


class MusePort(Protocol):
    """What the bridge needs from Muse: the ``MuseClient`` members it calls (``send`` and
    ``subscribe``; ``muse_name`` is not among them)."""

    async def send(
        self, message: str, session_id: str | None = None, *, image: ImagePayload | None = None
    ) -> SendAck:
        """Post to the side chat ``session_id``.

        Raises :class:`MuseNotSent` (safe to retry), :class:`MuseRejected` (don't retry) or
        :class:`MuseSendUnknown` (may have been delivered; don't resend)."""

    def subscribe(
        self, session_id: str | None = None
    ) -> AbstractAsyncContextManager[AsyncIterator[dict[str, Any]]]:
        """Follow the side chat: ``async with`` it, then ``async for`` each chat event.

        Entering and iterating raise :class:`MuseSubscriptionError`. Opening replays no
        earlier reply or message, only a snapshot of the chat's state (#64)."""


class StorePort(Protocol):
    """What the bridge needs from its state store: exactly the :class:`Store` methods it
    calls, and synchronous (the SQLite ones return at once). The rules of each method are
    documented on :class:`Store`."""

    def ensure_thread(
        self, *, thread_id: int, forum_channel_id: int, guild_id: int, title: str
    ) -> ThreadMapping: ...
    def adopt_session(
        self, *, thread_id: int, forum_channel_id: int, guild_id: int, title: str, session_id: str
    ) -> ThreadMapping: ...
    def mark_thread_deleted(self, thread_id: int) -> None: ...
    def unsync_thread(self, thread_id: int) -> None: ...
    def resync_thread(self, thread_id: int) -> None: ...
    def get_thread(self, thread_id: int) -> ThreadMapping | None: ...
    def get_thread_by_session(self, session_id: str) -> ThreadMapping | None: ...
    def subscribable_threads(
        self, *, idle_after: timedelta | None = None, with_synced: bool = False
    ) -> list[ThreadMapping]: ...
    def is_subscribable(
        self, thread_id: int, *, idle_after: timedelta | None = None, with_synced: bool = False
    ) -> bool: ...
    def has_sent_inbound(self, thread_id: int) -> bool: ...
    def is_own_muse_message(self, session_id: str, muse_message_id: str) -> bool: ...
    def has_unidentified_send(self, session_id: str, *, within: timedelta = ...) -> bool: ...
    def set_thread_status(self, thread_id: int, status: str) -> None: ...
    def accept_inbound(self, message_id: int, thread_id: int) -> bool: ...
    def mark_inbound_sending(self, message_id: int) -> int: ...
    def mark_inbound_sent(self, message_id: int, muse_message_id: str | None) -> None: ...
    def mark_inbound_retry(self, message_id: int, error: str) -> None: ...
    def mark_inbound_failed(self, message_id: int, error: str) -> None: ...
    def mark_inbound_unknown(self, message_id: int, error: str) -> None: ...
    def recover_interrupted(self) -> list[InboundRecord]: ...
    def claim_missing_replies(self, *, within: timedelta) -> list[InboundRecord]: ...
    def pending_inbound(self) -> list[InboundRecord]: ...
    def accept_outbound(
        self, muse_message_id: str, session_id: str, body: str, *, user: bool = False
    ) -> OutboundRecord | None: ...
    def find_outbound(
        self, message_id: str, session_id: str, *, user: bool = False
    ) -> OutboundRecord | None: ...
    def record_outbound_chunk(self, muse_message_id: str, discord_message_id: int) -> None: ...
    def mark_outbound_posted(
        self, muse_message_id: str, discord_message_ids: list[int] | None = None
    ) -> None: ...
    def record_outbound_edit(
        self, muse_message_id: str, discord_message_ids: list[int], digest: str | None
    ) -> None: ...
    def mark_outbound_retry(self, muse_message_id: str, error: str) -> int: ...
    def mark_outbound_failed(self, muse_message_id: str, error: str) -> None: ...
    def pending_outbound(self) -> list[OutboundRecord]: ...
    def applied_thread_title_sha256(self, thread_id: int) -> str | None: ...
    def record_applied_thread_title(self, thread_id: int, title: str) -> None: ...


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
    # A side chat that may not exist (its sends all ended "unknown") is given up after the
    # service refused to open it this many times, unless it opened once in this process.
    subscribe_give_up_after: int = 5
    # ...and only once this long has passed since the first of those refusals: the service
    # answers an upstream outage the same way, and one lasts longer than a few backoffs.
    subscribe_give_up_min_s: float = 600.0
    post_max_attempts: int = 5
    shutdown_grace_s: float = 10.0
    # On stop, how long to wait for the replies still expected before closing the
    # subscriptions (#64): the service never replays a reply written while none is open.
    # 0: do not wait.
    reply_wait_on_stop_s: float = 60.0
    # ...and only for sends acknowledged this recently: Muse may never answer one, or its reply
    # may have come before the acknowledgement, and later stops must not each wait for it.
    reply_wait_window_s: float = 600.0
    # How often to look for subscriptions that went idle (see Bridge's subscription_idle).
    idle_check_s: float = 600.0
    # Renames of one thread to its side chat's name are this far apart at least (#76): Discord
    # allows about 2 per 10 minutes. Each gets the time limit below (a 429 is waited out).
    title_rename_interval_s: float = RENAME_INTERVAL_S
    title_rename_timeout_s: float = RENAME_TIMEOUT_S
    # A side chat made in the Muse app whose thread could not be made is tried again on its
    # first update after this long (#78), rather than on each of its messages.
    side_chat_retry_s: float = 60.0
    # Making such a thread gets this long; one cut off may have been made all the same, so it
    # counts as a failure that is not tried again before side_chat_retry_s.
    side_chat_create_timeout_s: float = 30.0


SENT_TEXTS_KEPT = 64
"""How many of the latest texts sent to a side chat are kept to recognise their echoes."""

USER_MESSAGE_USERNAME = "Muse アプリ"
"""Who a message typed in the Muse app is posted as through a webhook: not the Muse."""

MISSING_REPLY_WINDOW = timedelta(hours=24)
"""Startup marks a post whose reply may have been lost while the bridge was down only if it
was acknowledged within this (#64): an older one has had its answer, or none, long ago."""


def chunk_nonce(muse_message_id: str, index: int) -> str:
    """The Discord nonce of chunk ``index`` of a reply: the same on every try (25 chars max)."""
    return hashlib.blake2b(f"{muse_message_id}:{index}".encode(), digest_size=12).hexdigest()


class _SerialQueues:
    """One worker task per key; each runs its key's jobs in order, then exits when idle."""

    def __init__(
        self, stopping: asyncio.Event, *, on_exit: Callable[[], None] | None = None
    ) -> None:
        self._stopping = stopping  # once set, workers finish their current job and exit
        self._on_exit = on_exit  # called as each worker ends
        self._jobs: dict[Hashable, deque[Callable[[], Awaitable[None]]]] = {}
        self.tasks: set[asyncio.Task[None]] = set()

    @property
    def busy(self) -> bool:
        """Whether some worker has a job left; false already in the last worker's ``on_exit``."""
        return bool(self._jobs)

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
            while jobs and not self._stopping.is_set():
                job = jobs.popleft()
                try:
                    await job()
                except Exception:
                    log.exception("a bridge job failed", extra={"key": str(key)})
        finally:
            # No await between the last check of ``jobs`` and this: a job submitted from
            # now on starts a new worker.
            del self._jobs[key]
            if self._on_exit is not None:
                self._on_exit()


class Bridge:
    def __init__(
        self,
        store: StorePort,
        muse: MusePort,
        discord: DiscordPort,
        *,
        send_max_attempts: int = 5,
        record_events_path: Path | None = None,
        subscription_idle: timedelta | None = None,
        edit_corrections: bool = False,
        relay_muse_user_messages: bool = False,
        sync_thread_title: bool = False,
        sync_muse_side_chats: bool = False,
        side_chat_marker: str = DEFAULT_SIDE_CHAT_MARKER,
        timing: Timing | None = None,
        typing_indicator: TypingIndicator | None = None,
    ) -> None:
        """``subscription_idle``: close the subscription of a thread with no post or reply
        for this long (None: never); the next post in the thread opens it again.

        ``edit_corrections``: edit the Discord messages of a reply Muse corrected later
        (#16). Off by default until design 13 item 9 is checked on a real device.

        ``relay_muse_user_messages``: post what a person typed in the side chat from the
        Muse app to the thread (#17). Off by default until design 13 item 11 is checked.

        ``sync_thread_title``: rename each thread to the name Muse gave its side chat (#76),
        sparingly (see :class:`~muse_discord_bridge.thread_title.ThreadTitleSync`). Off by
        default: it overwrites the title people gave the thread.

        ``sync_muse_side_chats``: make a thread for each side chat made in the Muse app whose
        name holds ``side_chat_marker`` (any case), and relay it both ways (#78). Off by
        default: it shows conversations of the Muse app in Discord."""
        self._store = store
        self._muse = muse
        self._discord = discord
        self._send_max_attempts = send_max_attempts
        self._timing = timing or Timing()
        self._idle_after = subscription_idle
        self._edit_corrections = edit_corrections
        self._relay_user_messages = relay_muse_user_messages
        # What was sent to each side chat lately (comparable_text): the echo of a send is
        # also told by its text, should its message id not match the acknowledged one.
        self._unidentified_noted: set[str] = set()  # sessions already told about at INFO
        self._sent_texts: dict[str, deque[str]] = {}
        self._idle_watch: asyncio.Task[None] | None = None
        # Set first by stop(): no new posts, no new sends; replies are still taken and posted
        # while it waits for those still expected. _stopping follows once the wait is over.
        self._draining = False
        # Per side chat, when each send of this process still without its reply was
        # acknowledged (loop time, oldest first; one reply ends the oldest) (#64), and the
        # sends running now (their reply is expected too once they go through).
        self._awaiting: dict[str, deque[float]] = {}
        self._sends_in_flight = 0
        self._awaiting_changed = asyncio.Event()
        self._reply_wait_cut = False  # cut_reply_wait_short() was called
        self._stopping = asyncio.Event()
        self._inbound = _SerialQueues(self._stopping)
        # Stop's wait for replies also waits for the posting of those taken (#64).
        self._outbound = _SerialQueues(self._stopping, on_exit=self._awaiting_changed.set)
        self._subscriptions: dict[str, asyncio.Task[None]] = {}
        self._ever_subscribed: set[str] = set()  # sessions whose subscription opened once
        self._closing: set[asyncio.Task[None]] = set()  # cancelled, not finished yet
        self._locked: set[int] = set()  # a moderator post does not lift a lock
        self._deleted: set[int] = set()  # threads deleted on Discord while running
        self._record_events_path = record_events_path
        self._record_file: TextIO | None = None
        self._started = False
        # Posts taken before start(): recorded as pending, sent once start() recovered the
        # last run's rows (discord.py delivers messages before on_ready).
        self._held: dict[int, ForumMessage] = {}
        # "typing…" in a thread while Muse works on its side chat (#15).
        self._typing = typing_indicator or TypingIndicator(discord)
        # The thread's title follows the side chat's name (#76).
        self._sync_thread_title = sync_thread_title
        self._titles = ThreadTitleSync(
            discord,
            store,
            thread_title=self._renamable_title,
            interval_s=self._timing.title_rename_interval_s,
            timeout_s=self._timing.title_rename_timeout_s,
        )
        # Side chats made in the Muse app (#78): the main chat's subscription shows them.
        self._sync_side_chats = sync_muse_side_chats
        self._marker = side_chat_marker
        self._main_chat: asyncio.Task[None] | None = None
        self._adopting: set[str] = set()  # side chats whose thread is being made
        self._adoptions: set[asyncio.Task[None]] = set()
        self._adopt_failed_at: dict[str, float] = {}  # loop time of the last failure
        # Whether each synced (or being synced) side chat's latest known name holds the marker,
        # from either subscription: nothing of it is posted once it does not (#83 review).
        self._marked: dict[str, bool] = {}

    async def start(self) -> None:
        """Pick up what the last run left (design 10). Runs once; later calls do nothing.

        Call it once Discord is ready: re-reading posts and posting replies need it.
        """
        if self._started or self._draining:
            return
        self._started = True
        recovered = self._store.recover_interrupted()
        for record in recovered:
            log.warning(
                "a send was interrupted by the last stop; it may or may not have gone",
                extra={
                    "thread_id": record.thread_id,
                    "message_id": record.message_id,
                    "state": "unknown",
                },
            )
            self._inbound.submit(
                record.thread_id, partial(self._warn, record.thread_id, record.message_id)
            )
        # Before any subscription opens: a reply taken from now on is not one the last run lost.
        missing = self._store.claim_missing_replies(within=MISSING_REPLY_WINDOW)
        for record in missing:
            log.warning(
                "a reply may have been lost while the bridge was down",
                extra={
                    "thread_id": record.thread_id,
                    "message_id": record.message_id,
                    "muse_message_id": record.muse_message_id,
                },
            )
            self._inbound.submit(
                record.thread_id, partial(self._warn, record.thread_id, record.message_id)
            )
        # Oldest first, the last run's rows and the posts held since this run began alike.
        pending = self._store.pending_inbound()
        for record in pending:
            held = self._held.pop(record.message_id, None)
            job = (
                partial(self._deliver, held)
                if held is not None
                else partial(self._deliver_again, record.thread_id, record.message_id)
            )
            self._inbound.submit(record.thread_id, job)
        self._held.clear()
        subscribable = self._store.subscribable_threads(
            idle_after=self._idle_after, with_synced=self._sync_side_chats
        )
        for mapping in subscribable:
            self._ensure_subscription(mapping.thread_id)
        if self._idle_after is not None or self._sync_thread_title:
            self._idle_watch = asyncio.create_task(self._maintain_threads())
        if self._sync_side_chats:
            self._main_chat = asyncio.create_task(self._follow_main_chat())
        outbound = self._store.pending_outbound()
        for record in outbound:
            mapping = self._store.get_thread_by_session(record.session_id)
            assert mapping is not None  # the foreign key guarantees it
            self._outbound.submit(record.session_id, partial(self._post, mapping.thread_id, record))
        log.info(
            "bridge started",
            extra={
                "interrupted": len(recovered),
                "missing_replies": len(missing),
                "pending_inbound": len(pending),
                "subscriptions": len(subscribable),
                "pending_outbound": len(outbound),
            },
        )

    async def stop(self, *, wait_for_replies: bool = True) -> None:
        """Stop taking posts, wait for the replies still expected, close the subscriptions,
        and let sends and posts in flight finish within ``shutdown_grace_s`` before
        cancelling them.

        The service never replays a reply written while no subscription is open (#64), so
        while some send of this process acknowledged within ``reply_wait_window_s`` has no
        reply yet (one reply for each send), or a send is running, the subscriptions stay open
        for up to ``reply_wait_on_stop_s``. Replies taken meanwhile are posted; no new post is
        taken, read again or sent. ``wait_for_replies=False`` (the Discord client has ended,
        so nothing could be posted) and :meth:`cut_reply_wait_short` skip the wait.

        Queued work stays ``pending`` in the store and is picked up by the next start. A send
        cancelled mid-flight stays ``sending``; the next start turns it into ``unknown``.
        """
        self._draining = True
        renames = self._titles.begin_close()
        if wait_for_replies:
            await self._wait_for_replies()
        self._stopping.set()
        subscriptions = [*self._subscriptions.values(), *self._closing]
        if self._idle_watch is not None:
            subscriptions.append(self._idle_watch)
        if self._main_chat is not None:
            subscriptions.append(self._main_chat)
        for task in subscriptions:
            task.cancel()
        await asyncio.gather(*subscriptions, return_exceptions=True)
        await self._typing.close()
        # A thread being made is waited for too: cut off, it could be made with no mapping,
        # and the next run would make a second one.
        workers = [*self._inbound.tasks, *self._outbound.tasks, *self._adoptions, *renames]
        if workers:
            _, unfinished = await asyncio.wait(workers, timeout=self._timing.shutdown_grace_s)
            if unfinished:
                log.warning(
                    "cancelling sends, posts and renames still running at shutdown",
                    extra={"tasks": len(unfinished)},
                )
                for task in unfinished:
                    task.cancel()
                await asyncio.gather(*unfinished, return_exceptions=True)
        if self._record_file is not None:
            self._record_file.close()
            self._record_file = None
        log.info("bridge stopped")

    async def _wait_for_replies(self) -> None:
        """Wait until no reply is expected, no send runs and the replies taken are posted, for
        ``reply_wait_on_stop_s`` at most."""
        wait_s = self._timing.reply_wait_on_stop_s
        # Sends acknowledged longer ago are not waited for (nor those acknowledged during
        # the wait, should it outlast the window: the cut-off is taken once).
        for session_id in list(self._awaiting):
            self._forget_old_acks(session_id)
        if wait_s <= 0 or self._reply_wait_cut or not (self._awaiting or self._sends_in_flight):
            return
        log.info(
            "waiting for muse replies before stopping",
            extra={
                "sessions": len(self._awaiting),
                "replies": sum(len(acks) for acks in self._awaiting.values()),
                "sends": self._sends_in_flight,
                "timeout_s": wait_s,
            },
        )
        try:
            async with asyncio.timeout(wait_s):
                while not self._reply_wait_cut and (
                    self._awaiting or self._sends_in_flight or self._outbound.busy
                ):
                    # Nothing changes between the check and the clear: no await in between.
                    self._awaiting_changed.clear()
                    await self._awaiting_changed.wait()
        except TimeoutError:
            pass
        if self._reply_wait_cut or self._awaiting or self._sends_in_flight:
            # They are lost: the next start marks their posts with the warning reaction.
            log.warning(
                "stopping without the muse replies still expected",
                extra={
                    "sessions": len(self._awaiting),
                    "replies": sum(len(acks) for acks in self._awaiting.values()),
                    "sends": self._sends_in_flight,
                    "cut_short": self._reply_wait_cut,
                },
            )

    def cut_reply_wait_short(self) -> None:
        """End stop's wait for replies now (a second SIGTERM / Ctrl-C), or skip it if not
        begun yet."""
        self._reply_wait_cut = True
        self._awaiting_changed.set()

    def _expect_reply(self, session_id: str) -> None:
        """A send to the side chat was acknowledged: one more reply is due."""
        self._awaiting.setdefault(session_id, deque()).append(asyncio.get_running_loop().time())
        self._forget_old_acks(session_id)
        self._awaiting_changed.set()

    def _forget_old_acks(self, session_id: str) -> None:
        acks = self._awaiting.get(session_id)
        if acks is None:
            return
        cutoff = asyncio.get_running_loop().time() - self._timing.reply_wait_window_s
        while acks and acks[0] < cutoff:
            acks.popleft()
        if not acks:
            del self._awaiting[session_id]

    def _reply_came(self, session_id: str) -> None:
        """A reply was finalised in the side chat: the oldest send still waiting has it."""
        acks = self._awaiting.get(session_id)
        if acks:
            acks.popleft()
            if not acks:
                del self._awaiting[session_id]
        self._awaiting_changed.set()

    def _no_reply_expected(self, session_id: str) -> None:
        """No reply can be taken from the side chat any more (its subscription is gone)."""
        self._awaiting.pop(session_id, None)
        self._awaiting_changed.set()

    # --- Discord -> Muse ------------------------------------------------------------------

    def handle_message(self, msg: ForumMessage) -> bool:
        """Take a post from the bridged forum; False if it was seen before or the bridge is
        stopping (a post that is not recorded is not relayed later either).

        Before :meth:`start` the post is only recorded; start sends it in turn.
        """
        if self._draining:
            return False
        mapping = self._store.ensure_thread(
            thread_id=msg.thread_id,
            forum_channel_id=msg.forum_channel_id,
            guild_id=msg.guild_id,
            title=msg.thread_title,
        )
        if msg.thread_locked:
            # As for posts read back from closed threads, send but do not follow (#82).
            self.handle_thread_update(msg.thread_id, closed=True, locked=True)
        if self._unsynced_reason(mapping) is not None:
            return self._refuse_unsynced(msg, mapping)
        if mapping.status != "active" and msg.thread_id not in self._locked:
            # Discord unarchives a thread when someone posts in it.
            self._store.set_thread_status(msg.thread_id, "active")
        if not self._store.accept_inbound(msg.message_id, msg.thread_id):
            return False
        if not self._started:
            self._held[msg.message_id] = msg
            return True
        self._inbound.submit(msg.thread_id, partial(self._deliver, msg))
        return True

    def _unsynced_reason(self, mapping: ThreadMapping) -> str | None:
        """Why nothing of the thread may reach its side chat now, or None: it is a synced side
        chat made in the Muse app (#78) and syncing is off, or it is no longer synced."""
        if not mapping.synced:
            return None
        if not self._sync_side_chats:
            return "turned_off"
        if mapping.unsynced_at is not None:
            return "unsynced"
        return None

    def _refuse_unsynced(self, msg: ForumMessage, mapping: ThreadMapping) -> bool:
        """A post in the thread of a side chat not synced now (#78): recorded as failed and
        marked with ⚠️, never sent. Syncing the side chat again is done in the Muse app."""
        if not self._store.accept_inbound(msg.message_id, msg.thread_id):
            return False
        self._fail_unsynced(msg.thread_id, msg.message_id, self._unsynced_reason(mapping))
        self._inbound.submit(msg.thread_id, partial(self._warn, msg.thread_id, msg.message_id))
        return True

    def _fail_unsynced(self, thread_id: int, message_id: int, reason: str | None) -> None:
        self._store.mark_inbound_failed(message_id, f"its side chat is not synced ({reason})")
        log.info(
            "not relaying a post: its side chat is not synced",
            extra={
                "thread_id": thread_id,
                "message_id": message_id,
                "reason": reason,
                "state": "failed",
            },
        )

    async def _deliver_again(self, thread_id: int, message_id: int) -> None:
        """Send a post left pending by the last run; its text is read from Discord again."""
        if self._draining:
            return  # stopping: still pending, read again after the restart
        mapping = self._store.get_thread(thread_id)
        if mapping is not None and (reason := self._unsynced_reason(mapping)) is not None:
            self._fail_unsynced(thread_id, message_id, reason)
            await self._warn(thread_id, message_id)
            return
        fields = {"thread_id": thread_id, "message_id": message_id}
        attempt = 0
        while True:
            attempt += 1
            try:
                msg = await self._discord.fetch_message(thread_id, message_id)
            except DiscordError as exc:
                if not exc.permanent and attempt < self._send_max_attempts:
                    delay = self._timing.send_retry.delay(attempt)
                    log.info(
                        "will read a pending post again",
                        extra={**fields, "attempt": attempt, "delay_s": round(delay, 3)},
                    )
                    if not await self._pause(delay):
                        return  # stopping: still pending
                    continue
                self._store.mark_inbound_failed(message_id, f"reading it again failed: {exc}")
                log.warning(
                    "could not read a pending post again",
                    extra={**fields, "attempt": attempt, "state": "failed"},
                )
                await self._warn(thread_id, message_id)
                return
            break
        if msg is None:
            self._store.mark_inbound_failed(message_id, "deleted before it was sent")
            log.info("a pending post was deleted", extra={**fields, "state": "failed"})
            return
        if isinstance(msg, Refused):
            self._store.mark_inbound_failed(message_id, f"not relayed: {msg.reason}")
            log.info(
                "not relaying a pending post",
                extra={
                    **fields,
                    "author_id": msg.author_id,
                    "reason": msg.reason,
                    "state": "failed",
                },
            )
            return
        await self._deliver(msg)

    async def _deliver(self, msg: ForumMessage) -> None:
        """Send one post to its side chat, following the retry table of design 10."""
        mapping = self._store.get_thread(msg.thread_id)
        assert mapping is not None
        if self._draining:
            return  # stopping: still pending; nothing is downloaded for a send that cannot start
        if (reason := self._unsynced_reason(mapping)) is not None:
            self._fail_unsynced(msg.thread_id, msg.message_id, reason)
            await self._warn(msg.thread_id, msg.message_id)
            return
        text = format_for_muse(msg)
        # Downloaded now, as attachment URLs expire; before "sending", so that a download
        # cut short by a stop leaves the row pending. A failed download sends text only.
        image = await load_image(msg, self._discord.read_attachment)
        fields = {
            "thread_id": msg.thread_id,
            "message_id": msg.message_id,
            "session_id": mapping.session_id,
            "length": len(text),
        }
        if self._relay_user_messages or mapping.synced:
            sent = self._sent_texts.setdefault(mapping.session_id, deque(maxlen=SENT_TEXTS_KEPT))
            sent.append(comparable_text(text))
        while True:
            if msg.thread_id in self._deleted:
                # Its replies could not be posted anywhere, and nobody is left to warn.
                self._store.mark_inbound_failed(msg.message_id, "the thread was deleted")
                log.info(
                    "not sending a post: its thread was deleted",
                    extra={**fields, "state": "failed"},
                )
                return
            if self._draining:
                # Stopping: a send begun now could be cut off and taken for "unknown", and its
                # reply would come after the subscriptions close. The row is pending (as is a
                # retry's), and the next start reads the post again and sends it.
                return
            attempt = self._store.mark_inbound_sending(msg.message_id)
            # From here until the outcome is recorded the row says "sending". Anything other
            # than a MuseError (a bug, or cancellation at shutdown) leaves it there, and the
            # next start turns it into "unknown": the send may have gone out.
            try:
                ack = await self._send(text, mapping.session_id, image)
            except MuseNotSent as exc:
                if attempt >= self._send_max_attempts:
                    self._store.mark_inbound_failed(msg.message_id, str(exc))
                    log.warning(
                        "giving up sending to muse",
                        extra={**fields, "attempt": attempt, "state": "failed"},
                    )
                    await self._warn(msg.thread_id, msg.message_id)
                    return
                self._store.mark_inbound_retry(msg.message_id, str(exc))
                delay = self._timing.send_retry.delay(attempt)
                log.info(
                    "will send to muse again",
                    extra={**fields, "attempt": attempt, "delay_s": round(delay, 3)},
                )
                if not await self._pause(delay):
                    return  # stopping: the row is pending and is sent after the restart
                continue
            except MuseRejected as exc:
                if image is not None:
                    # Refused means not sent: the text alone cannot post the message twice.
                    log.warning(
                        "muse refused the message with its image; sending it without",
                        extra={**fields, "attempt": attempt, "reason": str(exc)},
                    )
                    self._store.mark_inbound_retry(msg.message_id, str(exc))
                    image = None
                    continue
                self._store.mark_inbound_failed(msg.message_id, str(exc))
                log.warning(
                    "muse refused the message",
                    extra={**fields, "attempt": attempt, "state": "failed"},
                )
                await self._warn(msg.thread_id, msg.message_id)
                return
            except MuseSendUnknown as exc:
                self._store.mark_inbound_unknown(msg.message_id, str(exc))
                log.warning(
                    "the send to muse may or may not have gone",
                    extra={**fields, "attempt": attempt, "state": "unknown"},
                )
                # The side chat may exist now, so follow it like a sent one.
                self._typing.expect(mapping.session_id)
                if self._ensure_subscription(msg.thread_id):
                    self._expect_reply(mapping.session_id)
                await self._warn(msg.thread_id, msg.message_id)
                return
            self._store.mark_inbound_sent(msg.message_id, ack.message_id)
            log.info(
                "relayed to muse",
                extra={
                    **fields,
                    "attempt": attempt,
                    "state": "sent",
                    "muse_message_id": ack.message_id,
                },
            )
            self._typing.expect(mapping.session_id)
            if self._ensure_subscription(msg.thread_id):
                self._expect_reply(mapping.session_id)
            return

    async def _send(self, text: str, session_id: str, image: ImagePayload | None) -> SendAck:
        """``muse.send``, counted in ``_sends_in_flight`` while it runs (stop waits for it)."""
        self._sends_in_flight += 1
        try:
            return await self._muse.send(text, session_id, image=image)
        finally:
            self._sends_in_flight -= 1
            # Wakes the stop's wait; by then the caller has recorded whether a reply is due.
            self._awaiting_changed.set()

    async def _warn(self, thread_id: int, message_id: int) -> None:
        """Mark the original post with ⚠️ so its author sees it did not go (best effort)."""
        try:
            await self._discord.add_reaction(thread_id, message_id, WARNING_EMOJI)
        except Exception as exc:
            log.warning(
                "could not add the warning reaction",
                extra={"thread_id": thread_id, "message_id": message_id, "error": repr(exc)},
            )

    async def _pause(self, seconds: float) -> bool:
        """Sleep, but wake up when the bridge stops. False if it is stopping."""
        if self._stopping.is_set():
            return False
        try:
            async with asyncio.timeout(seconds):
                await self._stopping.wait()
        except TimeoutError:
            return True
        return False

    # --- thread lifecycle -----------------------------------------------------------------

    def handle_thread_update(self, thread_id: int, *, closed: bool, locked: bool = False) -> None:
        """A thread of the bridged forum changed; ``closed``: it is archived or locked.

        A closed thread's mapping becomes ``archived`` and its subscription is closed (replies
        already taken are still posted). One opened again becomes ``active`` and is followed
        again if its side chat may exist. Threads never bridged are ignored.
        """
        mapping = self._store.get_thread(thread_id)
        if mapping is None:
            return
        fields = {"thread_id": thread_id, "session_id": mapping.session_id}
        if locked:
            self._locked.add(thread_id)
        else:
            self._locked.discard(thread_id)
        if closed or locked:
            if mapping.status != "archived":
                self._store.set_thread_status(thread_id, "archived")
                log.info("thread archived", extra={**fields, "state": "archived"})
            self._close_subscription(mapping.session_id, "archived")
            return
        if mapping.status == "active":
            return  # renamed, or another change that does not concern the bridge
        if mapping.unsynced_at is not None:
            return  # a side chat no longer synced is synced again only from the Muse app (#78)
        self._store.set_thread_status(thread_id, "active")
        log.info("thread unarchived", extra={**fields, "state": "active"})
        # Before start() nothing is followed yet: start() subscribes every subscribable thread,
        # and a subscription opened earlier would take replies start() posts again.
        if self._started and self._store.is_subscribable(
            thread_id, idle_after=self._idle_after, with_synced=self._sync_side_chats
        ):
            self._ensure_subscription(thread_id)

    def handle_thread_delete(self, thread_id: int) -> None:
        """A thread of the bridged forum was deleted: archive its mapping, close its
        subscription, and fail its replies still to be posted instead of trying them."""
        mapping = self._store.get_thread(thread_id)
        if mapping is None:
            return
        self._locked.discard(thread_id)
        self._deleted.add(thread_id)
        if mapping.deleted_at is None:
            # Recorded, so that a synced side chat's thread is never taken up again (#78).
            self._store.mark_thread_deleted(thread_id)
        log.info(
            "thread deleted",
            extra={"thread_id": thread_id, "session_id": mapping.session_id, "state": "archived"},
        )
        self._close_subscription(mapping.session_id, "deleted")

    def _renamable_title(self, thread_id: int) -> str | None:
        """The thread's title as last seen, or None when it must not be renamed (#76): it is
        archived, locked, deleted or unknown, or the bridge is stopping."""
        if self._draining or thread_id in self._deleted:
            return None
        mapping = self._store.get_thread(thread_id)
        if mapping is None or mapping.status != "active":
            return None
        return mapping.title

    # --- Muse -> Discord ------------------------------------------------------------------

    def _ensure_subscription(self, thread_id: int) -> bool:
        """Follow the thread's side chat unless it is followed already or not ``active``.

        Whether it is followed now (False: stopping, or the thread is closed or unknown)."""
        if self._stopping.is_set():
            return False
        mapping = self._store.get_thread(thread_id)
        if mapping is None or mapping.status != "active" or self._unsynced_reason(mapping):
            return False
        task = self._subscriptions.get(mapping.session_id)
        if task is not None and not task.done():
            return True
        self._subscriptions[mapping.session_id] = asyncio.create_task(
            self._follow(mapping.thread_id, mapping.session_id, synced=mapping.synced)
        )
        return True

    def _close_subscription(self, session_id: str, reason: str) -> None:
        """Cancel the side chat's subscription. Replies it took are posted all the same."""
        task = self._subscriptions.pop(session_id, None)
        # No reply can be taken from it any more: stop does not wait for one.
        self._no_reply_expected(session_id)
        if task is None or task.done():
            return
        task.cancel()
        # stop() waits for it too.
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        log.info(
            "closing the muse subscription", extra={"session_id": session_id, "reason": reason}
        )

    async def _maintain_threads(self) -> None:
        """Periodically forget elapsed rename intervals and optionally close idle subscriptions.

        A reply the Muse sends on its own later into such a side chat is lost: the service
        replays nothing when the next post opens the subscription again (#64). Hence off by
        default.
        """
        while await self._pause(self._timing.idle_check_s):
            self._titles.prune()
            if self._idle_after is None:
                continue
            try:
                live = self._store.subscribable_threads(
                    idle_after=self._idle_after, with_synced=self._sync_side_chats
                )
            except Exception:
                log.exception("looking for idle subscriptions failed")
                continue
            keep = {mapping.session_id for mapping in live}
            for session_id, task in list(self._subscriptions.items()):
                # A side chat whose thread is being made has no mapping yet (#78).
                if not task.done() and session_id not in keep and session_id not in self._adopting:
                    self._close_subscription(session_id, "idle")

    async def _follow(
        self,
        thread_id: int | None,
        session_id: str,
        *,
        synced: bool = False,
        thread_ready: asyncio.Future[int] | None = None,
    ) -> None:
        """Keep one subscription to the side chat open, opening it again when it ends.

        ``synced``: a side chat made in the Muse app (#78); what a person types in it is
        posted whatever ``relay_muse_user_messages`` says. ``thread_id`` None: its thread is
        being made, and ``thread_ready`` gives it. The subscription opens first and its events
        wait (unread, in the socket) for the thread, so that a reply that comes at once is not
        lost; when the thread cannot be made, the subscription is closed."""
        loop = asyncio.get_running_loop()
        failures = 0
        refusals = 0  # since it last opened; outages do not count
        first_refused_at: float | None = None
        while True:
            opened_at: float | None = None
            refused = False
            try:
                async with self._muse.subscribe(session_id) as events:
                    opened_at = loop.time()
                    if thread_id is None:
                        assert thread_ready is not None
                        thread_id = await thread_ready
                    # The store drops a reply relayed already, should one come again.
                    assembler = ReplyAssembler(
                        session_id, relay_user_messages=self._relay_user_messages or synced
                    )
                    async for event in events:
                        self._record(session_id, event)
                        if synced and not self._synced_event(thread_id, session_id, event):
                            break  # no longer synced: nothing more of it is posted
                        self._typing.observe(thread_id, session_id, event)
                        if self._sync_thread_title and not synced:
                            title = session_title(event, session_id)
                            if title is not None:
                                self._titles.offer(thread_id, title)  # never waits
                        for reply in assembler.feed(event):
                            if isinstance(reply, UserMessage):
                                self._accept_user_message(thread_id, reply)
                                continue
                            if isinstance(reply, AssistantReply):
                                # A new reply ends the turn; a correction of an old one does not.
                                self._typing.replied(session_id)
                                self._reply_came(session_id)
                            self._accept_reply(thread_id, reply)
            except MuseError as exc:
                reason = str(exc)
                refused = isinstance(exc, MuseSubscriptionError) and exc.refused
            except Exception as exc:
                log.exception("muse subscription broke", extra={"session_id": session_id})
                reason = type(exc).__name__
            else:
                reason = "closed"
            finally:
                # Once closed, a newer subscription may follow the side chat (the thread was
                # unarchived); typing is its business then.
                if self._subscriptions.get(session_id) in (None, asyncio.current_task()):
                    self._typing.stop(session_id)
            if synced and self._marked.get(session_id) is False:
                return  # no longer synced (#78); syncing it again opens a new subscription
            if opened_at is None:
                if refused:
                    refusals += 1
                    if first_refused_at is None:
                        first_refused_at = loop.time()
                if (
                    refused
                    and thread_id is not None
                    and self._may_not_exist(thread_id, session_id, refusals)
                    and loop.time() - first_refused_at >= self._timing.subscribe_give_up_min_s
                ):
                    log.warning(
                        "giving up subscribing to a muse chat that may not exist",
                        extra={
                            "thread_id": thread_id,
                            "session_id": session_id,
                            "attempt": refusals,
                            "reason": reason,
                        },
                    )
                    self._no_reply_expected(session_id)
                    return  # the next send to it starts it again
            else:
                refusals = 0
                first_refused_at = None
                self._ever_subscribed.add(session_id)
                if loop.time() - opened_at >= self._timing.healthy_after_s:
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
            if not await self._pause(delay):
                return

    # --- side chats made in the Muse app (#78) ---------------------------------------------

    async def _follow_main_chat(self) -> None:
        """Keep a subscription to the main chat open to see the other side chats: it gets a
        ``sessions.updated`` for each side chat that gets a message. Its own messages are not
        read. Reading never waits for Discord."""
        loop = asyncio.get_running_loop()
        failures = 0
        while True:
            opened_at: float | None = None
            try:
                async with self._muse.subscribe(None) as events:
                    opened_at = loop.time()
                    async for event in events:
                        update = side_chat_update(event)
                        if update is None:
                            continue
                        try:
                            self._side_chat_seen(update)
                        except Exception:
                            log.exception(
                                "taking a side chat update broke",
                                extra={"session_id": update.session_id},
                            )
            except MuseError as exc:
                reason = str(exc)
            except Exception as exc:
                log.exception("the muse main chat subscription broke")
                reason = type(exc).__name__
            else:
                reason = "closed"
            if opened_at is not None and loop.time() - opened_at >= self._timing.healthy_after_s:
                failures = 0
            failures += 1
            delay = self._timing.resubscribe.delay(failures)
            log.info(
                "subscribing to the muse main chat again",
                extra={"attempt": failures, "delay_s": round(delay, 3), "reason": reason},
            )
            if not await self._pause(delay):
                return

    def _side_chat_seen(self, update: SideChatUpdate) -> None:
        """A side chat changed: sync it if it is marked, stop syncing it if it is no longer.

        Called for the updates of the main chat's subscription and of the synced side chat's
        own (either may be read first). Only side chats made in the Muse app are concerned; a
        thread started in Discord keeps its own rules (9.4) whatever its side chat's name says.
        """
        if not self._started:
            return
        session_id = update.session_id
        wanted = not update.archived and has_marker(update.name, self._marker)
        mapping = self._store.get_thread_by_session(session_id)
        if mapping is None:
            if session_id in self._adopting:
                self._marked[session_id] = wanted  # applied once the thread is mapped
            elif wanted and not self._draining:
                self._adopt(update)
            return
        if not mapping.synced:
            return
        self._marked[session_id] = wanted
        if wanted:
            if not self._draining:
                self._resync(mapping)
        elif mapping.unsynced_at is None:
            self._unsync(mapping, "archived" if update.archived else "unmarked")

    def _synced_event(self, thread_id: int, session_id: str, event: dict[str, Any]) -> bool:
        """Take a synced side chat's own update (its name may have lost the marker) before
        anything of the event is used; whether the side chat is still synced (#83 review).

        With ``BRIDGE_SYNC_THREAD_TITLE``, the thread follows the name only while it holds
        the marker, and without it."""
        update = side_chat_update(event)
        if update is not None and update.session_id == session_id:
            self._side_chat_seen(update)
            if self._sync_thread_title and self._marked.get(session_id):
                self._titles.offer(thread_id, thread_name(update.name, self._marker))
        return self._marked.get(session_id) is not False

    def _unsync(self, mapping: ThreadMapping, reason: str) -> None:
        """Stop syncing the side chat: archive its mapping, close its subscription."""
        self._store.unsync_thread(mapping.thread_id)
        log.info(
            "stopped syncing a side chat",
            extra={
                "thread_id": mapping.thread_id,
                "session_id": mapping.session_id,
                "reason": reason,
                "state": "archived",
            },
        )
        self._close_subscription(mapping.session_id, "unsynced")

    def _resync(self, mapping: ThreadMapping) -> None:
        """A marked side chat with a thread already: follow it (again), unless its thread was
        deleted or locked. An archive alone can be lifted by a post."""
        if mapping.thread_id in self._locked:
            return
        if mapping.deleted_at is not None or mapping.thread_id in self._deleted:
            return
        if mapping.status != "active":
            self._store.resync_thread(mapping.thread_id)
            log.info(
                "syncing a side chat again",
                extra={
                    "thread_id": mapping.thread_id,
                    "session_id": mapping.session_id,
                    "state": "active",
                },
            )
        # Also opens a subscription that went idle or was given up.
        self._ensure_subscription(mapping.thread_id)

    def _adopt(self, update: SideChatUpdate) -> None:
        """Start following a newly marked side chat and making its thread; never waits."""
        session_id = update.session_id
        if session_id in self._adopting or self._stopping.is_set():
            return  # its thread is being made already
        loop = asyncio.get_running_loop()
        now = loop.time()
        for failed, at in list(self._adopt_failed_at.items()):
            if now - at >= self._timing.side_chat_retry_s:
                del self._adopt_failed_at[failed]  # its wait is over
        if session_id in self._adopt_failed_at:
            return
        running = self._subscriptions.get(session_id)
        if running is not None and not running.done():
            return
        self._adopting.add(session_id)
        self._marked[session_id] = True
        log.info("found a side chat to sync", extra={"session_id": session_id})
        # Subscribed before the thread exists: the reply to the message that showed the side
        # chat may come within a second (13 item 17).
        thread_ready: asyncio.Future[int] = loop.create_future()
        self._subscriptions[session_id] = asyncio.create_task(
            self._follow(None, session_id, synced=True, thread_ready=thread_ready)
        )
        task = asyncio.create_task(self._make_synced_thread(update, thread_ready))
        self._adoptions.add(task)
        task.add_done_callback(self._adoptions.discard)

    async def _make_synced_thread(
        self, update: SideChatUpdate, thread_ready: asyncio.Future[int]
    ) -> None:
        """Make the side chat's thread and map it; on failure, close its subscription.

        Not retried here: Discord takes no nonce for a new thread, so a retry after a lost
        answer would make a second one. A later update tries again after
        ``side_chat_retry_s``."""
        session_id = update.session_id
        fields: dict[str, Any] = {"session_id": session_id}
        name = thread_name(update.name, self._marker)
        loop = asyncio.get_running_loop()
        try:
            limit = asyncio.timeout(self._timing.side_chat_create_timeout_s)
            try:
                async with limit:
                    created = await self._discord.create_thread(
                        name, starter_message(update.snippet, self._marker)
                    )
            except Exception as exc:
                self._adopt_failed_at[session_id] = loop.time()
                if isinstance(exc, TimeoutError) and limit.expired():
                    # Discord may have made it all the same: a second try could make two.
                    log.warning(
                        "making a thread for a side chat timed out; it may have been made",
                        extra={**fields, "timeout_s": self._timing.side_chat_create_timeout_s},
                    )
                elif isinstance(exc, DiscordError):
                    log.warning(
                        "could not make a thread for a side chat",
                        extra={**fields, "error": str(exc), "permanent": exc.permanent},
                    )
                else:
                    log.exception("making a thread for a side chat broke", extra=fields)
                self._close_subscription(session_id, "no thread")
                return
            try:
                mapping = self._store.adopt_session(
                    thread_id=created.thread_id,
                    forum_channel_id=created.forum_channel_id,
                    guild_id=created.guild_id,
                    title=name,
                    session_id=session_id,
                )
            except Exception as exc:
                # The thread is on Discord with no mapping: a later try makes another.
                self._adopt_failed_at[session_id] = loop.time()
                log.warning(
                    "made a thread for a side chat but could not record it",
                    extra={**fields, "thread_id": created.thread_id, "error": repr(exc)},
                )
                self._close_subscription(session_id, "not recorded")
                return
            self._adopt_failed_at.pop(session_id, None)
            if self._marked.get(session_id) is False:
                # The marker went (or the side chat was archived) while the thread was made.
                self._unsync(mapping, "unmarked")
                return
            log.info(
                "synced a side chat made in the muse app to a new thread",
                extra={**fields, "thread_id": mapping.thread_id, "state": "active"},
            )
            if not thread_ready.done():
                thread_ready.set_result(mapping.thread_id)
        finally:
            self._adopting.discard(session_id)
            if not thread_ready.done():
                thread_ready.cancel()

    def _may_not_exist(self, thread_id: int, session_id: str, refusals: int) -> bool:
        """Whether to stop trying to open a subscription the service keeps refusing.

        Only refusals count (the service's answer for a side chat that does not exist), never
        outages: a send that ended ``unknown`` because the service went away may well have
        reached the Muse, and giving up then would miss its reply. Only a side chat whose
        sends all ended ``unknown`` may be missing; one the Muse acknowledged a send to, or
        that opened once in this process, exists. The caller also waits out
        ``subscribe_give_up_min_s`` from the first refusal.
        """
        return (
            refusals >= self._timing.subscribe_give_up_after
            and session_id not in self._ever_subscribed
            and not self._store.has_sent_inbound(thread_id)
        )

    def _record(self, session_id: str, event: dict[str, Any]) -> None:
        """Append the raw event to ``record_events_path`` (design 13), if set."""
        if self._record_events_path is None:
            return
        line = json.dumps(
            {"ts": datetime.now(UTC).isoformat(), "session_id": session_id, "event": event},
            ensure_ascii=False,
        )
        try:
            if self._record_file is None:
                path = self._record_events_path
                path.parent.mkdir(parents=True, exist_ok=True)
                # The events hold conversation text: readable by this account only.
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
                os.fchmod(fd, 0o600)  # also when the file was there already
                self._record_file = os.fdopen(fd, "a", encoding="utf-8")
            self._record_file.write(line + "\n")
            self._record_file.flush()
        except OSError as exc:
            log.warning(
                "recording muse events failed; stopped recording", extra={"error": repr(exc)}
            )
            self._record_events_path = None

    def _accept_user_message(self, thread_id: int, message: UserMessage) -> None:
        """Queue a ``message.user`` row for the thread unless it may be an echo of our own send.

        Posting an echo would repeat every Discord post in its thread, so any doubt means
        not posting (logged at DEBUG): the row's id is one a send was acknowledged with, or
        its text is one sent lately, or some send to the chat has no known id (see
        :meth:`StorePort.has_unidentified_send`). A person's message is then queued like a
        reply, under a ``user:`` key of ``outbound_messages``, so the same
        worker keeps the order and a row that comes again is dropped by the store.
        """
        fields = {"session_id": message.session_id, "muse_message_id": message.message_id}
        if self._store.is_own_muse_message(message.session_id, message.message_id):
            log.debug("not relaying a user message: the echo of our own send", extra=fields)
            return
        if is_bridge_send(message.text):
            log.debug("not relaying a user message: it begins like a send of ours", extra=fields)
            return
        if comparable_text(message.text) in self._sent_texts.get(message.session_id, ()):
            log.debug("not relaying a user message: its text was sent by us", extra=fields)
            return
        if self._store.has_unidentified_send(message.session_id):
            level = logging.DEBUG
            if message.session_id not in self._unidentified_noted:
                self._unidentified_noted.add(message.session_id)
                level = logging.INFO
            log.log(
                level,
                "not relaying a user message: it may be the echo of a send with no known id",
                extra=fields,
            )
            return
        record = self._store.accept_outbound(
            message.message_id,
            message.session_id,
            format_muse_user_message(message.text),
            user=True,
        )
        if record is None:
            return
        self._outbound.submit(message.session_id, partial(self._post, thread_id, record))

    def _accept_reply(self, thread_id: int, reply: AssistantReply | AssistantCorrection) -> None:
        if isinstance(reply, AssistantCorrection):
            if not self._edit_corrections:
                log.debug(
                    "not editing a corrected reply",
                    extra={"session_id": reply.session_id, "muse_message_id": reply.message_id},
                )
                return
            # Behind the reply's own posting in the same worker: by then it is posted.
            self._outbound.submit(reply.session_id, partial(self._edit, thread_id, reply))
            return
        record = self._store.accept_outbound(reply.message_id, reply.session_id, reply.text)
        if record is None:
            return
        self._outbound.submit(reply.session_id, partial(self._post, thread_id, record))

    async def _post(self, thread_id: int, record: OutboundRecord) -> None:
        """Post a reply, chunk by chunk, resuming after the chunks already recorded."""
        assert record.body is not None
        key = record.muse_message_id
        chunks = split_for_discord(record.body)
        posted = len(record.discord_message_ids)
        fields = {"thread_id": thread_id, "session_id": record.session_id, "muse_message_id": key}
        # A person's message must not appear under the Muse's name in webhook mode.
        extra = (
            {"username": USER_MESSAGE_USERNAME} if key.startswith(USER_MESSAGE_KEY_PREFIX) else {}
        )
        while posted < len(chunks):
            if thread_id in self._deleted:
                self._store.mark_outbound_failed(key, "the thread was deleted")
                log.warning(
                    "not posting the reply: its thread was deleted",
                    extra={**fields, "state": "failed"},
                )
                return
            try:
                message_id = await self._discord.post(
                    thread_id, chunks[posted], nonce=chunk_nonce(key, posted), **extra
                )
            except Exception as exc:
                if isinstance(exc, DiscordError) and exc.permanent:
                    self._store.mark_outbound_failed(key, str(exc))
                    log.warning("discord refused the reply", extra={**fields, "state": "failed"})
                    return
                if not isinstance(exc, DiscordError):
                    # A bug or an error the port did not classify: bounded retries all the same,
                    # rather than leaving the reply pending until the next start.
                    log.exception("posting the reply broke", extra=fields)
                failures = self._store.mark_outbound_retry(key, repr(exc))
                if failures >= self._timing.post_max_attempts:
                    self._store.mark_outbound_failed(key, str(exc))
                    log.warning(
                        "giving up posting the reply",
                        extra={**fields, "attempt": failures, "state": "failed"},
                    )
                    return
                delay = self._timing.post_retry.delay(failures)
                log.info(
                    "will post the reply again",
                    extra={**fields, "attempt": failures, "delay_s": round(delay, 3)},
                )
                if not await self._pause(delay):
                    return  # stopping: still pending, posted after the restart
                continue
            self._store.record_outbound_chunk(key, message_id)
            posted += 1
        self._store.mark_outbound_posted(key)
        log.info(
            "relayed to discord",
            extra={**fields, "state": "posted", "chunks": len(chunks), "length": len(record.body)},
        )

    async def _edit(self, thread_id: int, correction: AssistantCorrection) -> None:
        """Make a posted reply show its corrected text (#16).

        The text is split again. Chunk ``i`` is edited in place, extra chunks are posted (with
        nonces of this correction's own, so Discord never hands back an earlier message), and
        surplus chunks are deleted, last first. A chunk someone else deleted is skipped. The
        chunk IDs are recorded as they change; the text's hash only once all is done, so a
        correction cut short is applied again if it comes back. Only a ``posted`` reply is
        edited, and only when its hash differs from the new text's.
        """
        fields = {
            "thread_id": thread_id,
            "session_id": correction.session_id,
            "muse_message_id": correction.message_id,
        }
        record = self._store.find_outbound(correction.message_id, correction.session_id)
        if record is None or record.state != "posted":
            log.info(
                "not applying a correction to a reply that is not posted",
                extra={**fields, "state": None if record is None else record.state},
            )
            return
        # From here on, update by the persisted key, which may differ from the wire ID.
        key = record.muse_message_id
        if record.session_id != correction.session_id or key.startswith(USER_MESSAGE_KEY_PREFIX):
            log.warning("not applying a correction to another chat or a user message", extra=fields)
            return
        digest = text_sha256(correction.text)
        if record.text_sha256 == digest:
            log.debug("the reply already shows the corrected text", extra=fields)
            return
        old = record.text_sha256
        chunks = split_for_discord(correction.text)
        ids = list(record.discord_message_ids)
        failures = 0

        async def attempt[T](call: Callable[[], Awaitable[T]]) -> tuple[bool, T | None]:
            """(True, result), or (False, None) once the edit is given up."""
            nonlocal failures
            while True:
                try:
                    return True, await call()
                except Exception as exc:
                    if isinstance(exc, DiscordError) and exc.permanent:
                        log.warning(
                            "discord refused editing the reply", extra={**fields, "error": str(exc)}
                        )
                        return False, None
                    if not isinstance(exc, DiscordError):
                        log.exception("editing the reply broke", extra=fields)
                    failures += 1
                    if failures >= self._timing.post_max_attempts:
                        log.warning(
                            "giving up editing the reply", extra={**fields, "attempt": failures}
                        )
                        return False, None
                    delay = self._timing.post_retry.delay(failures)
                    log.info(
                        "will edit the reply again",
                        extra={**fields, "attempt": failures, "delay_s": round(delay, 3)},
                    )
                    if not await self._pause(delay):
                        return False, None

        edited = skipped = added = deleted = 0
        for index, chunk in enumerate(chunks):
            if index < len(ids):
                ok, found = await attempt(
                    partial(self._discord.edit_message, thread_id, ids[index], chunk)
                )
                if not ok:
                    return
                if found:
                    edited += 1
                else:
                    skipped += 1
                    log.info(
                        "a chunk of the reply is gone; not editing it",
                        extra={**fields, "message_id": ids[index]},
                    )
                continue
            # A wire ID can itself look like "key:old>digest". Separate edit nonces
            # from initial posts without changing how a pending post is retried.
            nonce = hashlib.blake2b(
                json.dumps([record.session_id, key, old, digest, index]).encode(),
                digest_size=12,
                person=b"reply-edit",
            ).hexdigest()
            ok, message_id = await attempt(
                partial(self._discord.post, thread_id, chunk, nonce=nonce)
            )
            if not ok or message_id is None:
                return
            ids.append(message_id)
            self._store.record_outbound_edit(key, ids, old)
            added += 1
        while len(ids) > len(chunks):
            ok, _ = await attempt(partial(self._discord.delete_message, thread_id, ids[-1]))
            if not ok:
                return
            ids.pop()
            self._store.record_outbound_edit(key, ids, old)
            deleted += 1
        self._store.record_outbound_edit(key, ids, digest)
        log.info(
            "edited the reply on discord",
            extra={
                **fields,
                "chunks": len(chunks),
                "edited": edited,
                "skipped": skipped,
                "posted": added,
                "deleted": deleted,
                "length": len(correction.text),
            },
        )
