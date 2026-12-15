"""Tests for reading musegadget chat events (muse/events.py).

Event shapes follow the keys the Muse Gadget SDK reads (design doc 3.3). They
have not been checked against a live service yet (design doc 13).
"""

from __future__ import annotations

from typing import Any

import pytest

from muse_discord_bridge.muse.events import (
    AssistantReply,
    ReplyAssembler,
    event_message_id,
    event_name,
    event_session_id,
)

SESSION = "11111111-2222-3333-4444-555555555555"
OTHER_SESSION = "99999999-8888-7777-6666-555555555555"


def ev(name: str, seq: int | None = None, **payload: Any) -> dict:
    """A chat event as found in ``{"type": "chat_event", "event": <this>}``."""
    event: dict[str, Any] = {"type": "event", "event": name, "payload": payload}
    if seq is not None:
        event["seq"] = seq
    return event


# --- helpers -----------------------------------------------------------------


def test_event_name_reads_the_event_key():
    assert event_name(ev("message.assistant")) == "message.assistant"


@pytest.mark.parametrize("event", [{}, {"event": 3}, {"event": None}])
def test_event_name_is_none_when_missing_or_not_a_string(event):
    assert event_name(event) is None


def test_event_session_id_prefers_the_payload():
    event = ev("message.assistant", session_id="from-payload")
    event["session_id"] = "from-event"
    assert event_session_id(event) == "from-payload"


def test_event_session_id_falls_back_to_the_event():
    event = ev("message.assistant")
    event["session_id"] = "from-event"
    assert event_session_id(event) == "from-event"


@pytest.mark.parametrize(
    "event",
    [
        {"type": "event", "payload": {}},
        {"type": "event", "payload": "not a dict", "session_id": 7},
        {"type": "event", "payload": {"session_id": 7}},
        {"type": "event", "payload": {"session_id": "x" * 513}},
    ],
)
def test_event_session_id_is_none_when_missing_or_malformed(event):
    assert event_session_id(event) is None


def test_event_message_id_lookup_order():
    full = ev("message.assistant", message_id="payload-mid", id="payload-id")
    full["message_id"] = "event-mid"
    assert event_message_id(full) == "payload-mid"

    no_payload_mid = ev("message.assistant", id="payload-id")
    no_payload_mid["message_id"] = "event-mid"
    assert event_message_id(no_payload_mid) == "event-mid"

    assert event_message_id(ev("message.assistant", id="payload-id")) == "payload-id"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"message_id": ""},
        {"message_id": 42},
        {"message_id": "x" * 513},
        # An oversized id is rejected, not skipped in favour of the next key.
        {"message_id": "x" * 513, "id": "fallback"},
    ],
)
def test_event_message_id_is_none_when_missing_or_malformed(payload):
    assert event_message_id({"type": "event", "payload": payload}) is None


def test_event_message_id_accepts_512_characters():
    assert event_message_id(ev("message.assistant", message_id="x" * 512)) == "x" * 512


# --- ReplyAssembler: assembling replies ---------------------------------------


def feed_all(assembler: ReplyAssembler, events: list[dict]) -> list[AssistantReply]:
    replies: list[AssistantReply] = []
    for event in events:
        replies.extend(assembler.feed(event))
    return replies


def test_streamed_reply_is_emitted_once_when_done():
    assembler = ReplyAssembler(SESSION)
    sid = {"session_id": SESSION, "message_id": "m1"}
    assert assembler.feed(ev("delta.message_start", 1, **sid, parent_message_id="u1")) == []
    assert assembler.feed(ev("delta.text_append", 2, **sid, text="Hello, ")) == []
    assert assembler.feed(ev("delta.text_append", 3, **sid, text="world")) == []
    assert assembler.feed(ev("delta.message_done", 4, **sid)) == [
        AssistantReply(
            session_id=SESSION, message_id="m1", text="Hello, world", parent_message_id="u1"
        )
    ]


def test_assistant_row_alone_is_emitted():
    assembler = ReplyAssembler(SESSION)
    row = ev(
        "message.assistant",
        10,
        session_id=SESSION,
        message_id="m1",
        role="assistant",
        display_text="Hi there",
        reply_to_message_id="u1",
    )
    assert assembler.feed(row) == [
        AssistantReply(session_id=SESSION, message_id="m1", text="Hi there", parent_message_id="u1")
    ]


def test_row_after_done_for_the_same_message_is_not_emitted_again():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", 1, session_id=SESSION, message_id="m1"),
            ev("delta.text_append", 2, session_id=SESSION, message_id="m1", text="streamed"),
            ev("delta.message_done", 3, session_id=SESSION, message_id="m1"),
            ev("message.assistant", 7, session_id=SESSION, message_id="m1", display_text="row"),
        ],
    )
    assert [r.text for r in replies] == ["streamed"]


def test_done_after_row_for_the_same_message_is_not_emitted_again():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("message.assistant", 7, session_id=SESSION, message_id="m1", display_text="row"),
            ev("delta.message_done", 3, session_id=SESSION, message_id="m1", display_text="late"),
        ],
    )
    assert [r.text for r in replies] == ["row"]


def test_session_id_falls_back_to_the_assemblers_when_the_event_has_none():
    assembler = ReplyAssembler(SESSION)
    [reply] = assembler.feed(ev("message.assistant", message_id="m1", display_text="x"))
    assert reply.session_id == SESSION


def test_assembler_without_session_takes_the_events_session():
    assembler = ReplyAssembler()
    [reply] = assembler.feed(
        ev("message.assistant", session_id=OTHER_SESSION, message_id="m1", display_text="x")
    )
    assert reply.session_id == OTHER_SESSION
    [reply] = assembler.feed(ev("message.assistant", message_id="m2", display_text="y"))
    assert reply.session_id is None


# --- ReplyAssembler: what is never relayed -------------------------------------


def final_row(**overrides: Any) -> dict:
    """A ``message.assistant`` row that an assembler for SESSION would emit."""
    payload: dict[str, Any] = {
        "session_id": SESSION,
        "message_id": "m1",
        "role": "assistant",
        "display_text": "answer",
    }
    payload.update(overrides)
    return ev("message.assistant", **payload)


def test_final_row_fixture_is_emitted():
    assert [r.message_id for r in ReplyAssembler(SESSION).feed(final_row())] == ["m1"]


@pytest.mark.parametrize(
    "event",
    [
        pytest.param({**final_row(), "type": "chat_event"}, id="not-type-event"),
        pytest.param({**final_row(), "payload": "text"}, id="payload-not-dict"),
        pytest.param({**final_row(), "payload": None}, id="payload-missing"),
        pytest.param(final_row(session_id=OTHER_SESSION), id="other-session"),
        pytest.param(final_row(session_id=7), id="malformed-session"),
        pytest.param(final_row(session_id="s" * 513), id="oversized-session"),
        pytest.param(final_row(role="user"), id="role-user"),
        pytest.param(final_row(role="system"), id="role-system"),
        pytest.param(final_row(message_id="x" * 513), id="oversized-id"),
        pytest.param(final_row(message_id=12), id="non-string-id"),
        pytest.param(final_row(message_id=None), id="no-id"),
        pytest.param({**final_row(), "event": "message.user"}, id="message-user"),
        pytest.param({**final_row(), "event": "agent.status"}, id="agent-status"),
        pytest.param({**final_row(), "event": "task.status"}, id="task-status"),
        pytest.param({**final_row(), "event": "chat.renamed"}, id="unknown-event"),
        pytest.param({**final_row(), "event": None}, id="no-event-name"),
    ],
)
def test_ignored_events(event):
    assert ReplyAssembler(SESSION).feed(event) == []


@pytest.mark.parametrize("event", [None, [], "text", 3])
def test_non_dict_events_are_ignored(event):
    assert ReplyAssembler(SESSION).feed(event) == []


def test_session_mismatch_in_the_event_envelope_is_ignored():
    row = final_row(session_id=None)
    row["session_id"] = OTHER_SESSION
    assert ReplyAssembler(SESSION).feed(row) == []


def test_user_messages_including_the_bridges_own_are_not_relayed():
    """The bridge's own posts come back as ``message.user``; relaying them would loop."""
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("message.user", 1, session_id=SESSION, message_id="u1", display_text="[Discord] hi"),
            ev("agent.status", 1, session_id=SESSION, activity_code="thinking"),
            ev("delta.message_start", 2, session_id=SESSION, message_id="m1", role="assistant"),
            ev("delta.text_append", 3, session_id=SESSION, message_id="m1", text="hello"),
            ev("task.status", 4, session_id=SESSION, status="completed", message_id="m1"),
            ev("delta.message_done", 5, session_id=SESSION, message_id="m1"),
            ev("message.user", 2, session_id=SESSION, message_id="u2", content="from the app"),
        ],
    )
    assert [(r.message_id, r.text) for r in replies] == [("m1", "hello")]


def test_user_role_deltas_do_not_feed_an_assistant_message():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.text_append", session_id=SESSION, message_id="m1", text="good"),
            ev("delta.text_append", session_id=SESSION, message_id="m1", role="user", text="bad"),
            ev("delta.message_done", session_id=SESSION, message_id="m1"),
        ],
    )
    assert [r.text for r in replies] == ["good"]


def test_status_event_naming_a_message_does_not_finalise_it():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.text_append", 1, session_id=SESSION, message_id="m1", text="part"),
            ev("task.status", 2, session_id=SESSION, message_id="m1", status="completed"),
            ev("delta.text_append", 3, session_id=SESSION, message_id="m1", text="ial"),
            ev("delta.message_done", 4, session_id=SESSION, message_id="m1"),
        ],
    )
    assert [r.text for r in replies] == ["partial"]


# --- ReplyAssembler: seq and replays -------------------------------------------


def test_replayed_delta_with_an_old_seq_is_dropped():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", 1, session_id=SESSION, message_id="m1"),
            ev("delta.text_append", 2, session_id=SESSION, message_id="m1", text="a"),
            ev("delta.text_append", 2, session_id=SESSION, message_id="m1", text="a"),
            ev("delta.text_append", 1, session_id=SESSION, message_id="m1", text="a"),
            ev("delta.text_append", 3, session_id=SESSION, message_id="m1", text="b"),
            ev("delta.message_done", 4, session_id=SESSION, message_id="m1"),
        ],
    )
    assert [r.text for r in replies] == ["ab"]


def test_row_with_an_old_seq_is_dropped_even_with_a_new_id():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("message.assistant", 10, session_id=SESSION, message_id="m1", display_text="one"),
            ev("message.assistant", 9, session_id=SESSION, message_id="m0", display_text="old"),
            ev("message.assistant", 10, session_id=SESSION, message_id="m2", display_text="dup"),
            ev("message.assistant", 11, session_id=SESSION, message_id="m3", display_text="new"),
        ],
    )
    assert [r.message_id for r in replies] == ["m1", "m3"]


def test_user_rows_share_the_row_sequence():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("message.user", 20, session_id=SESSION, message_id="u1", display_text="q"),
            ev("message.assistant", 19, session_id=SESSION, message_id="m1", display_text="old"),
            ev("message.assistant", 21, session_id=SESSION, message_id="m2", display_text="new"),
        ],
    )
    assert [r.message_id for r in replies] == ["m2"]


def test_status_events_share_the_live_sequence():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("agent.status", 10, session_id=SESSION, activity_code="thinking"),
            ev("delta.text_append", 9, session_id=SESSION, message_id="m1", text="old"),
            ev("delta.text_append", 11, session_id=SESSION, message_id="m1", text="new"),
            ev("delta.message_done", 12, session_id=SESSION, message_id="m1"),
        ],
    )
    assert [r.text for r in replies] == ["new"]


def test_rows_with_low_seq_are_not_dropped_by_high_live_seq():
    """Rows carry the chat's own numbering, which can be far below the live one."""
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", 500, session_id=SESSION, message_id="m1"),
            ev("delta.text_append", 501, session_id=SESSION, message_id="m1", text="x"),
            ev("message.assistant", 3, session_id=SESSION, message_id="m1", display_text="x!"),
        ],
    )
    assert [r.text for r in replies] == ["x!"]


def test_deltas_with_low_seq_are_not_dropped_by_high_row_seq():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("message.assistant", 900, session_id=SESSION, message_id="m1", display_text="a"),
            ev("delta.message_start", 1, session_id=SESSION, message_id="m2"),
            ev("delta.text_append", 2, session_id=SESSION, message_id="m2", text="b"),
            ev("delta.message_done", 3, session_id=SESSION, message_id="m2"),
        ],
    )
    assert [r.text for r in replies] == ["a", "b"]


def test_events_without_an_integer_seq_are_never_dropped_by_seq():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("message.assistant", 5, session_id=SESSION, message_id="m1", display_text="a"),
            ev("message.assistant", session_id=SESSION, message_id="m2", display_text="b"),
            ev("message.assistant", True, session_id=SESSION, message_id="m3", display_text="c"),
            ev("message.assistant", "1", session_id=SESSION, message_id="m4", display_text="d"),
        ],
    )
    assert [r.text for r in replies] == ["a", "b", "c", "d"]


def test_other_sessions_do_not_advance_the_sequence():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev(
                "message.assistant", 100, session_id=OTHER_SESSION, message_id="x", display_text="x"
            ),
            ev("message.assistant", 1, session_id=SESSION, message_id="m1", display_text="mine"),
        ],
    )
    assert [r.text for r in replies] == ["mine"]
