"""Reading Muse chat events and picking out the assistant replies that became final.

The input is the inner ``event`` dict of each ``{"type": "chat_event", "event": {...}}``
record of a musegadget ``subscribe_chat`` stream. The keys read here follow the
Muse Gadget SDK (design doc 3.3); they still need checking against a live
service (design doc 13). Nothing here does I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MAX_ID_LENGTH = 512
"""Longest session or message id accepted, in characters."""


@dataclass(frozen=True)
class AssistantReply:
    """One assistant message of a side chat, with its final text."""

    session_id: str | None
    message_id: str
    text: str
    parent_message_id: str | None


def _payload(event: dict) -> dict:
    payload = event.get("payload")
    return payload if isinstance(payload, dict) else {}


def _valid_id(value: Any) -> str | None:
    if isinstance(value, str) and value and len(value) <= MAX_ID_LENGTH:
        return value
    return None


def event_name(event: dict) -> str | None:
    """The event's name, such as ``"message.assistant"``, or None."""
    name = event.get("event")
    return name if isinstance(name, str) else None


def event_session_id(event: dict) -> str | None:
    """``payload.session_id``, else ``event.session_id``; None when absent or malformed."""
    return _valid_id(_raw_session_id(event))


def _raw_session_id(event: dict) -> Any:
    return _payload(event).get("session_id") or event.get("session_id")


def event_message_id(event: dict) -> str | None:
    """``payload.message_id``, ``event.message_id``, then ``payload.id``.

    The first one present is the id; None when it is missing or malformed
    (not a string, or longer than :data:`MAX_ID_LENGTH`).
    """
    payload = _payload(event)
    return _valid_id(payload.get("message_id") or event.get("message_id") or payload.get("id"))


_REPLY_EVENTS = frozenset(
    ("delta.message_start", "delta.text_append", "delta.message_done", "message.assistant")
)

_ROW_EVENTS = frozenset(("message.user", "message.assistant"))


def _parent_id(payload: dict) -> str | None:
    return _valid_id(payload.get("reply_to_message_id") or payload.get("parent_message_id"))


class _InProgress:
    """An assistant message seen but not yet final."""

    def __init__(self) -> None:
        self.text = ""
        self.parent_message_id: str | None = None


class ReplyAssembler:
    """Follows one chat subscription and returns each assistant reply once, when final."""

    def __init__(self, session_id: str | None = None, *, max_tracked: int = 1024) -> None:
        self._session_id = session_id
        self._in_progress: dict[str, _InProgress] = {}
        self._done: set[str] = set()
        # Message rows carry the chat's own numbering; live delta and status events
        # carry another. Each is checked only against its own series.
        self._last_seq: dict[str, int] = {}

    def _in_session(self, event: dict) -> bool:
        if not _raw_session_id(event):
            return True  # Like upstream, an event that names no chat counts as this one.
        session = event_session_id(event)
        if session is None:
            return False  # Malformed: it cannot be shown to belong here.
        return self._session_id is None or session == self._session_id

    def _replayed(self, event: dict) -> bool:
        """True when ``seq`` is not past the last one of its series; else records it."""
        seq = event.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            return False
        series = "row" if event_name(event) in _ROW_EVENTS else "live"
        last = self._last_seq.get(series)
        if last is not None and seq <= last:
            return True
        self._last_seq[series] = seq
        return False

    def feed(self, event: dict) -> list[AssistantReply]:
        """Read one chat event; returns the replies that became final with it."""
        if not isinstance(event, dict) or event.get("type") != "event":
            return []
        payload = event.get("payload")
        if not isinstance(payload, dict) or not self._in_session(event) or self._replayed(event):
            return []
        name = event_name(event)
        if name not in _REPLY_EVENTS or payload.get("role") not in (None, "assistant"):
            return []
        message_id = event_message_id(event)
        if message_id is None or message_id in self._done:
            return []
        progress = self._in_progress.setdefault(message_id, _InProgress())
        progress.parent_message_id = _parent_id(payload) or progress.parent_message_id
        if name == "delta.text_append" and isinstance(payload.get("text"), str):
            progress.text += payload["text"]
        if name not in ("delta.message_done", "message.assistant"):
            return []
        del self._in_progress[message_id]
        self._done.add(message_id)
        text = payload.get("display_text")
        if not isinstance(text, str):
            text = progress.text
        return [
            AssistantReply(
                session_id=event_session_id(event) or self._session_id,
                message_id=message_id,
                text=text,
                parent_message_id=progress.parent_message_id,
            )
        ]
