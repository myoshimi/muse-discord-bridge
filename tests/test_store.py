import hashlib
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone

import pytest

from muse_discord_bridge.store import (
    _MIGRATIONS,
    MAX_ERROR_LENGTH,
    SCHEMA_VERSION,
    Binding,
    BindingMismatchError,
    InboundRecord,
    InvalidTransitionError,
    OutboundRecord,
    Store,
    StoreError,
    text_sha256,
)


class Clock:
    """A clock the tests move by hand."""

    def __init__(self) -> None:
        self.current = datetime(2026, 12, 15, 1, 2, 3, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float = 1) -> None:
        self.current += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "bridge.sqlite3"


@pytest.fixture
def store(db_path, clock):
    with Store(db_path, now=clock) as s:
        yield s


@contextmanager
def raw(db_path) -> Iterator[sqlite3.Connection]:
    """A plain autocommit connection, closed on exit, for looking under the Store."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
    finally:
        conn.close()


# --- opening and migration ---------------------------------------------------


def test_new_database_is_at_current_schema_version(store, db_path):
    store.close()
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 8


def test_new_database_uses_wal(store, db_path):
    store.close()
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_schema_has_the_tables_and_columns_of_the_design(store, db_path):
    store.close()
    with raw(db_path) as conn:

        def columns(table):
            return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]

        assert columns("thread_map") == [
            "discord_thread_id",
            "forum_channel_id",
            "guild_id",
            "thread_title",
            "muse_session_id",
            "status",
            "created_at",
            "updated_at",
            "origin",
            "deleted_at",
            "unsynced_at",
        ]
        assert columns("inbound_messages") == [
            "discord_message_id",
            "discord_thread_id",
            "state",
            "attempts",
            "muse_message_id",
            "last_error",
            "received_at",
            "updated_at",
        ]
        assert columns("outbound_messages") == [
            "muse_message_id",
            "muse_session_id",
            "state",
            "attempts",
            "body",
            "discord_message_ids",
            "last_error",
            "created_at",
            "updated_at",
            "text_sha256",
            "event_key",
        ]
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert {
            "inbound_messages_state",
            "outbound_messages_state",
            "outbound_messages_event",
        } <= indexes


def test_schema_checks_reject_unknown_states(store, db_path):
    store.close()
    with raw(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO thread_map "
                "VALUES (1, 2, 3, 't', 's', 'closed', 'x', 'x', 'discord', NULL, NULL)"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO thread_map "
                "VALUES (1, 2, 3, 't', 's', 'active', 'x', 'x', 'app', NULL, NULL)"
            )
        conn.execute(
            "INSERT INTO thread_map "
            "VALUES (1, 2, 3, 't', 's', 'active', 'x', 'x', 'discord', NULL, NULL)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO inbound_messages VALUES (10, 1, 'done', 0, NULL, NULL, 'x', 'x')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO outbound_messages "
                "VALUES ('m', 's', 'sent', 0, NULL, NULL, NULL, 'x', 'x', NULL, NULL)"
            )


def test_foreign_keys_are_enforced(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.accept_inbound(10, thread_id=999)


def test_reopening_keeps_data_and_version(db_path, clock):
    with Store(db_path, now=clock) as first:
        mapping = first.ensure_thread(thread_id=1, forum_channel_id=2, guild_id=3, title="t")
    with Store(db_path, now=clock) as second:
        assert second.get_thread(1) == mapping
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_creates_missing_parent_directory(tmp_path, clock):
    path = tmp_path / "nested" / "dir" / "bridge.sqlite3"
    with Store(path, now=clock):
        pass
    assert path.exists()


def test_accepts_a_string_path(tmp_path, clock):
    path = tmp_path / "bridge.sqlite3"
    with Store(str(path), now=clock) as s:
        s.ensure_thread(thread_id=1, forum_channel_id=2, guild_id=3, title="t")
    assert path.exists()


def test_in_memory_database_works(clock):
    with Store(":memory:", now=clock) as s:
        s.ensure_thread(thread_id=1, forum_channel_id=2, guild_id=3, title="t")
        assert s.get_thread(1) is not None


def test_database_from_a_newer_version_is_refused(db_path, clock):
    with raw(db_path) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(StoreError, match="newer"):
        Store(db_path, now=clock)


def test_a_version_1_database_is_raised_to_the_current_version_keeping_its_rows(db_path, clock):
    with raw(db_path) as conn:
        for statement in _MIGRATIONS[0]:
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 1")
        conn.execute("INSERT INTO thread_map VALUES (1, 2, 3, 't', 's', 'active', 'x', 'x')")
        conn.execute(
            "INSERT INTO outbound_messages VALUES "
            "('m', 's', 'posted', 1, NULL, '[7, 8]', NULL, 'x', 'x')"
        )
    with Store(db_path, now=clock) as s:
        record = s.get_outbound("m")
    assert (record.state, record.discord_message_ids, record.text_sha256) == (
        "posted",
        [7, 8],
        None,
    )
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def _schema(db_path):
    with raw(db_path) as conn:
        return sorted(
            conn.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )


def test_a_version_2_database_gets_the_indexes_keeping_its_rows(db_path, clock):
    with raw(db_path) as conn:
        for version in range(2):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 2")
        conn.execute("INSERT INTO thread_map VALUES (1, 2, 3, 't', 's', 'active', 'x', 'x')")
        conn.execute("INSERT INTO inbound_messages VALUES (9, 1, 'sent', 1, NULL, NULL, 'x', 'x')")
    with Store(db_path, now=clock) as s:
        assert s.has_sent_inbound(1)
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 8
    assert any(name == "inbound_messages_thread_updated" for _, name, _ in _schema(db_path))


def test_a_migrated_database_has_the_same_schema_as_a_new_one(tmp_path, clock):
    fresh = tmp_path / "fresh.db"
    Store(fresh, now=clock).close()
    old = tmp_path / "old.db"
    with raw(old) as conn:
        for version in range(2):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 2")
    Store(old, now=clock).close()
    assert _schema(old) == _schema(fresh)


def _plan(db_path, sql, params=()):
    with raw(db_path) as conn:
        rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return " | ".join(row[3] for row in rows)


def test_idle_sweep_lookups_use_indexes(store, db_path):
    store.close()
    inbound = _plan(
        db_path,
        "SELECT MAX(updated_at) FROM inbound_messages WHERE discord_thread_id = ?",
        (1,),
    )
    outbound = _plan(
        db_path,
        "SELECT MAX(updated_at) FROM outbound_messages WHERE muse_session_id = ?",
        ("s",),
    )
    sent = _plan(
        db_path,
        "SELECT 1 FROM inbound_messages WHERE discord_thread_id = ? AND state = 'sent' LIMIT 1",
        (1,),
    )
    exists = _plan(
        db_path,
        "SELECT 1 FROM inbound_messages WHERE discord_thread_id = ? "
        "AND state IN ('sent', 'unknown')",
        (1,),
    )
    for plan in (inbound, outbound, sent, exists):
        assert "USING" in plan and "INDEX" in plan and "SCAN" not in plan, plan


@pytest.mark.parametrize("with_synced", [False, True])
def test_the_sweep_query_itself_never_scans_the_message_tables(store, db_path, with_synced):
    condition, params = store._subscribable_condition(timedelta(hours=1), with_synced)
    store.close()
    plan = _plan(db_path, f"SELECT 1 FROM thread_map AS t WHERE {condition}", params)
    assert "SCAN i" not in plan and "SCAN o" not in plan, plan
    assert "SCAN inbound_messages" not in plan and "SCAN outbound_messages" not in plan, plan


# --- thread_map --------------------------------------------------------------


def add_thread(store, thread_id=100, title="title"):
    return store.ensure_thread(thread_id=thread_id, forum_channel_id=200, guild_id=300, title=title)


def test_ensure_thread_creates_an_active_mapping_with_a_uuid4_session(store):
    mapping = add_thread(store)
    assert mapping.thread_id == 100
    assert mapping.forum_channel_id == 200
    assert mapping.guild_id == 300
    assert mapping.title == "title"
    assert mapping.status == "active"
    assert uuid.UUID(mapping.session_id).version == 4
    assert mapping.created_at == mapping.updated_at == "2026-12-15T01:02:03.000+00:00"


def test_ensure_thread_is_idempotent(store, clock):
    first = add_thread(store)
    clock.advance()
    assert add_thread(store) == first


def test_ensure_thread_updates_a_changed_title(store, clock):
    first = add_thread(store, title="old")
    clock.advance()
    second = add_thread(store, title="new")
    assert second.title == "new"
    assert second.session_id == first.session_id
    assert second.created_at == first.created_at
    assert second.updated_at == "2026-12-15T01:02:04.000+00:00"
    assert store.get_thread(100) == second


def test_each_thread_gets_its_own_session(store):
    assert add_thread(store, 1).session_id != add_thread(store, 2).session_id


def test_get_thread_returns_none_when_unmapped(store):
    assert store.get_thread(100) is None


def test_get_thread_by_session(store):
    mapping = add_thread(store)
    assert store.get_thread_by_session(mapping.session_id) == mapping
    assert store.get_thread_by_session("no-such-session") is None


def test_set_thread_status_and_active_threads(store, clock):
    a = add_thread(store, 1)
    b = add_thread(store, 2)
    c = add_thread(store, 3)
    clock.advance()
    store.set_thread_status(2, "archived")
    assert store.get_thread(2).status == "archived"
    assert store.get_thread(2).updated_at == "2026-12-15T01:02:04.000+00:00"
    assert store.active_threads() == [a, c]
    store.set_thread_status(2, "active")
    assert [m.thread_id for m in store.active_threads()] == [1, 2, 3]
    assert b.session_id == store.get_thread(2).session_id


def test_set_thread_status_rejects_an_unknown_status(store):
    add_thread(store)
    with pytest.raises(ValueError):
        store.set_thread_status(100, "closed")


def test_set_thread_status_of_an_unmapped_thread_raises(store):
    with pytest.raises(InvalidTransitionError):
        store.set_thread_status(100, "archived")


def test_timestamps_are_utc_even_for_other_offsets(db_path):
    tokyo = timezone(timedelta(hours=9))
    with Store(db_path, now=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=tokyo)) as s:
        assert add_thread(s).created_at == "2026-12-15T01:00:00.000+00:00"


# --- inbound_messages --------------------------------------------------------


@pytest.fixture
def thread(store):
    return add_thread(store)


def test_accept_inbound_records_a_pending_message(store, thread):
    assert store.accept_inbound(10, thread.thread_id) is True
    assert store.get_inbound(10) == InboundRecord(
        message_id=10,
        thread_id=thread.thread_id,
        state="pending",
        attempts=0,
        muse_message_id=None,
        last_error=None,
    )


def test_accept_inbound_twice_is_ignored_and_keeps_the_state(store, thread):
    store.accept_inbound(10, thread.thread_id)
    store.mark_inbound_sending(10)
    store.mark_inbound_sent(10, "muse-1")
    assert store.accept_inbound(10, thread.thread_id) is False
    assert store.get_inbound(10).state == "sent"


def test_get_inbound_returns_none_for_an_unknown_message(store):
    assert store.get_inbound(10) is None


def test_sending_then_sent_keeps_the_muse_message_id(store, thread):
    store.accept_inbound(10, thread.thread_id)
    assert store.mark_inbound_sending(10) == 1
    assert store.get_inbound(10).state == "sending"
    store.mark_inbound_sent(10, "muse-1")
    record = store.get_inbound(10)
    assert (record.state, record.attempts, record.muse_message_id) == ("sent", 1, "muse-1")


def test_sent_without_a_muse_message_id(store, thread):
    store.accept_inbound(10, thread.thread_id)
    store.mark_inbound_sending(10)
    store.mark_inbound_sent(10, None)
    assert store.get_inbound(10).state == "sent"
    assert store.get_inbound(10).muse_message_id is None


def test_retry_returns_to_pending_and_counts_attempts(store, thread):
    store.accept_inbound(10, thread.thread_id)
    store.mark_inbound_sending(10)
    store.mark_inbound_retry(10, "not connected to the Muse")
    record = store.get_inbound(10)
    assert (record.state, record.last_error) == ("pending", "not connected to the Muse")
    assert store.mark_inbound_sending(10) == 2


def test_failed_after_sending(store, thread):
    store.accept_inbound(10, thread.thread_id)
    store.mark_inbound_sending(10)
    store.mark_inbound_failed(10, "status 400")
    record = store.get_inbound(10)
    assert (record.state, record.last_error) == ("failed", "status 400")


def test_failed_while_pending(store, thread):
    # e.g. the Discord message was deleted before it could be read again at startup
    store.accept_inbound(10, thread.thread_id)
    store.mark_inbound_failed(10, "message deleted")
    assert store.get_inbound(10).state == "failed"


def test_unknown_after_sending(store, thread):
    store.accept_inbound(10, thread.thread_id)
    store.mark_inbound_sending(10)
    store.mark_inbound_unknown(10, "ack timed out")
    record = store.get_inbound(10)
    assert (record.state, record.last_error) == ("unknown", "ack timed out")


@pytest.mark.parametrize(
    ("prepare", "change"),
    [
        ([], lambda s: s.mark_inbound_sent(10, "m")),
        ([], lambda s: s.mark_inbound_retry(10, "e")),
        ([], lambda s: s.mark_inbound_unknown(10, "e")),
        (["sending"], lambda s: s.mark_inbound_sending(10)),
        (["sending", "sent"], lambda s: s.mark_inbound_sending(10)),
        (["sending", "sent"], lambda s: s.mark_inbound_failed(10, "e")),
        (["sending", "unknown"], lambda s: s.mark_inbound_sending(10)),
        (["failed"], lambda s: s.mark_inbound_retry(10, "e")),
    ],
)
def test_invalid_inbound_transitions_raise(store, thread, prepare, change):
    store.accept_inbound(10, thread.thread_id)
    steps = {
        "sending": lambda: store.mark_inbound_sending(10),
        "sent": lambda: store.mark_inbound_sent(10, "m"),
        "unknown": lambda: store.mark_inbound_unknown(10, "e"),
        "failed": lambda: store.mark_inbound_failed(10, "e"),
    }
    for step in prepare:
        steps[step]()
    before = store.get_inbound(10)
    with pytest.raises(InvalidTransitionError):
        change(store)
    assert store.get_inbound(10) == before


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.mark_inbound_sending(10),
        lambda s: s.mark_inbound_sent(10, "m"),
        lambda s: s.mark_inbound_retry(10, "e"),
        lambda s: s.mark_inbound_failed(10, "e"),
        lambda s: s.mark_inbound_unknown(10, "e"),
    ],
)
def test_changing_an_unknown_inbound_message_raises(store, change):
    with pytest.raises(InvalidTransitionError):
        change(store)


def test_stored_errors_are_truncated(store, thread):
    store.accept_inbound(10, thread.thread_id)
    store.mark_inbound_failed(10, "x" * 2000)
    assert len(store.get_inbound(10).last_error) == MAX_ERROR_LENGTH == 500


def test_recover_interrupted_turns_sending_into_unknown(store, thread):
    for message_id in (10, 11, 12, 13):
        store.accept_inbound(message_id, thread.thread_id)
    store.mark_inbound_sending(10)
    store.mark_inbound_sending(11)
    store.mark_inbound_sending(12)
    store.mark_inbound_sent(12, "m")
    recovered = store.recover_interrupted()
    assert [(r.message_id, r.thread_id, r.state) for r in recovered] == [
        (10, thread.thread_id, "unknown"),
        (11, thread.thread_id, "unknown"),
    ]
    assert [store.get_inbound(i).state for i in (10, 11, 12, 13)] == [
        "unknown",
        "unknown",
        "sent",
        "pending",
    ]
    assert store.get_inbound(10).last_error
    assert store.recover_interrupted() == []


def test_pending_inbound_is_ordered_by_message_id(store):
    a = add_thread(store, 1)
    b = add_thread(store, 2)
    store.accept_inbound(30, a.thread_id)
    store.accept_inbound(10, b.thread_id)
    store.accept_inbound(20, a.thread_id)
    store.accept_inbound(40, b.thread_id)
    store.mark_inbound_sending(40)
    assert [(r.message_id, r.thread_id) for r in store.pending_inbound()] == [
        (10, 2),
        (20, 1),
        (30, 1),
    ]


# --- outbound_messages -------------------------------------------------------


def test_version_7_outbound_keys_are_preserved_and_do_not_own_other_sessions(db_path):
    with raw(db_path) as conn:
        for migration in _MIGRATIONS[:7]:
            for statement in migration:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 7")
        conn.execute(
            "INSERT INTO thread_map VALUES (1, 2, 3, 't', 's', 'active', 'x', 'x', "
            "'discord', NULL, NULL)"
        )
        conn.execute(
            "INSERT INTO outbound_messages VALUES "
            "('a', 's', 'pending', 1, 'old', '[7]', '503', 'x', 'x', NULL), "
            "('user:a', 's', 'posted', 0, NULL, '[8]', NULL, 'x', 'x', 'old-hash')"
        )
        old = conn.execute("SELECT * FROM outbound_messages ORDER BY rowid").fetchall()
    with Store(db_path) as store:
        assert store.accept_outbound("a", "s", "replay") is None
        assert store.accept_outbound("a", "s", "replay", user=True) is None
        [pending] = store.pending_outbound()
        assert (pending.muse_message_id, pending.discord_message_ids) == ("a", [7])
        assert store.find_outbound("a", "s", user=True).text_sha256 == "old-hash"
        assert store.find_outbound("user:a", "s") is None
        prefixed = store.accept_outbound("user:a", "s", "actually an assistant")
        assert not prefixed.muse_message_id.startswith("user:")
        other = add_thread(store, 2).session_id
        duplicate = store.accept_outbound("a", other, "another chat")
        assert duplicate.muse_message_id != "a"
        # A genuine wire ID may even equal an alternative storage key, in its own chat.
        lookalike = store.accept_outbound(duplicate.muse_message_id, other, "different message")
        assert lookalike.muse_message_id != duplicate.muse_message_id
    with raw(db_path) as conn:
        rows = conn.execute("SELECT * FROM outbound_messages ORDER BY rowid LIMIT 2").fetchall()
        assert rows == [(*row, None) for row in old]
    with Store(db_path) as store:
        assert store.find_outbound("a", other) == duplicate
        assert store.find_outbound(duplicate.muse_message_id, other) == lookalike
        assert store.find_outbound("user:a", "s") == prefixed
        assert store.accept_outbound("user:a", "s", "replay") is None


def test_an_assistant_id_with_the_reserved_prefix_does_not_take_a_users_key(store, thread):
    session = thread.session_id
    reply = store.accept_outbound("user:id", session, "assistant")
    user = store.accept_outbound("id", session, "user", user=True)
    assert user.muse_message_id == "user:id"
    assert store.find_outbound("user:id", session) == reply
    assert store.find_outbound("id", session, user=True) == user


def test_accept_outbound_records_a_pending_reply(store, thread):
    record = store.accept_outbound("muse-1", thread.session_id, "hello")
    assert record == OutboundRecord(
        muse_message_id="muse-1",
        session_id=thread.session_id,
        state="pending",
        attempts=0,
        body="hello",
        discord_message_ids=[],
        last_error=None,
    )
    assert store.get_outbound("muse-1") == record


def test_get_outbound_returns_none_for_an_unknown_reply(store):
    assert store.get_outbound("muse-1") is None


def test_accept_outbound_for_an_unmapped_session_violates_the_foreign_key(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.accept_outbound("muse-1", "no-such-session", "hello")


def test_accept_outbound_drops_a_reply_that_is_still_pending(store, thread):
    # A worker may be posting it right now; handing it out again would post it twice.
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.mark_outbound_retry("muse-1", "503")
    assert store.accept_outbound("muse-1", thread.session_id, "hello (replayed)") is None
    record = store.get_outbound("muse-1")
    assert (record.state, record.attempts, record.body) == ("pending", 1, "hello")


def test_accept_outbound_drops_a_posted_reply(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.mark_outbound_posted("muse-1", [1, 2])
    assert store.accept_outbound("muse-1", thread.session_id, "hello") is None
    assert store.get_outbound("muse-1").state == "posted"


def test_accept_outbound_drops_a_failed_reply(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.mark_outbound_failed("muse-1", "403 Forbidden")
    assert store.accept_outbound("muse-1", thread.session_id, "hello") is None


def test_posted_keeps_the_discord_ids_and_drops_the_body(store, thread):
    big = 2**63 - 1  # snowflakes use the full 64-bit range
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.mark_outbound_posted("muse-1", [big, 5])
    record = store.get_outbound("muse-1")
    assert (record.state, record.body, record.discord_message_ids) == ("posted", None, [big, 5])


def test_text_sha256_is_the_hex_sha256_of_the_utf8_text():
    assert text_sha256("本文") == hashlib.sha256("本文".encode()).hexdigest()


def test_posted_keeps_a_hash_of_the_body_it_drops(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "hello")
    assert store.get_outbound("muse-1").text_sha256 is None
    store.mark_outbound_posted("muse-1", [1])
    assert store.get_outbound("muse-1").text_sha256 == text_sha256("hello")


def test_an_edit_of_a_posted_reply_replaces_its_chunks_and_hash(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.mark_outbound_posted("muse-1", [1, 2])
    store.record_outbound_edit("muse-1", [1, 2, 3], text_sha256("hello, world"))
    record = store.get_outbound("muse-1")
    assert (record.state, record.body, record.discord_message_ids, record.text_sha256) == (
        "posted",
        None,
        [1, 2, 3],
        text_sha256("hello, world"),
    )


@pytest.mark.parametrize("finish", ["failed", None, "pending"])
def test_only_a_posted_reply_can_be_edited(store, thread, finish):
    if finish is not None:
        store.accept_outbound("muse-1", thread.session_id, "hello")
        if finish == "failed":
            store.mark_outbound_failed("muse-1", "e")
    before = store.get_outbound("muse-1")
    with pytest.raises(InvalidTransitionError):
        store.record_outbound_edit("muse-1", [1], text_sha256("x"))
    assert store.get_outbound("muse-1") == before


def test_retry_counts_attempts_and_stays_pending(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "hello")
    assert store.mark_outbound_retry("muse-1", "503") == 1
    assert store.mark_outbound_retry("muse-1", "x" * 2000) == 2
    record = store.get_outbound("muse-1")
    assert (record.state, record.body) == ("pending", "hello")
    assert len(record.last_error) == MAX_ERROR_LENGTH


def test_failed_drops_the_body(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.mark_outbound_failed("muse-1", "403 Forbidden")
    record = store.get_outbound("muse-1")
    assert (record.state, record.body, record.last_error) == ("failed", None, "403 Forbidden")


@pytest.mark.parametrize("finish", ["posted", "failed", None])
@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.mark_outbound_posted("muse-1", [1]),
        lambda s: s.mark_outbound_posted("muse-1"),
        lambda s: s.record_outbound_chunk("muse-1", 1),
        lambda s: s.mark_outbound_retry("muse-1", "e"),
        lambda s: s.mark_outbound_failed("muse-1", "e"),
    ],
)
def test_invalid_outbound_transitions_raise(store, thread, finish, change):
    if finish is not None:
        store.accept_outbound("muse-1", thread.session_id, "hello")
        if finish == "posted":
            store.mark_outbound_posted("muse-1", [1])
        else:
            store.mark_outbound_failed("muse-1", "e")
    before = store.get_outbound("muse-1")
    with pytest.raises(InvalidTransitionError):
        change(store)
    assert store.get_outbound("muse-1") == before


def test_recorded_chunks_show_how_far_a_split_reply_got(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "long reply")
    store.record_outbound_chunk("muse-1", 501)
    store.record_outbound_chunk("muse-1", 502)
    store.mark_outbound_retry("muse-1", "503")
    record = store.pending_outbound()[0]
    assert (record.state, record.body, record.discord_message_ids) == (
        "pending",
        "long reply",
        [501, 502],
    )


def test_posted_without_ids_keeps_the_recorded_chunks(store, thread):
    big = 2**63 - 1
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.record_outbound_chunk("muse-1", 501)
    store.record_outbound_chunk("muse-1", big)
    store.mark_outbound_posted("muse-1")
    record = store.get_outbound("muse-1")
    assert (record.state, record.body, record.discord_message_ids) == ("posted", None, [501, big])


def test_posted_with_ids_that_extend_the_recorded_chunks(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.record_outbound_chunk("muse-1", 501)
    store.mark_outbound_posted("muse-1", [501, 502])
    assert store.get_outbound("muse-1").discord_message_ids == [501, 502]


def test_posted_with_ids_that_contradict_the_recorded_chunks_raises(store, thread):
    store.accept_outbound("muse-1", thread.session_id, "hello")
    store.record_outbound_chunk("muse-1", 501)
    before = store.get_outbound("muse-1")
    with pytest.raises(ValueError):
        store.mark_outbound_posted("muse-1", [999, 502])
    assert store.get_outbound("muse-1") == before


def test_pending_outbound_is_ordered_by_creation_time(store, clock):
    thread = add_thread(store)
    clock.advance(10)
    store.accept_outbound("later", thread.session_id, "2")
    clock.advance(-5)  # the wall clock stepped back
    store.accept_outbound("earlier", thread.session_id, "1")
    assert [r.muse_message_id for r in store.pending_outbound()] == ["earlier", "later"]


def test_pending_outbound_is_in_arrival_order(store):
    a = add_thread(store, 1)
    b = add_thread(store, 2)
    store.accept_outbound("z", a.session_id, "1")
    store.accept_outbound("a", b.session_id, "2")
    store.accept_outbound("m", a.session_id, "3")
    store.accept_outbound("posted", a.session_id, "4")
    store.mark_outbound_posted("posted", [1])
    store.mark_outbound_retry("z", "503")
    assert [(r.muse_message_id, r.body) for r in store.pending_outbound()] == [
        ("z", "1"),
        ("a", "2"),
        ("m", "3"),
    ]


# --- subscribable threads ----------------------------------------------------


def test_subscribable_threads_need_a_message_that_may_have_reached_the_muse(store):
    states = {
        1: [],
        2: ["pending"],
        3: ["failed"],
        4: ["sending"],
        5: ["sent"],
        6: ["unknown"],
        7: ["failed", "sent", "sent"],
    }
    message_id = 1000
    for thread_id, wanted in states.items():
        add_thread(store, thread_id)
        for state in wanted:
            message_id += 1
            store.accept_inbound(message_id, thread_id)
            if state == "pending":
                continue
            if state == "failed":
                store.mark_inbound_failed(message_id, "e")
                continue
            store.mark_inbound_sending(message_id)
            if state == "sent":
                store.mark_inbound_sent(message_id, "m")
            elif state == "unknown":
                store.mark_inbound_unknown(message_id, "e")
    assert [m.thread_id for m in store.subscribable_threads()] == [5, 6, 7]
    store.set_thread_status(6, "archived")
    assert [m.thread_id for m in store.subscribable_threads()] == [5, 7]
    assert store.subscribable_threads()[0] == store.get_thread(5)


# --- the last message seen per thread ----------------------------------------


def test_last_inbound_ids_gives_each_threads_newest_message_in_any_state(store):
    # Startup reads each thread's history after this ID (issue #13).
    add_thread(store, 1)
    add_thread(store, 2)
    add_thread(store, 3)  # nothing recorded
    store.accept_inbound(1001, 1)
    store.accept_inbound(1005, 1)
    store.mark_inbound_failed(1005, "e")
    store.accept_inbound(1003, 1)
    store.accept_inbound(2001, 2)
    store.set_thread_status(2, "archived")

    assert store.last_inbound_ids() == {1: 1005, 2: 2001}


# --- threads the startup backfill left unread (#48) ----------------------------


def test_backfill_cursors_are_the_last_inbound_ids_without_unread_threads(store):
    add_thread(store, 1)
    store.accept_inbound(1001, 1)

    assert store.backfill_cursors(timedelta(hours=24)) == {1: 1001}


def test_an_unread_threads_old_cursor_wins_over_a_newer_message(store):
    # A live post moved MAX past the posts the backfill left unread.
    add_thread(store, 1)
    add_thread(store, 2)
    store.accept_inbound(1001, 1)
    store.accept_inbound(2001, 2)
    store.record_backfill_unread({1: 1001})
    store.accept_inbound(1009, 1)  # a live post

    assert store.last_inbound_ids() == {1: 1009, 2: 2001}
    assert store.backfill_cursors(timedelta(hours=24)) == {1: 1001, 2: 2001}


def test_recording_unread_keeps_the_smaller_cursor(store):
    store.record_backfill_unread({1: 500})
    store.record_backfill_unread({1: 900, 2: 700})
    store.record_backfill_unread({2: 600})

    assert store.backfill_cursors(timedelta(hours=24)) == {1: 500, 2: 600}


def test_clearing_a_thread_drops_its_unread_cursor(store):
    add_thread(store, 1)
    store.accept_inbound(1009, 1)
    store.record_backfill_unread({1: 500})
    store.clear_backfill_unread(1)
    store.clear_backfill_unread(99)  # nothing recorded: fine

    assert store.backfill_cursors(timedelta(hours=24)) == {1: 1009}


def test_an_unread_cursor_older_than_the_age_bound_is_dropped(store, clock):
    # Everything it could still read is older than the bound by now.
    add_thread(store, 1)
    store.accept_inbound(1009, 1)
    store.record_backfill_unread({1: 500})
    clock.advance(25 * 3600)
    store.record_backfill_unread({2: 800})

    assert store.backfill_cursors(timedelta(hours=24)) == {1: 1009, 2: 800}
    clock.advance(25 * 3600)
    assert store.backfill_cursors(timedelta(hours=24)) == {1: 1009}


def test_a_version_3_database_gets_the_unread_table_keeping_its_rows(db_path, clock):
    with raw(db_path) as conn:
        for version in range(3):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 3")
        conn.execute("INSERT INTO thread_map VALUES (1, 2, 3, 't', 's', 'active', 'x', 'x')")
        conn.execute("INSERT INTO inbound_messages VALUES (9, 1, 'sent', 1, NULL, NULL, 'x', 'x')")
    with Store(db_path, now=clock) as s:
        assert s.backfill_cursors(timedelta(hours=1)) == {1: 9}
        s.record_backfill_unread({1: 5})
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 8


def test_a_version_3_database_has_the_same_schema_as_a_new_one(tmp_path, clock):
    fresh = tmp_path / "fresh.db"
    Store(fresh, now=clock).close()
    old = tmp_path / "old.db"
    with raw(old) as conn:
        for version in range(3):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 3")
    Store(old, now=clock).close()
    assert _schema(old) == _schema(fresh)


def add_message(store: Store, thread_id: int, message_id: int, state: str) -> None:
    """Record a Discord message of the thread and take it to ``state``."""
    store.accept_inbound(message_id, thread_id)
    if state == "pending":
        return
    if state == "failed":
        store.mark_inbound_failed(message_id, "e")
        return
    store.mark_inbound_sending(message_id)
    if state == "sent":
        store.mark_inbound_sent(message_id, "m")
    elif state == "unknown":
        store.mark_inbound_unknown(message_id, "e")


def test_is_subscribable_agrees_with_subscribable_threads(store):
    add_thread(store, 1)
    add_thread(store, 2)
    add_message(store, 2, 1001, "unknown")

    assert store.is_subscribable(1) is False
    assert store.is_subscribable(2) is True
    assert store.is_subscribable(3) is False  # not mapped
    store.set_thread_status(2, "archived")
    assert store.is_subscribable(2) is False


def test_has_sent_inbound_needs_an_acknowledged_message(store):
    # An acknowledged send proves the side chat exists; an unknown one does not.
    add_thread(store, 1)
    add_message(store, 1, 1001, "unknown")
    add_message(store, 1, 1002, "failed")
    assert store.has_sent_inbound(1) is False

    add_message(store, 1, 1003, "sent")
    assert store.has_sent_inbound(1) is True
    assert store.has_sent_inbound(2) is False


def test_idle_threads_are_not_subscribable(store, clock):
    # Activity is the latest change to a post or a reply of the thread.
    for thread_id in (1, 2, 3):
        add_thread(store, thread_id)
        add_message(store, thread_id, 1000 + thread_id, "sent")
    clock.advance(3600)
    add_message(store, 2, 2002, "pending")  # a newer post
    store.accept_outbound("a-3", store.get_thread(3).session_id, "返答")  # a newer reply
    clock.advance(1800)
    idle = timedelta(hours=1)

    assert [m.thread_id for m in store.subscribable_threads(idle_after=idle)] == [2, 3]
    assert [m.thread_id for m in store.subscribable_threads()] == [1, 2, 3]
    assert store.is_subscribable(1, idle_after=idle) is False
    assert store.is_subscribable(2, idle_after=idle) is True
    assert store.is_subscribable(1) is True


def test_a_thread_active_exactly_at_the_limit_is_not_idle(store, clock):
    add_thread(store, 1)
    add_message(store, 1, 1001, "sent")
    clock.advance(3600)

    assert store.is_subscribable(1, idle_after=timedelta(hours=1)) is True
    clock.advance(0.001)
    assert store.is_subscribable(1, idle_after=timedelta(hours=1)) is False


def test_a_post_sent_long_after_it_was_taken_counts_from_the_send(store, clock):
    # A post left pending while the bridge was down is sent at the next start; the
    # subscription opened then must not be closed at once as idle.
    add_thread(store, 1)
    store.accept_inbound(1001, 1)
    clock.advance(10 * 3600)
    store.mark_inbound_sending(1001)
    store.mark_inbound_sent(1001, "m")

    assert store.is_subscribable(1, idle_after=timedelta(hours=1)) is True


def test_a_reply_posted_long_after_it_came_counts_from_the_post(store, clock):
    add_thread(store, 1)
    add_message(store, 1, 1001, "sent")
    store.accept_outbound("a-1", store.get_thread(1).session_id, "返答")
    clock.advance(10 * 3600)
    store.mark_outbound_posted("a-1")

    assert store.is_subscribable(1, idle_after=timedelta(hours=1)) is True


def test_text_sha256_ignores_whitespace_only_differences():
    assert text_sha256("a  b \n\n\n\nc") == text_sha256("a b\n\nc")
    assert text_sha256("a b\n\nc") != text_sha256("a b\n\nd")


# --- telling our own sends from a person's messages (#17) ---------------------------------


def _inbound(store, message_id, state, muse_id=None, thread_id=100):
    add_thread(store, thread_id)
    store.accept_inbound(message_id, thread_id)
    if state == "pending":
        return
    store.mark_inbound_sending(message_id)
    if state == "sent":
        store.mark_inbound_sent(message_id, muse_id)
    elif state == "unknown":
        store.mark_inbound_unknown(message_id, "x")


def test_is_own_muse_message_matches_an_acknowledged_id_of_that_session_only(store):
    _inbound(store, 1, "sent", "muse-1")
    session = store.get_thread(100).session_id
    assert store.is_own_muse_message(session, "muse-1") is True
    assert store.is_own_muse_message(session, "muse-2") is False
    assert store.is_own_muse_message("another-session", "muse-1") is False


@pytest.mark.parametrize(
    ("state", "muse_id", "expected"),
    [
        ("sent", "muse-1", False),
        ("sent", None, True),
        ("unknown", None, True),
        ("sending", None, True),
        ("pending", None, False),
    ],
)
def test_has_unidentified_send(store, state, muse_id, expected):
    _inbound(store, 1, state, muse_id)
    assert store.has_unidentified_send(store.get_thread(100).session_id) is expected


def test_an_old_unidentified_send_stops_blocking_after_ten_minutes(store, clock):
    _inbound(store, 1, "unknown")
    _inbound(store, 2, "sent", None)
    session = store.get_thread(100).session_id
    assert store.has_unidentified_send(session) is True
    clock.advance(11 * 60)
    assert store.has_unidentified_send(session) is False


def test_a_send_still_in_flight_blocks_however_old(store, clock):
    _inbound(store, 1, "sending")
    clock.advance(3600)
    assert store.has_unidentified_send(store.get_thread(100).session_id) is True


# --- bridge_state ------------------------------------------------------------


def test_a_state_value_is_none_until_set_and_then_replaced(store):
    assert store.get_state("bot_avatar") is None
    store.set_state("bot_avatar", "900:aaaa")
    store.set_state("bot_avatar", "900:bbbb")
    store.set_state("webhook_avatar", "7000:aaaa")
    assert store.get_state("bot_avatar") == "900:bbbb"
    assert store.get_state("webhook_avatar") == "7000:aaaa"


def test_a_state_value_outlives_the_process(db_path, clock):
    with Store(db_path, now=clock) as s:
        s.set_state("bot_avatar", "900:aaaa")
    with Store(db_path, now=clock) as s:
        assert s.get_state("bot_avatar") == "900:aaaa"


def test_the_thread_title_applied_is_kept_as_a_hash_per_thread(db_path, clock):
    # #76: what a thread was last renamed to, so a restart does not rename it again. Only a
    # hash: titles are what people and Muse wrote.
    with Store(db_path, now=clock) as s:
        assert s.applied_thread_title_sha256(1000) is None
        s.record_applied_thread_title(1000, "旅行の計画")
        s.record_applied_thread_title(2000, "献立")
        s.record_applied_thread_title(1000, "旅行の計画 (改)")
    with Store(db_path, now=clock) as s:
        assert s.applied_thread_title_sha256(1000) == text_sha256("旅行の計画 (改)")
        assert s.applied_thread_title_sha256(2000) == text_sha256("献立")
        assert s.applied_thread_title_sha256(3000) is None
    with raw(db_path) as conn:
        values = [row[0] for row in conn.execute("SELECT value FROM bridge_state")]
    assert not any("旅行" in value or "献立" in value for value in values)


def test_a_version_4_database_gets_the_state_table_keeping_its_rows(db_path, clock):
    with raw(db_path) as conn:
        for version in range(4):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 4")
        conn.execute("INSERT INTO backfill_unread VALUES (1, 5, 'x')")
    with Store(db_path, now=clock) as s:
        s.set_state("bot_avatar", "900:aaaa")
        assert s.get_state("bot_avatar") == "900:aaaa"
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 8
        assert conn.execute("SELECT * FROM backfill_unread").fetchall() == [(1, 5, "x")]


def test_a_version_4_database_has_the_same_schema_as_a_new_one(tmp_path, clock):
    fresh = tmp_path / "fresh.db"
    Store(fresh, now=clock).close()
    old = tmp_path / "old.db"
    with raw(old) as conn:
        for version in range(4):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 4")
    Store(old, now=clock).close()
    assert _schema(old) == _schema(fresh)


# --- replies that may have been lost while the bridge was down (#64) -----------------------


def test_a_version_5_database_gets_the_warning_table_keeping_its_rows(db_path, clock):
    with raw(db_path) as conn:
        for version in range(5):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 5")
        conn.execute("INSERT INTO thread_map VALUES (1, 2, 3, 't', 's', 'active', 'x', 'x')")
        conn.execute(
            "INSERT INTO inbound_messages VALUES (9, 1, 'sent', 1, 'm', NULL, ?, ?)",
            (Store._format(clock()), Store._format(clock())),
        )
    with Store(db_path, now=clock) as s:
        assert [r.message_id for r in s.claim_missing_replies(within=timedelta(hours=1))] == [9]
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 8


def test_a_version_5_database_has_the_same_schema_as_a_new_one(tmp_path, clock):
    fresh = tmp_path / "fresh.db"
    Store(fresh, now=clock).close()
    old = tmp_path / "old.db"
    with raw(old) as conn:
        for version in range(5):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 5")
    Store(old, now=clock).close()
    assert _schema(old) == _schema(fresh)


DAY = timedelta(hours=24)


def claimed(store: Store) -> list[int]:
    return [record.message_id for record in store.claim_missing_replies(within=DAY)]


def test_the_newest_sent_post_with_no_reply_since_is_claimed_once(store, clock):
    _inbound(store, 1, "sent", "muse-1")
    clock.advance()
    _inbound(store, 2, "sent", "muse-2")

    assert claimed(store) == [2]  # only the newest of the thread
    assert claimed(store) == []  # recorded: a restart does not warn again


def test_a_reply_recorded_after_the_send_means_nothing_was_lost(store, clock):
    _inbound(store, 1, "sent", "muse-1")
    session = store.get_thread(100).session_id
    store.accept_outbound("assistant-msg-1", session, "返答")

    assert claimed(store) == []


def test_a_reply_recorded_before_the_send_does_not_count(store, clock):
    session = add_thread(store).session_id
    store.accept_outbound("assistant-msg-0", session, "前の返答")
    clock.advance()
    _inbound(store, 1, "sent", "muse-1")

    assert claimed(store) == [1]


def test_a_message_typed_in_the_muse_app_is_not_a_reply(store, clock):
    _inbound(store, 1, "sent", "muse-1")
    session = store.get_thread(100).session_id
    clock.advance()
    store.accept_outbound("muse-9", session, "> アプリから", user=True)

    assert claimed(store) == [1]


@pytest.mark.parametrize("state", ["pending", "sending", "failed", "unknown"])
def test_only_a_sent_post_is_claimed(store, state):
    # unknown and failed posts got their warning when they became so.
    add_thread(store)
    add_message(store, 100, 1, state)

    assert claimed(store) == []


def test_an_older_sent_post_is_claimed_when_newer_ones_were_not_sent(store, clock):
    _inbound(store, 1, "sent", "muse-1")
    clock.advance()
    add_message(store, 100, 2, "failed")

    assert claimed(store) == [1]


def test_a_post_sent_longer_ago_than_the_window_is_not_claimed(store, clock):
    _inbound(store, 1, "sent", "muse-1")
    clock.advance(24 * 3600 + 1)

    assert claimed(store) == []


def test_a_post_of_an_archived_thread_is_not_claimed(store):
    _inbound(store, 1, "sent", "muse-1")
    store.set_thread_status(100, "archived")

    assert claimed(store) == []


def test_each_thread_is_claimed_on_its_own(store, clock):
    add_thread(store, 100)
    add_thread(store, 200)
    for message_id, thread_id in ((1, 100), (2, 200), (3, 100)):
        store.accept_inbound(message_id, thread_id)
        store.mark_inbound_sending(message_id)
        store.mark_inbound_sent(message_id, f"muse-{message_id}")
        clock.advance()

    assert claimed(store) == [2, 3]


# --- binding (#68) ------------------------------------------------------------

HERE = Binding(forum_channel_id=100, instance_name=None)


def test_a_new_database_is_bound_to_the_first_settings_it_is_opened_with(store):
    assert store.binding() is None
    assert store.bind(HERE) is None
    assert store.binding() == HERE
    assert store.bind(HERE) is None  # the same settings again: nothing to do


def test_a_binding_outlives_the_process(db_path, clock):
    with Store(db_path, now=clock) as s:
        s.bind(Binding(forum_channel_id=100, instance_name="muse-a"))
    with Store(db_path, now=clock) as s:
        assert s.binding() == Binding(forum_channel_id=100, instance_name="muse-a")


@pytest.mark.parametrize(
    "other",
    [
        Binding(forum_channel_id=200, instance_name=None),
        Binding(forum_channel_id=100, instance_name="muse-b"),
    ],
)
def test_another_forum_or_instance_name_is_refused_and_the_record_kept(store, other):
    store.bind(HERE)
    with pytest.raises(BindingMismatchError) as caught:
        store.bind(other)
    assert caught.value.recorded == HERE
    assert caught.value.current == other
    assert isinstance(caught.value, StoreError)
    assert store.binding() == HERE


def test_naming_an_unnamed_bridge_later_is_a_mismatch_too(store):
    store.bind(HERE)
    with pytest.raises(BindingMismatchError):
        store.bind(Binding(forum_channel_id=100, instance_name="muse-a"))


def test_a_rebind_replaces_the_record_and_returns_the_old_one(store):
    store.bind(HERE)
    other = Binding(forum_channel_id=200, instance_name="muse-b")
    assert store.bind(other, rebind=True) == HERE
    assert store.binding() == other
    assert store.bind(other) is None
    with pytest.raises(BindingMismatchError):
        store.bind(HERE)


def test_a_rebind_with_nothing_to_change_returns_none(store):
    assert store.bind(HERE, rebind=True) is None  # nothing recorded yet: just recorded
    assert store.bind(HERE, rebind=True) is None  # the same: nothing replaced
    assert store.binding() == HERE


def test_an_existing_database_without_a_record_takes_the_current_settings(db_path, clock):
    """The first start after the upgrade must not fail (#68): rows of a version 6 database
    are kept, and the settings it is opened with are recorded."""
    with raw(db_path) as conn:
        for version in range(6):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 6")
        conn.execute(
            "INSERT INTO thread_map VALUES (1, 200, 3, 't', 'session', 'active', 'x', 'x')"
        )
        conn.execute("INSERT INTO bridge_state VALUES ('bot_avatar', '900:aaaa', 'x')")
    with Store(db_path, now=clock) as s:
        # Not compared with thread_map: a forum changed before the upgrade must not fail it.
        assert s.bind(HERE) is None
        assert s.binding() == HERE
        assert s.get_thread(1) is not None
        assert s.get_state("bot_avatar") == "900:aaaa"
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 8


def test_a_record_that_cannot_be_read_is_a_store_error(store):
    store.set_state("binding", "not json")
    with pytest.raises(StoreError) as caught:
        store.bind(HERE)
    assert not isinstance(caught.value, BindingMismatchError)


# --- side chats made in the Muse app (#78) -------------------------------------------------


def adopt(store, thread_id=100, session_id="app-session-1", title="旅行の計画"):
    return store.adopt_session(
        thread_id=thread_id,
        forum_channel_id=200,
        guild_id=300,
        title=title,
        session_id=session_id,
    )


def test_a_version_6_database_gets_the_origin_keeping_its_rows(db_path, clock):
    with raw(db_path) as conn:
        for version in range(6):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 6")
        conn.execute("INSERT INTO thread_map VALUES (1, 2, 3, 't', 's', 'active', 'x', 'x')")
    with Store(db_path, now=clock) as s:
        mapping = s.get_thread(1)
        assert mapping is not None
        assert (mapping.session_id, mapping.origin, mapping.deleted_at) == ("s", "discord", None)
    with raw(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 8


def test_a_version_6_database_has_the_same_schema_as_a_new_one(tmp_path, clock):
    fresh = tmp_path / "fresh.db"
    Store(fresh, now=clock).close()
    old = tmp_path / "old.db"
    with raw(old) as conn:
        for version in range(6):
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 6")
    Store(old, now=clock).close()
    assert _schema(old) == _schema(fresh)


def test_a_thread_started_in_discord_has_the_discord_origin(store):
    assert add_thread(store).origin == "discord"


def test_adopt_session_maps_a_thread_to_an_existing_side_chat(store):
    mapping = adopt(store)

    assert mapping == store.get_thread(100) == store.get_thread_by_session("app-session-1")
    assert (mapping.forum_channel_id, mapping.guild_id) == (200, 300)
    assert (mapping.title, mapping.status, mapping.origin) == ("旅行の計画", "active", "muse")
    assert mapping.deleted_at is None


def test_a_side_chat_is_adopted_only_once(store):
    adopt(store)

    with pytest.raises(sqlite3.IntegrityError):
        adopt(store, thread_id=101)  # the same side chat again
    with pytest.raises(sqlite3.IntegrityError):
        adopt(store, session_id="app-session-2")  # the same thread again
    assert store.get_thread(101) is None


def test_an_adopted_side_chat_is_subscribable_without_any_post(store):
    # The side chat exists already: the Muse app made it.
    adopt(store, 1)
    add_thread(store, 2)  # nothing sent yet: not subscribable

    assert [m.thread_id for m in store.subscribable_threads(with_synced=True)] == [1]
    assert store.is_subscribable(1, with_synced=True) is True
    store.set_thread_status(1, "archived")
    assert store.subscribable_threads(with_synced=True) == []


def test_an_adopted_side_chat_counts_as_active_from_its_last_change(store, clock):
    # With idle subscriptions closed, a side chat just adopted must not look idle at once.
    adopt(store, 1)
    idle = timedelta(hours=1)
    assert store.is_subscribable(1, idle_after=idle, with_synced=True) is True

    clock.advance(2 * 3600)
    assert store.is_subscribable(1, idle_after=idle, with_synced=True) is False
    store.set_thread_status(1, "archived")
    store.set_thread_status(1, "active")  # synced again
    assert store.is_subscribable(1, idle_after=idle, with_synced=True) is True


def test_mark_thread_deleted_archives_the_mapping_and_records_when(store, clock):
    adopt(store, 1)

    store.mark_thread_deleted(1)

    mapping = store.get_thread(1)
    assert mapping is not None
    assert mapping.status == "archived"
    assert mapping.deleted_at == "2026-12-15T01:02:03.000+00:00"
    with pytest.raises(InvalidTransitionError):
        store.mark_thread_deleted(999)


def test_unsync_and_resync_a_synced_side_chat(store, clock):
    # The marker left the side chat's name, or it was archived in the app; then it came back.
    adopt(store, 1)
    clock.advance()

    store.unsync_thread(1)
    mapping = store.get_thread(1)
    assert (mapping.status, mapping.unsynced_at) == ("archived", "2026-12-15T01:02:04.000+00:00")
    clock.advance()
    store.unsync_thread(1)  # again: the first time is kept
    assert store.get_thread(1).unsynced_at == "2026-12-15T01:02:04.000+00:00"
    assert store.subscribable_threads(with_synced=True) == []

    store.resync_thread(1)
    mapping = store.get_thread(1)
    assert (mapping.status, mapping.unsynced_at) == ("active", None)
    assert [m.thread_id for m in store.subscribable_threads(with_synced=True)] == [1]
    with pytest.raises(InvalidTransitionError):
        store.unsync_thread(999)
    with pytest.raises(InvalidTransitionError):
        store.resync_thread(999)


def test_a_synced_thread_is_read_back_from_its_first_post(store):
    # Its first post is the bridge's (its ID is the thread's): anything after it is a person's,
    # whenever the thread began (#78, #13).
    adopt(store, 1, session_id="app-1")
    adopt(store, 2, session_id="app-2")
    store.accept_inbound(2005, 2)

    assert store.last_inbound_ids() == {1: 1, 2: 2005}
    assert store.backfill_cursors(timedelta(hours=24)) == {1: 1, 2: 2005}


def test_synced_side_chats_are_left_out_unless_asked_for(store):
    # #83 review C1: with the setting off, no synced side chat is followed, even one sent to.
    adopt(store, 1)
    store.accept_inbound(1001, 1)
    store.mark_inbound_sending(1001)
    store.mark_inbound_sent(1001, "m")
    add_thread(store, 2)
    store.accept_inbound(2001, 2)
    store.mark_inbound_sending(2001)
    store.mark_inbound_sent(2001, "m")

    assert [m.thread_id for m in store.subscribable_threads()] == [2]
    assert store.is_subscribable(1) is False
    assert [m.thread_id for m in store.subscribable_threads(with_synced=True)] == [1, 2]
    assert store.is_subscribable(1, with_synced=True) is True


def test_prune_thread_titles_keeps_reopenable_threads_and_unrelated_state(store):
    add_thread(store, 1)
    add_thread(store, 2)
    add_thread(store, 3)
    store.set_thread_status(2, "archived")
    for thread_id in (1, 2, 3, 4):
        store.record_applied_thread_title(thread_id, "名前")
    store.mark_thread_deleted(3)
    assert store.applied_thread_title_sha256(3) is None
    store.record_applied_thread_title(3, "削除後に完了した変更")
    assert store.applied_thread_title_sha256(3) is None
    store.set_state("thread_title_sha256:3", "legacy")
    store.set_state("binding", "keep")
    store.set_state("threadXtitleXsha256:4", "keep")
    store.prune_thread_titles()
    assert store.applied_thread_title_sha256(1) == text_sha256("名前")
    assert store.applied_thread_title_sha256(2) == text_sha256("名前")
    assert store.applied_thread_title_sha256(3) is None
    assert store.applied_thread_title_sha256(4) is None
    assert store.get_state("binding") == store.get_state("threadXtitleXsha256:4") == "keep"


def test_startup_checks_archived_app_threads_for_locks_only_when_syncing(store):
    add_thread(store, 1)
    for i in (2, 3):
        store.adopt_session(
            thread_id=i, forum_channel_id=10, guild_id=20, title="名", session_id=str(i)
        )
    store.set_thread_status(2, "archived")
    store.mark_thread_deleted(3)
    assert store.thread_ids_to_check(with_synced=False) == [1]
    assert store.thread_ids_to_check(with_synced=True) == [1, 2]
