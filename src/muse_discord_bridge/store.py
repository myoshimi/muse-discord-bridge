"""SQLite storage for the thread mapping and the message ledgers.

The schema is section 8 of the design document. The version lives in
``PRAGMA user_version`` and is raised step by step when the database is opened.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from muse_discord_bridge.muse.events import comparable_text

# Each entry raises the schema by one version; entry ``i`` takes it from ``i`` to ``i + 1``.
_MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE thread_map (
            discord_thread_id   INTEGER PRIMARY KEY,
            forum_channel_id    INTEGER NOT NULL,
            guild_id            INTEGER NOT NULL,
            thread_title        TEXT    NOT NULL,
            muse_session_id     TEXT    NOT NULL UNIQUE,
            status              TEXT    NOT NULL DEFAULT 'active'
                                CHECK (status IN ('active', 'archived')),
            created_at          TEXT    NOT NULL,
            updated_at          TEXT    NOT NULL
        )
        """,
        """
        CREATE TABLE inbound_messages (
            discord_message_id  INTEGER PRIMARY KEY,
            discord_thread_id   INTEGER NOT NULL REFERENCES thread_map(discord_thread_id),
            state               TEXT    NOT NULL
                                CHECK (state IN ('pending', 'sending', 'sent',
                                                 'failed', 'unknown')),
            attempts            INTEGER NOT NULL DEFAULT 0,
            muse_message_id     TEXT,
            last_error          TEXT,
            received_at         TEXT    NOT NULL,
            updated_at          TEXT    NOT NULL
        )
        """,
        "CREATE INDEX inbound_messages_state ON inbound_messages(state)",
        """
        CREATE TABLE outbound_messages (
            muse_message_id     TEXT    PRIMARY KEY,
            muse_session_id     TEXT    NOT NULL REFERENCES thread_map(muse_session_id),
            state               TEXT    NOT NULL
                                CHECK (state IN ('pending', 'posted', 'failed')),
            attempts            INTEGER NOT NULL DEFAULT 0,
            body                TEXT,
            discord_message_ids TEXT,
            last_error          TEXT,
            created_at          TEXT    NOT NULL,
            updated_at          TEXT    NOT NULL
        )
        """,
        "CREATE INDEX outbound_messages_state ON outbound_messages(state)",
    ),
    # 2: a hash of the text the posted messages show, to tell a real correction (#16).
    ("ALTER TABLE outbound_messages ADD COLUMN text_sha256 TEXT",),
    # 3: indexes for the idle sweep, which looks up each thread's rows by thread / session (#39).
    (
        "CREATE INDEX IF NOT EXISTS inbound_messages_thread_updated "
        "ON inbound_messages(discord_thread_id, updated_at)",
        "CREATE INDEX IF NOT EXISTS inbound_messages_thread_state "
        "ON inbound_messages(discord_thread_id, state)",
        "CREATE INDEX IF NOT EXISTS outbound_messages_session_updated "
        "ON outbound_messages(muse_session_id, updated_at)",
    ),
    # 4: where the startup backfill must read from again for threads it left unread (#48).
    # A table of its own, without a foreign key: a thread can be unread before it has a mapping.
    (
        """
        CREATE TABLE backfill_unread (
            discord_thread_id   INTEGER PRIMARY KEY,
            after_message_id    INTEGER NOT NULL,
            recorded_at         TEXT    NOT NULL
        )
        """,
    ),
    # 5: small values the bridge keeps between runs, such as the hash of the avatar it last
    # applied (#65). Keyed by name, so a later value needs no migration of its own.
    (
        """
        CREATE TABLE bridge_state (
            key                 TEXT    PRIMARY KEY,
            value               TEXT    NOT NULL,
            updated_at          TEXT    NOT NULL
        )
        """,
    ),
    # 6: posts already marked at startup because their reply may have been lost while the
    # bridge was down (#64), so that a later start does not mark them again.
    (
        """
        CREATE TABLE missing_reply_warnings (
            discord_message_id  INTEGER PRIMARY KEY
                                REFERENCES inbound_messages(discord_message_id),
            warned_at           TEXT    NOT NULL
        )
        """,
    ),
    # 7: where a mapping came from (#78): 'discord' for a thread started in the forum, 'muse'
    # for a side chat made in the Muse app that the bridge made a thread for; when the thread
    # was deleted on Discord, so that such a mapping is never taken up again; and when a synced
    # side chat stopped being synced (its name lost the marker, or it was archived in the app).
    (
        "ALTER TABLE thread_map ADD COLUMN origin TEXT NOT NULL DEFAULT 'discord' "
        "CHECK (origin IN ('discord', 'muse'))",
        "ALTER TABLE thread_map ADD COLUMN deleted_at TEXT",
        "ALTER TABLE thread_map ADD COLUMN unsynced_at TEXT",
    ),
    # 8: only a message that needs an alternative storage key has an event_key (#87).
    # No rewriting the ledger, including pending rows with their original Discord nonces.
    (
        "ALTER TABLE outbound_messages ADD COLUMN event_key TEXT",
        "CREATE UNIQUE INDEX outbound_messages_event ON outbound_messages "
        "(muse_session_id, event_key) WHERE event_key IS NOT NULL",
    ),
)

SCHEMA_VERSION = len(_MIGRATIONS)

THREAD_STATUSES = ("active", "archived")
ORIGIN_DISCORD = "discord"
ORIGIN_MUSE = "muse"
"""A mapping's ``origin``: a thread started in the forum, or a side chat made in the Muse app
for which the bridge made the thread (#78)."""

USER_MESSAGE_KEY_PREFIX = "user:"
"""Prefix of the ``outbound_messages`` key of a message typed in the Muse app (#17): such a
row is not a reply of the Muse."""

# The ``bridge_state`` key of the database's :class:`Binding` (#68).
_BINDING_KEY = "binding"
# ``bridge_state`` key prefix of what a thread was last renamed to (#76), by thread ID.
_THREAD_TITLE_KEY_PREFIX = "thread_title_sha256:"

# Errors are kept for diagnosis only; cap them so one huge traceback cannot bloat the database.
MAX_ERROR_LENGTH = 500

_THREAD_COLUMNS = (
    "discord_thread_id, forum_channel_id, guild_id, thread_title, muse_session_id, status, "
    "created_at, updated_at, origin, deleted_at, unsynced_at"
)
_INBOUND_COLUMNS = (
    "discord_message_id, discord_thread_id, state, attempts, muse_message_id, last_error"
)
_OUTBOUND_COLUMNS = (
    "muse_message_id, muse_session_id, state, attempts, body, discord_message_ids, last_error, "
    "text_sha256"
)


class StoreError(Exception):
    """Base of the store's errors. Raised as is when the database's schema is newer than ours."""


@dataclass(frozen=True)
class Binding:
    """What a database belongs to: the forum and the bridge's instance name (#68).

    Recorded in ``bridge_state`` when the database is first opened by a version that knows
    it, so that a database is not used, by mistake, for another forum or another Muse."""

    forum_channel_id: int
    instance_name: str | None


class BindingMismatchError(StoreError):
    """The database is bound to another forum or instance name than the current settings."""

    def __init__(self, recorded: Binding, current: Binding) -> None:
        self.recorded = recorded
        self.current = current
        super().__init__("the database is bound to another forum or instance name")


class InvalidTransitionError(StoreError):
    """The row to change does not exist, or is not in a state the change can start from.

    The database is left unchanged. Seeing this means the caller's bookkeeping is off.
    """


@dataclass(frozen=True)
class ThreadMapping:
    thread_id: int
    forum_channel_id: int
    guild_id: int
    title: str
    session_id: str
    status: str
    created_at: str
    updated_at: str
    origin: str = ORIGIN_DISCORD
    """:data:`ORIGIN_DISCORD` or :data:`ORIGIN_MUSE` (#78)."""
    deleted_at: str | None = None
    """When the thread was deleted on Discord, if it was."""
    unsynced_at: str | None = None
    """For a synced side chat: since when it is not synced (its name lost the marker, or it
    was archived in the app); None while it is (#78)."""

    @property
    def synced(self) -> bool:
        """Whether this is a side chat made in the Muse app, synced to a thread (#78)."""
        return self.origin == ORIGIN_MUSE


@dataclass(frozen=True)
class InboundRecord:
    message_id: int
    thread_id: int
    state: str
    attempts: int
    muse_message_id: str | None
    last_error: str | None


@dataclass(frozen=True)
class OutboundRecord:
    muse_message_id: str
    """Persistent ledger key for all updates and retries. May differ from the wire ID (#87)."""
    session_id: str
    state: str
    attempts: int
    body: str | None
    discord_message_ids: list[int]
    last_error: str | None
    text_sha256: str | None = None
    """:func:`text_sha256` of the text the posted messages show; None until posted."""


def text_sha256(text: str) -> str:
    """What a posted reply keeps of its text: the hex SHA-256 of its UTF-8
    :func:`~muse_discord_bridge.muse.events.comparable_text`, so a difference in
    whitespace alone is not taken as a correction."""
    return hashlib.sha256(comparable_text(text).encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _outbound_keys(message_id: str, user: bool) -> tuple[str | None, str]:
    """Possible legacy storage key and role-qualified event key for a wire ID (#87).

    A user: storage key has always been treated as a user post. An assistant with
    that prefix cannot claim one, even in the same session.
    """
    if user:
        key = USER_MESSAGE_KEY_PREFIX + message_id
        return key, key
    legacy = None if message_id.startswith(USER_MESSAGE_KEY_PREFIX) else message_id
    return legacy, "assistant:" + message_id


def _outbound_record(row: tuple) -> OutboundRecord:
    *head, discord_message_ids, last_error, digest = row
    ids = [] if discord_message_ids is None else json.loads(discord_message_ids)
    return OutboundRecord(*head, discord_message_ids=ids, last_error=last_error, text_sha256=digest)


def _clip(error: str) -> str:
    if len(error) <= MAX_ERROR_LENGTH:
        return error
    return error[: MAX_ERROR_LENGTH - 1] + "…"


class Store:
    """Synchronous access to the bridge's SQLite database.

    Call it from one thread (the event loop's); every operation is a few small statements.
    ``now`` must return an aware datetime (a naive one is taken as UTC); stored times are
    UTC ISO 8601 strings. Changes to a missing row, or from the wrong state, raise
    :class:`InvalidTransitionError` and leave the database unchanged.
    """

    def __init__(self, path: Path | str, *, now: Callable[[], datetime] | None = None) -> None:
        self._now = now or _utc_now
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: no implicit transactions; _transaction() opens them explicitly.
        self._conn = sqlite3.connect(path, isolation_level=None)
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._migrate()
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --- thread_map ---------------------------------------------------------

    def ensure_thread(
        self, *, thread_id: int, forum_channel_id: int, guild_id: int, title: str
    ) -> ThreadMapping:
        """Return the mapping of ``thread_id``, creating it with a new UUID v4 session if absent.

        An existing mapping keeps its session and status; only a changed title is updated.
        An archived mapping stays archived: Discord unarchives a thread when someone posts in
        it, so the bridge calls ``set_thread_status(thread_id, 'active')`` itself.
        """
        with self._transaction():
            existing = self.get_thread(thread_id)
            now = self._timestamp()
            if existing is None:
                self._conn.execute(
                    f"INSERT INTO thread_map ({_THREAD_COLUMNS}) "
                    f"VALUES (?, ?, ?, ?, ?, 'active', ?, ?, '{ORIGIN_DISCORD}', NULL, NULL)",
                    (thread_id, forum_channel_id, guild_id, title, str(uuid.uuid4()), now, now),
                )
            elif existing.title != title:
                self._conn.execute(
                    "UPDATE thread_map SET thread_title = ?, updated_at = ? "
                    "WHERE discord_thread_id = ?",
                    (title, now, thread_id),
                )
            else:
                return existing
            mapping = self.get_thread(thread_id)
        assert mapping is not None
        return mapping

    def adopt_session(
        self, *, thread_id: int, forum_channel_id: int, guild_id: int, title: str, session_id: str
    ) -> ThreadMapping:
        """Map a thread the bridge made to the existing side chat ``session_id`` (#78).

        The mapping is ``active`` with the origin :data:`ORIGIN_MUSE`. A thread or side chat
        already mapped raises :class:`sqlite3.IntegrityError` and changes nothing.
        """
        now = self._timestamp()
        self._conn.execute(
            f"INSERT INTO thread_map ({_THREAD_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, NULL, NULL)",
            (thread_id, forum_channel_id, guild_id, title, session_id, now, now, ORIGIN_MUSE),
        )
        mapping = self.get_thread(thread_id)
        assert mapping is not None
        return mapping

    def mark_thread_deleted(self, thread_id: int) -> None:
        """The thread was deleted on Discord: archive its mapping and record when.

        Raises :class:`InvalidTransitionError` if the thread is not mapped."""
        with self._transaction():
            self._update_thread(
                thread_id, "status = 'archived', deleted_at = COALESCE(deleted_at, ?)", True
            )
            self._conn.execute(
                "DELETE FROM bridge_state WHERE key = ?",
                (f"{_THREAD_TITLE_KEY_PREFIX}{thread_id}",),
            )

    def unsync_thread(self, thread_id: int) -> None:
        """Stop syncing a synced side chat: archive its mapping and record since when (the
        first time is kept). Raises :class:`InvalidTransitionError` if it is not mapped."""
        self._update_thread(
            thread_id, "status = 'archived', unsynced_at = COALESCE(unsynced_at, ?)", True
        )

    def resync_thread(self, thread_id: int) -> None:
        """Sync a side chat again: its mapping becomes ``active`` and no longer unsynced.
        Raises :class:`InvalidTransitionError` if it is not mapped."""
        self._update_thread(thread_id, "status = 'active', unsynced_at = NULL", False)

    def _update_thread(self, thread_id: int, assignments: str, with_now: bool) -> None:
        now = self._timestamp()
        params: tuple[object, ...] = (now,) if with_now else ()
        cursor = self._conn.execute(
            f"UPDATE thread_map SET {assignments}, updated_at = ? WHERE discord_thread_id = ?",
            (*params, now, thread_id),
        )
        if cursor.rowcount == 0:
            raise InvalidTransitionError(f"thread {thread_id} is not mapped")

    def get_thread(self, thread_id: int) -> ThreadMapping | None:
        return self._one_thread("discord_thread_id = ?", thread_id)

    def get_thread_by_session(self, session_id: str) -> ThreadMapping | None:
        return self._one_thread("muse_session_id = ?", session_id)

    def thread_ids_to_check(self, *, with_synced: bool) -> list[int]:
        """Check active threads first. App activity can also reopen archived synced
        threads, so check those for locks before following the main chat (#82)."""
        rows = self._conn.execute(
            "SELECT discord_thread_id FROM thread_map WHERE status = 'active' "
            "OR (? AND origin = ? AND deleted_at IS NULL) ORDER BY status, discord_thread_id",
            (with_synced, ORIGIN_MUSE),
        )
        return [row[0] for row in rows]

    def active_threads(self) -> list[ThreadMapping]:
        rows = self._conn.execute(
            f"SELECT {_THREAD_COLUMNS} FROM thread_map WHERE status = 'active' "
            "ORDER BY discord_thread_id"
        )
        return [ThreadMapping(*row) for row in rows]

    def subscribable_threads(
        self, *, idle_after: timedelta | None = None, with_synced: bool = False
    ) -> list[ThreadMapping]:
        """Active threads whose session the Muse may know: some message to it is ``sent`` or
        ``unknown``.

        A mapping is made before the first send, so a session whose sends all failed (or never
        happened) does not exist on the Muse side, and subscribing to it would fail forever.

        With ``idle_after``, threads whose last activity is older than that are left out too.
        The last activity is the latest change to a post or reply of the thread (taken, sent,
        recorded, posted, failed): a post taken long ago but sent just now counts as now.

        Synced side chats made in the Muse app (#78) are listed only ``with_synced`` (the
        setting is on), and then whatever was sent to them: the app made them.
        """
        condition, params = self._subscribable_condition(idle_after, with_synced)
        rows = self._conn.execute(
            f"SELECT {_THREAD_COLUMNS} FROM thread_map AS t WHERE {condition} "
            "ORDER BY discord_thread_id",
            params,
        )
        return [ThreadMapping(*row) for row in rows]

    def is_subscribable(
        self, thread_id: int, *, idle_after: timedelta | None = None, with_synced: bool = False
    ) -> bool:
        """Whether :meth:`subscribable_threads` would list the thread."""
        condition, params = self._subscribable_condition(idle_after, with_synced)
        row = self._conn.execute(
            f"SELECT 1 FROM thread_map AS t WHERE discord_thread_id = ? AND {condition}",
            (thread_id, *params),
        ).fetchone()
        return row is not None

    def has_sent_inbound(self, thread_id: int) -> bool:
        """Whether the Muse acknowledged some message of the thread (``sent``): then its side
        chat surely exists. An ``unknown`` one may not have created it."""
        row = self._conn.execute(
            "SELECT 1 FROM inbound_messages WHERE discord_thread_id = ? AND state = 'sent' LIMIT 1",
            (thread_id,),
        ).fetchone()
        return row is not None

    def is_own_muse_message(self, session_id: str, muse_message_id: str) -> bool:
        """Whether ``muse_message_id`` is the Muse's id for a message this bridge sent to the
        side chat ``session_id`` (the id its acknowledgement named): then a ``message.user``
        row with that id is the echo of our own post (#17)."""
        row = self._conn.execute(
            "SELECT 1 FROM inbound_messages i JOIN thread_map t "
            "ON t.discord_thread_id = i.discord_thread_id "
            "WHERE t.muse_session_id = ? AND i.muse_message_id = ? LIMIT 1",
            (session_id, muse_message_id),
        ).fetchone()
        return row is not None

    def has_unidentified_send(
        self, session_id: str, *, within: timedelta = timedelta(minutes=10)
    ) -> bool:
        """Whether a message sent to the side chat may have reached the Muse without its
        Muse message id being known: one still ``sending``, or one ``unknown`` / ``sent``
        with no id that changed within ``within``. Its echo cannot be told from a person's
        message by id, so a ``message.user`` row is not relayed meanwhile (#17). Older ones
        no longer count: their echoes begin like every send (``is_bridge_send``)."""
        row = self._conn.execute(
            "SELECT 1 FROM inbound_messages i JOIN thread_map t "
            "ON t.discord_thread_id = i.discord_thread_id "
            "WHERE t.muse_session_id = ? AND (i.state = 'sending' "
            "OR (i.updated_at >= ? AND (i.state = 'unknown' "
            "OR (i.state = 'sent' AND i.muse_message_id IS NULL)))) LIMIT 1",
            (session_id, self._format(self._now() - within)),
        ).fetchone()
        return row is not None

    def _subscribable_condition(
        self, idle_after: timedelta | None, with_synced: bool
    ) -> tuple[str, tuple[object, ...]]:
        sent = (
            "EXISTS (SELECT 1 FROM inbound_messages AS i "
            "WHERE i.discord_thread_id = t.discord_thread_id AND i.state IN ('sent', 'unknown'))"
        )
        # A side chat made in the Muse app exists whatever was sent to it; with the setting
        # off it is never followed (#78).
        synced = f"t.origin = '{ORIGIN_MUSE}'"
        either = f"({synced} OR {sent})" if with_synced else f"NOT {synced} AND {sent}"
        condition = f"t.status = 'active' AND {either}"
        if idle_after is None:
            return condition, ()
        # Timestamps share one format (UTC, milliseconds), so they compare as strings.
        # The two-argument MAX is NULL if either side is, hence the COALESCE.
        # A synced side chat's mapping counts too: it changes when the side chat is taken up
        # (again), before anything was posted (#78).
        last_activity = (
            "MAX(COALESCE((SELECT MAX(i.updated_at) FROM inbound_messages AS i "
            "WHERE i.discord_thread_id = t.discord_thread_id), ''), "
            "COALESCE((SELECT MAX(o.updated_at) FROM outbound_messages AS o "
            "WHERE o.muse_session_id = t.muse_session_id), ''), "
            f"CASE WHEN t.origin = '{ORIGIN_MUSE}' THEN t.updated_at ELSE '' END)"
        )
        cutoff = self._format(self._now() - idle_after)
        return f"{condition} AND {last_activity} >= ?", (cutoff,)

    def set_thread_status(self, thread_id: int, status: str) -> None:
        """Set ``status`` to ``'active'`` or ``'archived'``.

        Raises :class:`ValueError` for any other status and :class:`InvalidTransitionError`
        if the thread is not mapped.
        """
        if status not in THREAD_STATUSES:
            raise ValueError(f"thread status must be one of {THREAD_STATUSES}, not {status!r}")
        cursor = self._conn.execute(
            "UPDATE thread_map SET status = ?, updated_at = ? WHERE discord_thread_id = ?",
            (status, self._timestamp(), thread_id),
        )
        if cursor.rowcount == 0:
            raise InvalidTransitionError(f"thread {thread_id} is not mapped")

    def _one_thread(self, condition: str, value: object) -> ThreadMapping | None:
        row = self._conn.execute(
            f"SELECT {_THREAD_COLUMNS} FROM thread_map WHERE {condition}", (value,)
        ).fetchone()
        return None if row is None else ThreadMapping(*row)

    # --- inbound_messages ---------------------------------------------------

    # State changes raise InvalidTransitionError (and change nothing) when the message is not
    # recorded or is not in one of the states the change starts from:
    #   sending: pending -> sending (attempts += 1)   sent:    sending -> sent
    #   retry:   sending -> pending                   unknown: sending -> unknown
    #   failed:  pending | sending -> failed

    def accept_inbound(self, message_id: int, thread_id: int) -> bool:
        """Record a Discord message as ``pending``. False if it was already recorded.

        The thread must be mapped first (:meth:`ensure_thread`); otherwise the foreign key
        raises :class:`sqlite3.IntegrityError`.
        """
        now = self._timestamp()
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO inbound_messages "
            "(discord_message_id, discord_thread_id, state, received_at, updated_at) "
            "VALUES (?, ?, 'pending', ?, ?)",
            (message_id, thread_id, now, now),
        )
        return cursor.rowcount == 1

    def get_inbound(self, message_id: int) -> InboundRecord | None:
        row = self._conn.execute(
            f"SELECT {_INBOUND_COLUMNS} FROM inbound_messages WHERE discord_message_id = ?",
            (message_id,),
        ).fetchone()
        return None if row is None else InboundRecord(*row)

    def mark_inbound_sending(self, message_id: int) -> int:
        """Move ``pending`` to ``sending`` and return the attempt number (1 for the first)."""
        return self._inbound_transition(
            message_id, ("pending",), "state = 'sending', attempts = attempts + 1"
        )

    def mark_inbound_sent(self, message_id: int, muse_message_id: str | None) -> None:
        self._inbound_transition(
            message_id, ("sending",), "state = 'sent', muse_message_id = ?", (muse_message_id,)
        )

    def mark_inbound_retry(self, message_id: int, error: str) -> None:
        """The send surely did not go out: back to ``pending`` to be tried again."""
        self._inbound_transition(
            message_id, ("sending",), "state = 'pending', last_error = ?", (_clip(error),)
        )

    def mark_inbound_failed(self, message_id: int, error: str) -> None:
        self._inbound_transition(
            message_id, ("pending", "sending"), "state = 'failed', last_error = ?", (_clip(error),)
        )

    def mark_inbound_unknown(self, message_id: int, error: str) -> None:
        """The send may or may not have gone out; it is not retried."""
        self._inbound_transition(
            message_id, ("sending",), "state = 'unknown', last_error = ?", (_clip(error),)
        )

    def recover_interrupted(self) -> list[InboundRecord]:
        """At startup, turn every row left in ``sending`` into ``unknown``; return those rows.

        Such a send may have reached the Muse, and a duplicate is worse than a miss. The rows
        come back (oldest first) so the bridge can tell their authors.
        """
        rows = self._conn.execute(
            "UPDATE inbound_messages SET state = 'unknown', last_error = ?, updated_at = ? "
            f"WHERE state = 'sending' RETURNING {_INBOUND_COLUMNS}",
            ("interrupted while sending (found at startup)", self._timestamp()),
        ).fetchall()
        return sorted((InboundRecord(*row) for row in rows), key=lambda r: r.message_id)

    def pending_inbound(self) -> list[InboundRecord]:
        """Rows waiting to be sent, oldest first (Discord snowflakes are time-ordered)."""
        rows = self._conn.execute(
            f"SELECT {_INBOUND_COLUMNS} FROM inbound_messages WHERE state = 'pending' "
            "ORDER BY discord_message_id"
        )
        return [InboundRecord(*row) for row in rows]

    def claim_missing_replies(self, *, within: timedelta) -> list[InboundRecord]:
        """At startup, the posts whose reply may have been lost while the bridge was down (#64),
        each returned only once (the claim is recorded); oldest first.

        The service never replays past replies, so a reply written while no subscription was
        open is gone. A post counts when it is the newest ``sent`` post of an ``active`` thread,
        it was acknowledged within ``within``, and no reply of the Muse was recorded in its
        side chat since (a message typed in the Muse app is not a reply). ``unknown`` and
        ``failed`` posts are left out: they were marked when they became so.
        """
        cutoff = self._format(self._now() - within)
        with self._transaction():
            rows = self._conn.execute(
                f"SELECT {_INBOUND_COLUMNS} FROM inbound_messages AS i "
                "WHERE i.state = 'sent' AND i.updated_at >= ? "
                "AND i.discord_message_id = (SELECT MAX(s.discord_message_id) "
                "FROM inbound_messages AS s "
                "WHERE s.discord_thread_id = i.discord_thread_id AND s.state = 'sent') "
                "AND EXISTS (SELECT 1 FROM thread_map AS t "
                "WHERE t.discord_thread_id = i.discord_thread_id AND t.status = 'active' "
                "AND NOT EXISTS (SELECT 1 FROM outbound_messages AS o "
                "WHERE o.muse_session_id = t.muse_session_id AND o.created_at >= i.updated_at "
                "AND substr(o.muse_message_id, 1, ?) != ?)) "
                "AND NOT EXISTS (SELECT 1 FROM missing_reply_warnings AS w "
                "WHERE w.discord_message_id = i.discord_message_id) "
                "ORDER BY i.discord_message_id",
                (cutoff, len(USER_MESSAGE_KEY_PREFIX), USER_MESSAGE_KEY_PREFIX),
            ).fetchall()
            records = [InboundRecord(*row) for row in rows]
            now = self._timestamp()
            self._conn.executemany(
                "INSERT INTO missing_reply_warnings (discord_message_id, warned_at) VALUES (?, ?)",
                [(record.message_id, now) for record in records],
            )
        return records

    def last_inbound_ids(self) -> dict[int, int]:
        """The newest recorded message of each thread, whatever its state: thread ID -> message
        ID. Threads with nothing recorded are left out, but for the thread of a synced side
        chat, which is read after its first post (#78). Startup reads each thread's history
        after this message (issue #13)."""
        rows = self._conn.execute(
            "SELECT discord_thread_id, MAX(discord_message_id) FROM inbound_messages "
            "GROUP BY discord_thread_id"
        )
        cursors = dict(rows.fetchall())
        # A synced side chat's thread with nothing recorded is read after its first post,
        # the bridge's own, whose ID is the thread's (#78).
        synced = self._conn.execute(
            f"SELECT discord_thread_id FROM thread_map WHERE origin = '{ORIGIN_MUSE}'"
        )
        for (thread_id,) in synced:
            cursors.setdefault(thread_id, thread_id)
        return cursors

    def backfill_cursors(self, max_age: timedelta) -> dict[int, int]:
        """Where startup reads each thread's history from: thread ID -> message ID.

        A thread the last backfill left unread keeps the cursor it had then (``after_message_id``),
        since a live post since may have moved ``last_inbound_ids`` past what was missed (#48);
        any other thread gets its newest recorded message. Unread cursors recorded longer than
        ``max_age`` ago are dropped first: the posts they could still reach are older than the
        age bound.
        """
        cutoff = self._format(self._now() - max_age)
        with self._transaction():
            self._conn.execute("DELETE FROM backfill_unread WHERE recorded_at < ?", (cutoff,))
        cursors = self.last_inbound_ids()
        rows = self._conn.execute("SELECT discord_thread_id, after_message_id FROM backfill_unread")
        cursors.update(rows.fetchall())
        return cursors

    def record_backfill_unread(self, cursors: Mapping[int, int]) -> None:
        """Remember that these threads were not read after the given message (thread ID ->
        message ID). An older cursor already kept for a thread stays; the time is renewed."""
        now = self._timestamp()
        with self._transaction():
            self._conn.executemany(
                "INSERT INTO backfill_unread (discord_thread_id, after_message_id, recorded_at) "
                "VALUES (?, ?, ?) ON CONFLICT (discord_thread_id) DO UPDATE SET "
                "after_message_id = MIN(after_message_id, excluded.after_message_id), "
                "recorded_at = excluded.recorded_at",
                [(thread_id, after, now) for thread_id, after in cursors.items()],
            )

    def clear_backfill_unread(self, thread_id: int) -> None:
        """The thread was read in full: forget its unread cursor."""
        self._conn.execute("DELETE FROM backfill_unread WHERE discord_thread_id = ?", (thread_id,))

    def _inbound_transition(
        self,
        message_id: int,
        allowed: tuple[str, ...],
        assignments: str,
        params: tuple[object, ...] = (),
    ) -> int:
        return self._transition(
            "inbound_messages", "discord_message_id", message_id, allowed, assignments, params
        )

    # --- outbound_messages --------------------------------------------------
    # State changes start only from 'pending'; otherwise InvalidTransitionError is raised.

    def find_outbound(
        self, message_id: str, session_id: str, *, user: bool = False
    ) -> OutboundRecord | None:
        """Look up a wire ID in its chat and role. A generated key is never a wire ID (#87)."""
        key, event_key = _outbound_keys(message_id, user)
        if key is not None:
            row = self._conn.execute(
                f"SELECT {_OUTBOUND_COLUMNS} FROM outbound_messages "
                "WHERE muse_message_id = ? AND muse_session_id = ? AND event_key IS NULL",
                (key, session_id),
            ).fetchone()
            if row is not None:
                return _outbound_record(row)
        row = self._conn.execute(
            f"SELECT {_OUTBOUND_COLUMNS} FROM outbound_messages "
            "WHERE muse_session_id = ? AND event_key = ?",
            (session_id, event_key),
        ).fetchone()
        return None if row is None else _outbound_record(row)

    def accept_outbound(
        self, muse_message_id: str, session_id: str, body: str, *, user: bool = False
    ) -> OutboundRecord | None:
        """Record the message as pending. Return None if its chat and role already have
        this wire ID in any state.

        Only startup and the posting worker may retry a pending record. Reserve its
        storage key in the same write transaction as the lookup, including on replay.
        """
        with self._transaction():
            if self.find_outbound(muse_message_id, session_id, user=user) is not None:
                return None
            key, qualified = _outbound_keys(muse_message_id, user)
            event_key = None
            while key is None or self.get_outbound(key) is not None:
                # Retain the prefix convention for webhook attribution, missing-reply
                # checks and recovery. The unique event index resolves future replays.
                event_key = qualified
                prefix = USER_MESSAGE_KEY_PREFIX if user else ""
                key = prefix + str(uuid.uuid4())
            now = self._timestamp()
            row = self._conn.execute(
                "INSERT INTO outbound_messages "
                "(muse_message_id, muse_session_id, state, body, created_at, updated_at, "
                "event_key) VALUES (?, ?, 'pending', ?, ?, ?, ?) "
                f"RETURNING {_OUTBOUND_COLUMNS}",
                (key, session_id, body, now, now, event_key),
            ).fetchone()
        return _outbound_record(row)

    def get_outbound(self, muse_message_id: str) -> OutboundRecord | None:
        """Get a ledger row by its storage key. For Muse events use :meth:`find_outbound`."""
        row = self._conn.execute(
            f"SELECT {_OUTBOUND_COLUMNS} FROM outbound_messages WHERE muse_message_id = ?",
            (muse_message_id,),
        ).fetchone()
        return None if row is None else _outbound_record(row)

    def record_outbound_chunk(self, muse_message_id: str, discord_message_id: int) -> None:
        """Append the ID of one posted chunk of a split reply, while it is ``pending``.

        After an interruption, ``len(record.discord_message_ids)`` is the number of chunks
        already posted, so the bridge resumes with the next one.
        """
        self._outbound_transition(
            muse_message_id,
            "discord_message_ids = json_insert(COALESCE(discord_message_ids, '[]'), '$[#]', ?)",
            (discord_message_id,),
        )

    def mark_outbound_posted(
        self, muse_message_id: str, discord_message_ids: list[int] | None = None
    ) -> None:
        """Finish the reply and drop its body, keeping its :func:`text_sha256`.

        Without ``discord_message_ids`` the chunks recorded so far are kept. With it, the list
        must start with the recorded chunks (it may add the rest); otherwise :class:`ValueError`
        is raised and nothing changes.
        """
        with self._transaction():
            record = self.get_outbound(muse_message_id)
            recorded = [] if record is None else record.discord_message_ids
            ids = recorded if discord_message_ids is None else list(discord_message_ids)
            # Only a pending row is checked; any other row is refused by the transition below.
            if (
                record is not None
                and record.state == "pending"
                and ids[: len(recorded)] != recorded
            ):
                raise ValueError(
                    f"discord_message_ids {ids} do not start with the recorded chunks {recorded}"
                )
            digest = None if record is None or record.body is None else text_sha256(record.body)
            self._outbound_transition(
                muse_message_id,
                "state = 'posted', body = NULL, discord_message_ids = ?, text_sha256 = ?",
                (json.dumps(ids), digest),
            )

    def record_outbound_edit(
        self, muse_message_id: str, discord_message_ids: list[int], digest: str | None
    ) -> None:
        """Set the chunks of a ``posted`` reply and the :func:`text_sha256` they now show.

        An edit in progress passes the old hash with the chunks so far, so a correction cut
        short is not taken as done. Only a ``posted`` reply can be edited.
        """
        self._transition(
            "outbound_messages",
            "muse_message_id",
            muse_message_id,
            ("posted",),
            "discord_message_ids = ?, text_sha256 = ?",
            (json.dumps(list(discord_message_ids)), digest),
        )

    def mark_outbound_retry(self, muse_message_id: str, error: str) -> int:
        """Count a failed try; the reply stays ``pending``. Returns the number of failed tries."""
        return self._outbound_transition(
            muse_message_id, "attempts = attempts + 1, last_error = ?", (_clip(error),)
        )

    def mark_outbound_failed(self, muse_message_id: str, error: str) -> None:
        """Give up on the reply for good; the body is dropped."""
        self._outbound_transition(
            muse_message_id, "state = 'failed', body = NULL, last_error = ?", (_clip(error),)
        )

    def pending_outbound(self) -> list[OutboundRecord]:
        """Replies still to be posted, oldest first (by ``created_at``, then arrival)."""
        rows = self._conn.execute(
            f"SELECT {_OUTBOUND_COLUMNS} FROM outbound_messages WHERE state = 'pending' "
            "ORDER BY created_at, rowid"
        )
        return [_outbound_record(row) for row in rows]

    def _outbound_transition(
        self, muse_message_id: str, assignments: str, params: tuple[object, ...]
    ) -> int:
        return self._transition(
            "outbound_messages",
            "muse_message_id",
            muse_message_id,
            ("pending",),
            assignments,
            params,
        )

    # --- bridge_state -------------------------------------------------------

    def get_state(self, key: str) -> str | None:
        """The value kept under ``key``, or None if none was set."""
        row = self._conn.execute("SELECT value FROM bridge_state WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def set_state(self, key: str, value: str) -> None:
        """Keep ``value`` under ``key``, replacing any earlier one."""
        self._conn.execute(
            "INSERT INTO bridge_state (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, value, self._timestamp()),
        )

    # --- thread titles (#76) ----------------------------------------------

    def prune_thread_titles(self) -> None:
        """Discard orphaned hashes and those of previously deleted threads (#82).
        Even an old archived thread can reopen with a name someone chose by hand."""
        self._conn.execute(
            "DELETE FROM bridge_state WHERE key GLOB ? AND NOT EXISTS ("
            "SELECT 1 FROM thread_map WHERE discord_thread_id = CAST(substr(key, ?) AS INTEGER) "
            "AND deleted_at IS NULL)",
            (_THREAD_TITLE_KEY_PREFIX + "*", len(_THREAD_TITLE_KEY_PREFIX) + 1),
        )

    def applied_thread_title_sha256(self, thread_id: int) -> str | None:
        """:func:`text_sha256` of the name the bridge last gave the thread, or None."""
        return self.get_state(f"{_THREAD_TITLE_KEY_PREFIX}{thread_id}")

    def record_applied_thread_title(self, thread_id: int, title: str) -> None:
        """The bridge renamed the thread to ``title``: keep its hash (never the title)."""
        # A deletion event may have arrived while the edit was in flight.
        self._conn.execute(
            "INSERT OR REPLACE INTO bridge_state (key, value, updated_at) "
            "SELECT ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM thread_map "
            "WHERE discord_thread_id = ? AND deleted_at IS NOT NULL)",
            (
                f"{_THREAD_TITLE_KEY_PREFIX}{thread_id}",
                text_sha256(title),
                self._timestamp(),
                thread_id,
            ),
        )

    # --- binding (#68) -----------------------------------------------------

    def binding(self) -> Binding | None:
        """The forum and instance name the database is bound to, or None if not recorded."""
        raw = self.get_state(_BINDING_KEY)
        if raw is None:
            return None
        try:
            value = json.loads(raw)
            return Binding(
                forum_channel_id=int(value["forum_channel_id"]),
                instance_name=value["instance_name"],
            )
        except (ValueError, TypeError, KeyError) as exc:
            raise StoreError(f"the {_BINDING_KEY!r} record cannot be read") from exc

    def bind(self, current: Binding, *, rebind: bool = False) -> Binding | None:
        """Tie the database to ``current``.

        With no record yet (a new database, or one made before #68), records ``current``.
        A different record raises :class:`BindingMismatchError` and is kept, unless
        ``rebind``: then ``current`` replaces it, and the replaced record is returned.
        Returns None when nothing was replaced.
        """
        # One transaction, so that two bridges started at once on a new database cannot
        # both find no record and both go on.
        with self._transaction():
            recorded = self.binding()
            if recorded == current:
                return None
            if recorded is not None and not rebind:
                raise BindingMismatchError(recorded, current)
            self.set_state(
                _BINDING_KEY,
                json.dumps(
                    {
                        "forum_channel_id": current.forum_channel_id,
                        "instance_name": current.instance_name,
                    },
                    sort_keys=True,
                ),
            )
            return recorded

    # --- internals ----------------------------------------------------------

    def _transition(
        self,
        table: str,
        key_column: str,
        key: object,
        allowed: tuple[str, ...],
        assignments: str,
        params: tuple[object, ...],
    ) -> int:
        """Apply ``assignments`` to the row if its state is in ``allowed``; return its attempts."""
        placeholders = ", ".join("?" * len(allowed))
        rows = self._conn.execute(
            f"UPDATE {table} SET {assignments}, updated_at = ? "
            f"WHERE {key_column} = ? AND state IN ({placeholders}) RETURNING attempts",
            (*params, self._timestamp(), key, *allowed),
        ).fetchall()
        if rows:
            return rows[0][0]
        current = self._conn.execute(
            f"SELECT state FROM {table} WHERE {key_column} = ?", (key,)
        ).fetchone()
        found = "is not recorded" if current is None else f"is {current[0]!r}"
        raise InvalidTransitionError(
            f"{table} row {key!r} {found}; the change needs one of {allowed}"
        )

    def _migrate(self) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise StoreError(
                f"database schema version {version} is newer than this program's ({SCHEMA_VERSION})"
            )
        for target in range(version + 1, SCHEMA_VERSION + 1):
            with self._transaction():
                for statement in _MIGRATIONS[target - 1]:
                    self._conn.execute(statement)
                self._conn.execute(f"PRAGMA user_version = {target}")

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _timestamp(self) -> str:
        return self._format(self._now())

    @staticmethod
    def _format(moment: datetime) -> str:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC).isoformat(timespec="milliseconds")
