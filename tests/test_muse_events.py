"""Tests for reading musegadget chat events (muse/events.py).

Event shapes follow the keys the Muse Gadget SDK reads (design doc 3.3). They
have not been checked against a live service yet (design doc 13).
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from muse_discord_bridge.muse.events import (
    MAX_REPLY_CHARS,
    MAX_TEXT_BYTES,
    AssistantCorrection,
    AssistantReply,
    ReplyAssembler,
    SideChatUpdate,
    UserMessage,
    comparable_text,
    event_message_id,
    event_name,
    event_session_id,
    session_title,
    side_chat_update,
    transcript_text,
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
    """A row with other text is a correction (see below), never a second reply."""
    assembler = ReplyAssembler(SESSION)
    items = feed_all(
        assembler,
        [
            ev("delta.message_start", 1, session_id=SESSION, message_id="m1"),
            ev("delta.text_append", 2, session_id=SESSION, message_id="m1", text="streamed"),
            ev("delta.message_done", 3, session_id=SESSION, message_id="m1"),
            ev("message.assistant", 7, session_id=SESSION, message_id="m1", display_text="row"),
        ],
    )
    replies = [i for i in items if isinstance(i, AssistantReply)]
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
            ev("delta.message_start", session_id=SESSION, message_id="m1"),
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
            ev("delta.message_start", 0, session_id=SESSION, message_id="m1"),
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


def test_row_with_an_older_seq_is_dropped_but_an_equal_seq_is_not():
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
    assert [r.message_id for r in replies] == ["m1", "m2", "m3"]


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
            ev("delta.message_start", 1, session_id=SESSION, message_id="m1"),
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


# --- ReplyAssembler: final text ------------------------------------------------


def final_text(**payload: Any) -> str:
    """The text emitted for m1 after a delta "streamed" and a done event with ``payload``."""
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", session_id=SESSION, message_id="m1"),
            ev("delta.text_append", session_id=SESSION, message_id="m1", text="streamed"),
            ev("delta.message_done", session_id=SESSION, message_id="m1", **payload),
        ],
    )
    return replies[0].text


def structured(*messages: dict) -> dict:
    return {"messages": list(messages)}


def assistant_message(message_id: str, *texts: str) -> dict:
    return {
        "role": "assistant",
        "id": message_id,
        "content": [{"type": "text", "text": text} for text in texts],
    }


def test_display_text_comes_first():
    assert final_text(display_text="shown", transcript="t", content="c") == "shown"


def test_string_transcript_comes_second():
    assert final_text(transcript="t", content="c") == "t"


def test_structured_transcript_gives_the_assistant_text_of_this_message():
    transcript = structured(
        {"role": "user", "id": "u1", "content": [{"type": "text", "text": "question"}]},
        assistant_message("m0", "an earlier answer"),
        {
            "role": "assistant",
            "id": "m1",
            "content": [
                {"type": "text", "text": "first"},
                {"type": "image", "url": "https://example.com/x.png"},
                {"type": "tool_use", "text": "not shown"},
                {"type": "text", "text": 3},
                "junk",
                {"type": "text", "text": "second"},
            ],
        },
    )
    assert final_text(transcript=transcript, content="c") == "first\nsecond"


def test_structured_transcript_uses_the_last_matching_assistant_message():
    transcript = structured(assistant_message("m1", "draft"), assistant_message("m1", "final"))
    assert final_text(transcript=transcript) == "final"


@pytest.mark.parametrize(
    "transcript",
    [
        pytest.param(structured(assistant_message("m9", "other")), id="other-message"),
        pytest.param(structured(), id="no-messages"),
        pytest.param({"messages": "x"}, id="messages-not-list"),
        pytest.param(
            structured({"role": "assistant", "id": "m1", "content": "x"}), id="str-content"
        ),
        pytest.param(["x"], id="not-a-dict"),
    ],
)
def test_structured_transcript_without_text_falls_back_to_content(transcript):
    assert final_text(transcript=transcript, content="c") == "c"


def test_content_comes_third():
    assert final_text(content="c") == "c"


def test_streamed_text_is_the_last_resort():
    assert final_text() == "streamed"
    assert final_text(display_text=None, transcript=12, content=["x"]) == "streamed"


def test_empty_final_fields_fall_through_to_the_streamed_text():
    """Upstream would show an empty display_text; a relay is better off with the stream."""
    assert final_text(display_text="", transcript="", content="  ") == "streamed"


def test_transcript_text_reads_strings_and_rejects_other_shapes():
    assert transcript_text("plain") == "plain"
    assert transcript_text(None) == ""
    assert (
        transcript_text(structured(assistant_message("a", "x"), assistant_message("b", "y"))) == "y"
    )
    assert transcript_text(structured(assistant_message("a", "x")), "a") == "x"
    assert transcript_text(structured(assistant_message("a", "x")), "b") == ""


def test_row_not_ready_does_not_finalise_but_its_text_is_kept():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", 0, session_id=SESSION, message_id="m1"),
            ev("delta.text_append", 1, session_id=SESSION, message_id="m1", text="stre"),
            ev(
                "message.assistant",
                5,
                session_id=SESSION,
                message_id="m1",
                display_text="row text",
                display_text_ready=False,
            ),
        ],
    )
    assert replies == []
    [reply] = assembler.feed(ev("delta.message_done", 2, session_id=SESSION, message_id="m1"))
    assert reply.text == "row text"


def test_ready_row_after_a_not_ready_row_finalises():
    assembler = ReplyAssembler(SESSION)
    not_ready = ev(
        "message.assistant", 5, session_id=SESSION, message_id="m1", display_text_ready=False
    )
    ready = ev("message.assistant", 6, session_id=SESSION, message_id="m1", display_text="done")
    assert feed_all(assembler, [not_ready, ready]) == [AssistantReply(SESSION, "m1", "done", None)]


# --- ReplyAssembler: cleaning text ---------------------------------------------


def test_control_characters_are_stripped_from_streamed_text():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", session_id=SESSION, message_id="m1"),
            ev("delta.text_append", session_id=SESSION, message_id="m1", text="\x1b[31mred\x1b[0m"),
            ev("delta.text_append", session_id=SESSION, message_id="m1", text="\ta\x00b\x7fc\x85d"),
            ev(
                "delta.text_append",
                session_id=SESSION,
                message_id="m1",
                text="\x9fe\ud800f\udfff\n",
            ),
            ev("delta.text_append", session_id=SESSION, message_id="m1", text="line 2\r\n"),
            ev("delta.message_done", session_id=SESSION, message_id="m1"),
        ],
    )
    assert [r.text for r in replies] == ["[31mred[0m\tabcdef\nline 2"]


def test_control_characters_are_stripped_from_final_text():
    row = final_row(display_text="a\x07b\x0bc\x0cd\te\nf\x1f 日本語 \U0001f600")
    assert [r.text for r in ReplyAssembler(SESSION).feed(row)] == ["abcd\te\nf 日本語 \U0001f600"]


def test_final_text_is_trimmed():
    assert [r.text for r in ReplyAssembler(SESSION).feed(final_row(display_text="\n  hi \n"))] == [
        "hi"
    ]


@pytest.mark.parametrize("text", ["", "   \n\t", "\x00\x1b", "\ud800"])
def test_empty_final_is_not_emitted_and_a_later_event_with_text_is(text):
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", session_id=SESSION, message_id="m1"),
            ev("delta.text_append", session_id=SESSION, message_id="m1", text=text),
            ev("delta.message_done", session_id=SESSION, message_id="m1", display_text=text),
            final_row(display_text="late text"),
        ],
    )
    assert [r.text for r in replies] == ["late text"]


def test_interleaved_messages_are_assembled_separately():
    assembler = ReplyAssembler(SESSION)

    def delta(name: str, seq: int, message_id: str, **payload: Any) -> dict:
        return ev(name, seq, session_id=SESSION, message_id=message_id, **payload)

    replies = feed_all(
        assembler,
        [
            delta("delta.message_start", 1, "m1"),
            delta("delta.text_append", 2, "m1", text="one-"),
            delta("delta.message_start", 3, "m2", parent_message_id="m1"),
            delta("delta.text_append", 4, "m2", text="two-"),
            delta("delta.text_append", 5, "m1", text="a"),
            delta("delta.text_append", 6, "m2", text="b"),
            delta("delta.message_done", 7, "m2"),
            delta("delta.text_append", 8, "m1", text="c"),
            delta("delta.message_done", 9, "m1"),
        ],
    )
    assert replies == [
        AssistantReply(SESSION, "m2", "two-b", "m1"),
        AssistantReply(SESSION, "m1", "one-ac", None),
    ]


def test_deltas_after_done_are_ignored():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", 0, session_id=SESSION, message_id="m1"),
            ev("delta.text_append", 1, session_id=SESSION, message_id="m1", text="a"),
            ev("delta.message_done", 2, session_id=SESSION, message_id="m1"),
            ev("delta.text_append", 3, session_id=SESSION, message_id="m1", text="b"),
            ev("delta.message_done", 4, session_id=SESSION, message_id="m1"),
        ],
    )
    assert [r.text for r in replies] == ["a"]


# --- ReplyAssembler: bounded memory --------------------------------------------


def test_streamed_text_is_capped_per_message(caplog):
    assembler = ReplyAssembler(SESSION)
    chunk = "\U0001f600" * 1000  # 4000 UTF-8 bytes; 64 KiB of them is under MAX_REPLY_CHARS
    events = [ev("delta.message_start", session_id=SESSION, message_id="m1")]
    events += [
        ev("delta.text_append", session_id=SESSION, message_id="m1", text=chunk)
        for _ in range(MAX_TEXT_BYTES // 4000 + 5)
    ]
    events.append(ev("delta.message_done", session_id=SESSION, message_id="m1"))
    with caplog.at_level(logging.WARNING, logger="muse_discord_bridge.muse.events"):
        [reply] = feed_all(assembler, events)
    assert len(reply.text.encode("utf-8")) == MAX_TEXT_BYTES
    assert set(reply.text) == {"\U0001f600"}
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_not_ready_row_text_is_capped_too():
    assembler = ReplyAssembler(SESSION)
    long_text = "\U0001f600" * (MAX_TEXT_BYTES // 4 + 10)
    assembler.feed(ev("delta.message_start", session_id=SESSION, message_id="m1"))
    assembler.feed(final_row(display_text=long_text, display_text_ready=False))
    [reply] = assembler.feed(ev("delta.message_done", session_id=SESSION, message_id="m1"))
    assert reply.text == "\U0001f600" * (MAX_TEXT_BYTES // 4)


def test_emitted_ids_are_forgotten_least_recently_used_first():
    assembler = ReplyAssembler(SESSION, max_tracked=2)

    def emitted(message_id: str) -> bool:
        return bool(assembler.feed(final_row(message_id=message_id)))

    assert emitted("m1")
    assert emitted("m2")
    assert not emitted("m1")  # a duplicate, and it makes m1 the most recent
    assert emitted("m3")  # evicts m2, the least recently used
    assert not emitted("m1")
    assert not emitted("m3")
    assert emitted("m2")  # forgotten, so emitted again (the store dedupes it)


def test_in_progress_messages_count_towards_the_bound(caplog):
    assembler = ReplyAssembler(SESSION, max_tracked=2)
    assembler.feed(ev("delta.message_start", session_id=SESSION, message_id="m1"))
    assembler.feed(ev("delta.text_append", session_id=SESSION, message_id="m1", text="lost"))
    assembler.feed(final_row(message_id="m2"))
    with caplog.at_level(logging.WARNING, logger="muse_discord_bridge.muse.events"):
        assembler.feed(final_row(message_id="m3"))
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert assembler.feed(ev("delta.message_done", session_id=SESSION, message_id="m1")) == []


@pytest.mark.parametrize("max_tracked", [0, -1])
def test_max_tracked_must_be_positive(max_tracked):
    with pytest.raises(ValueError):
        ReplyAssembler(SESSION, max_tracked=max_tracked)


def test_a_changed_row_after_emitting_is_a_correction():
    assembler = ReplyAssembler(SESSION)
    assert assembler.feed(final_row(display_text="first"))
    assert assembler.feed(final_row(display_text="corrected")) == [
        AssistantCorrection(session_id=SESSION, message_id="m1", text="corrected")
    ]


def test_a_row_after_done_with_other_text_is_a_correction():
    assembler = ReplyAssembler(SESSION)
    items = feed_all(
        assembler,
        [
            ev("delta.message_start", 1, session_id=SESSION, message_id="m1"),
            ev("delta.text_append", 2, session_id=SESSION, message_id="m1", text="draft"),
            ev("delta.message_done", 3, session_id=SESSION, message_id="m1"),
            ev("message.assistant", 7, session_id=SESSION, message_id="m1", display_text="fixed"),
        ],
    )
    assert [type(i).__name__ for i in items] == ["AssistantReply", "AssistantCorrection"]
    assert items[1].text == "fixed"


@pytest.mark.parametrize("text", ["first", "  first\n", "first\x07"])
def test_a_row_with_the_same_cleaned_text_is_not_a_correction(text):
    assembler = ReplyAssembler(SESSION)
    assert assembler.feed(final_row(display_text="first"))
    assert assembler.feed(final_row(display_text=text)) == []


@pytest.mark.parametrize(
    ("first", "again"),
    [
        ("a b", "a  b"),
        ("a b", "a\tb"),
        ("a\nb", "a  \nb"),
        ("a\n\nb", "a\n\n\n\nb"),
        ("a\n\nb", "a\n \n\t\nb"),
    ],
)
def test_a_row_differing_only_in_whitespace_is_not_a_correction(first, again):
    assembler = ReplyAssembler(SESSION)
    assert assembler.feed(final_row(display_text=first))
    assert assembler.feed(final_row(display_text=again)) == []


def test_comparable_text_normalises_whitespace_only():
    text = "  一行目   です \t\n\n\n\n二行目\t\tだ  \n"
    assert comparable_text(text) == "一行目 です\n\n二行目 だ"
    assert comparable_text("a\nb") != comparable_text("ab")


def test_a_correction_back_to_an_earlier_text_is_a_correction_again():
    assembler = ReplyAssembler(SESSION)
    texts = ["a", "b", "b", "a"]
    items = feed_all(assembler, [final_row(display_text=t) for t in texts])
    assert [i.text for i in items] == ["a", "b", "a"]


@pytest.mark.parametrize(
    "row",
    [
        final_row(display_text=""),
        final_row(display_text="draft", display_text_ready=False),
        final_row(display_text="user", role="user"),
    ],
)
def test_empty_not_ready_or_user_rows_are_not_corrections(row):
    assembler = ReplyAssembler(SESSION)
    assert assembler.feed(final_row(display_text="first"))
    assert assembler.feed(row) == []


def test_a_done_event_after_emitting_is_not_a_correction():
    assembler = ReplyAssembler(SESSION)
    assert assembler.feed(final_row(display_text="first"))
    done = ev("delta.message_done", session_id=SESSION, message_id="m1", display_text="other")
    assert assembler.feed(done) == []


def test_a_long_correction_is_cut_with_a_note():
    assembler = ReplyAssembler(SESSION)
    assert assembler.feed(final_row(display_text="first"))
    [correction] = assembler.feed(final_row(display_text="字" * (MAX_REPLY_CHARS + 1)))
    assert correction.text == "字" * MAX_REPLY_CHARS + "\n…(長すぎるため省略)"


def test_a_correction_is_logged_without_its_text(caplog):
    assembler = ReplyAssembler(SESSION)
    assert assembler.feed(final_row(display_text="first"))
    with caplog.at_level(logging.INFO, logger="muse_discord_bridge.muse.events"):
        assert assembler.feed(final_row(display_text="直した本文"))
    [record] = caplog.records  # at INFO, so how often it happens can be counted on a device
    assert (record.levelno, record.session_id, record.muse_message_id) == (
        logging.INFO,
        SESSION,
        "m1",
    )
    assert "直した本文" not in record.getMessage()


# --- review of #23: no truncated or lost replies ---------------------------------


def test_done_without_a_seen_start_waits_for_the_row():
    """Subscribed mid-stream: the local deltas are only the tail of the reply."""
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.text_append", 5, session_id=SESSION, message_id="m1", text="tail"),
            ev("delta.message_done", 6, session_id=SESSION, message_id="m1"),
        ],
    )
    assert replies == []
    [reply] = assembler.feed(final_row(display_text="the whole reply"))
    assert reply.text == "the whole reply"


def test_done_without_a_seen_start_still_uses_its_own_text():
    assembler = ReplyAssembler(SESSION)
    done = ev("delta.message_done", session_id=SESSION, message_id="m1", display_text="full")
    assert [r.text for r in assembler.feed(done)] == ["full"]


def test_done_with_no_text_waits_for_the_row():
    assembler = ReplyAssembler(SESSION)
    replies = feed_all(
        assembler,
        [
            ev("delta.message_start", 1, session_id=SESSION, message_id="m1"),
            ev("delta.message_done", 2, session_id=SESSION, message_id="m1"),
            final_row(display_text="real text"),
        ],
    )
    assert [r.text for r in replies] == ["real text"]


def test_empty_row_does_not_mark_the_reply_done():
    assembler = ReplyAssembler(SESSION)
    assert assembler.feed(final_row(display_text="")) == []
    assert [r.text for r in assembler.feed(final_row(display_text="later"))] == ["later"]


def test_row_resent_with_the_same_seq_gets_through():
    assembler = ReplyAssembler(SESSION)
    not_ready = ev(
        "message.assistant",
        5,
        session_id=SESSION,
        message_id="m1",
        display_text="draft",
        display_text_ready=False,
    )
    ready = ev("message.assistant", 5, session_id=SESSION, message_id="m1", display_text="ready")
    assert [r.text for r in feed_all(assembler, [not_ready, ready])] == ["ready"]


def test_session_id_is_required():
    with pytest.raises(TypeError):
        ReplyAssembler()  # type: ignore[call-arg]


def test_reply_carries_the_assemblers_session():
    assembler = ReplyAssembler(SESSION)
    [reply] = assembler.feed(ev("message.assistant", message_id="m1", display_text="x"))
    assert reply.session_id == SESSION


def test_long_final_text_is_cut_with_a_note(caplog):
    body = "字" * (MAX_REPLY_CHARS + 1)
    with caplog.at_level(logging.WARNING, logger="muse_discord_bridge.muse.events"):
        [reply] = ReplyAssembler(SESSION).feed(final_row(display_text=body))
    assert reply.text == "字" * MAX_REPLY_CHARS + "\n…(長すぎるため省略)"
    [record] = caplog.records
    assert "字" not in record.getMessage()


def test_final_text_at_the_limit_is_kept_whole(caplog):
    body = "x" * MAX_REPLY_CHARS
    with caplog.at_level(logging.WARNING, logger="muse_discord_bridge.muse.events"):
        [reply] = ReplyAssembler(SESSION).feed(final_row(display_text=body))
    assert reply.text == body
    assert caplog.records == []


# --- user messages (#17) -------------------------------------------------------------------


def relaying() -> ReplyAssembler:
    return ReplyAssembler(SESSION, relay_user_messages=True)


def test_a_user_row_is_returned_once_as_a_user_message_when_enabled():
    row = ev("message.user", 1, session_id=SESSION, message_id="u1", display_text="  hi \x07 ")
    assembler = relaying()
    assert assembler.feed(row) == [UserMessage(SESSION, "u1", "hi")]
    assert (
        assembler.feed(ev("message.user", 1, session_id=SESSION, message_id="u1", content="x"))
        == []
    )


def test_user_rows_are_not_returned_by_default():
    row = ev("message.user", 1, session_id=SESSION, message_id="u1", display_text="hi")
    assert ReplyAssembler(SESSION).feed(row) == []


def test_a_user_row_comes_again_in_a_fresh_assembler_as_a_replay():
    row = ev("message.user", 1, session_id=SESSION, message_id="u1", content="hi")
    assert relaying().feed(row) == [UserMessage(SESSION, "u1", "hi")]
    assert relaying().feed(row) == [UserMessage(SESSION, "u1", "hi")]  # the store drops it


@pytest.mark.parametrize(
    "row",
    [
        ev("message.user", 1, session_id=SESSION, message_id="u1", display_text="  "),
        ev("message.user", 1, session_id=SESSION, message_id="u1"),
        ev("message.user", 1, session_id=SESSION, display_text="no id"),
        ev("message.user", 1, session_id=SESSION, message_id="u1", role="assistant", content="x"),
        ev("message.user", 1, session_id=OTHER_SESSION, message_id="u1", content="x"),
    ],
)
def test_user_rows_that_are_not_a_message_are_ignored(row):
    assert relaying().feed(row) == []


def test_user_messages_and_replies_come_in_arrival_order():
    events = [
        ev("message.user", 1, session_id=SESSION, message_id="u1", content="q"),
        ev("message.assistant", 2, session_id=SESSION, message_id="m1", display_text="a"),
        ev("message.user", 3, session_id=SESSION, message_id="u2", content="q2"),
    ]
    got = feed_all(relaying(), events)
    assert [(type(r).__name__, r.message_id) for r in got] == [
        ("UserMessage", "u1"),
        ("AssistantReply", "m1"),
        ("UserMessage", "u2"),
    ]


def test_a_user_row_does_not_silently_evict_an_unfinished_reply(caplog):
    assembler = ReplyAssembler(SESSION, max_tracked=1, relay_user_messages=True)
    assembler.feed(ev("delta.message_start", 1, session_id=SESSION, message_id="m1"))
    with caplog.at_level(logging.WARNING):
        assembler.feed(ev("message.user", 1, session_id=SESSION, message_id="u1", content="hi"))
    assert any("unfinished reply" in r.getMessage() for r in caplog.records)


# --- the side chat's name (#76) -----------------------------------------------


def sessions_updated(title: Any = "旅行の計画", **session: Any) -> dict:
    """A ``sessions.updated`` event as a subscribed side chat gets it (seen on a device)."""
    return ev(
        "sessions.updated",
        change="updated",
        session_id=SESSION,
        updated_at_ms=1765843200000,
        session={
            "session_id": SESSION,
            "title": title,
            "snippet": "…",
            "archived": False,
            "is_thread": True,
            "is_primary": False,
            "pinned": False,
            "status": "idle",
            "unread_count": 1,
            "created_at": "2026-12-16T00:00:00Z",
            "updated_at": "2026-12-16T00:00:01Z",
            **session,
        },
    )


def test_session_title_reads_the_name_muse_gave_the_side_chat():
    assert session_title(sessions_updated(), SESSION) == "旅行の計画"


def test_session_title_cleans_the_name_for_a_discord_thread():
    # Discord thread names are one line of at most 100 characters.
    raw = "  旅行の\n計画\t\x07(案)  "
    assert session_title(sessions_updated(raw), SESSION) == "旅行の 計画 (案)"
    long = session_title(sessions_updated("あ" * 150), SESSION)
    assert long == "あ" * 100
    assert session_title(sessions_updated("a" * 99 + "  b"), SESSION) == "a" * 99


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(sessions_updated(""), id="empty-title"),
        pytest.param(sessions_updated(" \n\x00 "), id="blank-title"),
        pytest.param(sessions_updated(None), id="no-title"),
        pytest.param(sessions_updated(42), id="title-not-a-string"),
        pytest.param(sessions_updated(session_id=OTHER_SESSION), id="another-side-chat"),
        pytest.param(sessions_updated(session_id=None), id="session-without-id"),
        pytest.param(sessions_updated(session_id="x" * 600), id="session-id-too-long"),
        pytest.param({**sessions_updated(), "event": "sessions.created"}, id="other-event"),
        pytest.param({**sessions_updated(), "type": "chat_event"}, id="not-type-event"),
        pytest.param(ev("sessions.updated", session_id=SESSION), id="no-session"),
        pytest.param(ev("sessions.updated", session="旅行"), id="session-not-a-dict"),
        pytest.param({"event": "sessions.updated", "payload": []}, id="payload-not-a-dict"),
        pytest.param("not a dict", id="not-a-dict"),
    ],
)
def test_session_title_is_none_for_anything_else(event):
    assert session_title(event, SESSION) is None


def test_session_title_ignores_an_event_that_names_another_side_chat():
    event = sessions_updated()
    event["payload"]["session_id"] = OTHER_SESSION
    assert session_title(event, SESSION) is None


def test_session_title_takes_an_event_without_a_type_or_outer_session():
    event = sessions_updated()
    del event["type"]
    del event["payload"]["session_id"]
    assert session_title(event, SESSION) == "旅行の計画"


def test_session_title_reads_only_the_start_of_a_huge_title():
    # Bounded work on whatever the service sends: only the start is looked at.
    assert session_title(sessions_updated(" " * 5000 + "名前"), SESSION) is None


@pytest.mark.parametrize(
    "raw",
    [
        "\N{SLEEPING SYMBOL} 旅行の計画",
        "\N{HIGH VOLTAGE SIGN} 旅行の計画",
        "\N{BRAIN}  旅行の計画",
        "\N{WOMAN}\N{EMOJI MODIFIER FITZPATRICK TYPE-4}\N{ZERO WIDTH JOINER}"
        "\N{PERSONAL COMPUTER} 旅行の計画",
        "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} 旅行の計画",
        "\N{REGIONAL INDICATOR SYMBOL LETTER J}\N{REGIONAL INDICATOR SYMBOL LETTER P}旅行の計画",
    ],
)
def test_session_title_drops_the_leading_activity_emoji(raw):
    # On a device the title came as "<emoji> <name>" (change: "activity"): the emoji marks
    # what Muse is doing and may change while the name stays, so only the name counts.
    assert session_title(sessions_updated(raw), SESSION) == "旅行の計画"


def test_session_title_keeps_emoji_after_the_start_of_the_name():
    assert session_title(sessions_updated("\N{SLEEPING SYMBOL} 旅行 \N{AIRPLANE}"), SESSION) == (
        "旅行 \N{AIRPLANE}"
    )


@pytest.mark.parametrize(
    "raw", ["\N{SLEEPING SYMBOL}", "\N{SLEEPING SYMBOL} ", "\N{BRAIN}\N{VARIATION SELECTOR-16}  "]
)
def test_session_title_is_none_when_only_the_emoji_is_there(raw):
    assert session_title(sessions_updated(raw), SESSION) is None


@pytest.mark.parametrize("change", ["activity", "updated", None, 3])
def test_session_title_does_not_depend_on_the_kind_of_change(change):
    event = sessions_updated()
    event["payload"]["change"] = change
    assert session_title(event, SESSION) == "旅行の計画"


@pytest.mark.parametrize(
    "raw",
    [
        "1\N{VARIATION SELECTOR-16}\N{COMBINING ENCLOSING KEYCAP} 旅行の計画",
        "#\N{VARIATION SELECTOR-16}\N{COMBINING ENCLOSING KEYCAP} 旅行の計画",
        "*\N{COMBINING ENCLOSING KEYCAP} 旅行の計画",
        "\N{INFORMATION SOURCE}\N{VARIATION SELECTOR-16} 旅行の計画",
        "\N{DOUBLE EXCLAMATION MARK}\N{VARIATION SELECTOR-16} 旅行の計画",
        "\N{EXCLAMATION QUESTION MARK}\N{VARIATION SELECTOR-16} 旅行の計画",
        "\N{PART ALTERNATION MARK}\N{VARIATION SELECTOR-16} 旅行の計画",
        "\N{WAVING BLACK FLAG}\N{ZERO WIDTH JOINER}\N{SKULL AND CROSSBONES}"
        "\N{VARIATION SELECTOR-16} 旅行の計画",
    ],
)
def test_session_title_drops_keycaps_and_text_symbols_shown_as_emoji(raw):
    # #82: keycaps and symbols that are emoji only with VS16 were left in the name.
    assert session_title(sessions_updated(raw), SESSION) == "旅行の計画"


@pytest.mark.parametrize(
    "raw",
    [
        "\N{BLACK STAR} 旅行の計画",
        "\N{PARENTHESIZED IDEOGRAPH STOCK} 旅行の計画",
        "\N{INFORMATION SOURCE} 旅行の計画",  # no VS16: shown as a letter-like symbol
        "\N{EIGHTH NOTE} 旅行の計画",
        "1 旅行の計画",
        "#1 旅行の計画",
    ],
)
def test_session_title_keeps_symbols_that_are_not_emoji(raw):
    # #82: a name may begin with a symbol that is text, such as a star or ㈱.
    assert session_title(sessions_updated(raw), SESSION) == raw


# --- side chats seen from the main chat (#78) -----------------------------------------------


def test_side_chat_update_reads_another_side_chat_seen_from_the_main_chat():
    # On a device the main chat's subscription got this for side chats made in the app.
    event = sessions_updated(
        "\N{SLEEPING SYMBOL} 旅行の計画 [discord]", snippet="最新の\nメッセージ\x07"
    )

    assert side_chat_update(event) == SideChatUpdate(
        session_id=SESSION,
        name="旅行の計画 [discord]",
        snippet="最新の\nメッセージ",
        archived=False,
    )


def test_side_chat_update_keeps_the_whole_name_and_reads_archived():
    event = sessions_updated("あ" * 150 + " [discord]", archived=True)

    update = side_chat_update(event)

    assert update is not None
    assert update.name == "あ" * 150 + " [discord]"  # the marker may be past 100 characters
    assert update.archived is True


@pytest.mark.parametrize(
    ("session", "expected"),
    [
        ({"snippet": None}, ""),
        ({"snippet": 3}, ""),
        ({"title": ""}, ""),
        ({"title": "\N{SLEEPING SYMBOL}"}, ""),
    ],
)
def test_side_chat_update_takes_a_missing_snippet_or_blank_name_as_empty(session, expected):
    update = side_chat_update(sessions_updated(**session))
    assert update is not None
    assert (update.snippet if "snippet" in session else update.name) == expected


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(sessions_updated(None), id="no-title"),
        pytest.param(sessions_updated(42), id="title-not-a-string"),
        pytest.param(sessions_updated(is_primary=True), id="main-chat"),
        pytest.param(sessions_updated(is_thread=False), id="not-a-side-chat"),
        pytest.param(sessions_updated(session_id=None), id="session-without-id"),
        pytest.param(sessions_updated(session_id="x" * 600), id="session-id-too-long"),
        pytest.param({**sessions_updated(), "event": "sessions.created"}, id="other-event"),
        pytest.param({**sessions_updated(), "type": "chat_event"}, id="not-type-event"),
        pytest.param(ev("sessions.updated", session_id=SESSION), id="no-session"),
        pytest.param({"event": "sessions.updated", "payload": []}, id="payload-not-a-dict"),
        pytest.param("not a dict", id="not-a-dict"),
    ],
)
def test_side_chat_update_is_none_for_anything_else(event):
    assert side_chat_update(event) is None


def test_side_chat_update_ignores_an_event_that_names_another_chat_than_its_session():
    event = sessions_updated()
    event["payload"]["session_id"] = OTHER_SESSION
    assert side_chat_update(event) is None


def test_thread_name_counts_astral_emoji_as_one_code_point():
    name = "題" + "🧪" * 99
    assert session_title(sessions_updated(name + "余"), SESSION) == name
