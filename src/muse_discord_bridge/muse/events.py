"""Reading Muse chat events and picking out the assistant replies that became final.

The input is the inner ``event`` dict of each ``{"type": "chat_event", "event": {...}}``
record of a musegadget ``subscribe_chat`` stream. The keys read here follow the
Muse Gadget SDK (design doc 3.3); they still need checking against a live
service (design doc 13). Nothing here does I/O.
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

MAX_ID_LENGTH = 512
"""Longest session or message id accepted, in characters."""

MAX_TEXT_BYTES = 64 * 1024
MAX_REPLY_CHARS = 20000
"""Longest final reply text returned, in characters; longer text is cut with a note."""

_CUT_NOTE = "\n…(長すぎるため省略)"
"""Most UTF-8 bytes of not-yet-final text kept per message; the rest is dropped."""

# C0 and C1 control characters except tab and newline, so relayed text cannot carry
# terminal escapes, and lone surrogates, which cannot be encoded for Discord.
_CONTROL_CHARACTERS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")

_FINAL_EVENTS = frozenset(("delta.message_done", "message.assistant"))
_REPLY_EVENTS = frozenset(("delta.message_start", "delta.text_append")) | _FINAL_EVENTS
# Rows are numbered by the chat itself; every other event is on the live numbering.
_ROW_EVENTS = frozenset(("message.user", "message.assistant"))


@dataclass(frozen=True)
class AssistantReply:
    """One assistant message of a side chat, with its final text.

    ``session_id`` is the assembler's side chat. ``parent_message_id``
    is the ``reply_to_message_id`` or ``parent_message_id`` of the message's events.
    """

    session_id: str
    message_id: str
    text: str
    parent_message_id: str | None


@dataclass(frozen=True)
class AssistantCorrection:
    """New final text for an assistant message already returned as an :class:`AssistantReply`.

    It comes from a later ``message.assistant`` row of the same subscription whose
    cleaned text differs from the text last returned for that message.
    """

    session_id: str
    message_id: str
    text: str


@dataclass(frozen=True)
class UserMessage:
    """One ``message.user`` row of a side chat: a message some user put in the chat.

    The bridge's own relayed posts come back as such rows too, so the bridge must still
    tell them apart (by message id, then by text) before it posts one to Discord (#17).
    Only produced by an assembler built with ``relay_user_messages=True``.
    """

    session_id: str
    message_id: str
    text: str


_SPACE_RUNS = re.compile("[ \t]+")
_BLANK_RUNS = re.compile("\n{3,}")


def comparable_text(text: str) -> str:
    """``text`` as compared to tell a real correction from a difference in whitespace.

    Runs of spaces and tabs become one space, spaces at the start and end of each line
    go, runs of blank lines become one, and blank lines at either end go. Only for
    comparing: the text relayed keeps its whitespace.
    """
    lines = (_SPACE_RUNS.sub(" ", line).strip(" ") for line in text.split("\n"))
    return _BLANK_RUNS.sub("\n\n", "\n".join(lines)).strip("\n")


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


MAX_TITLE_CHARS = 100
"""Longest side chat name returned, in characters: Discord's limit for a thread name."""

_TITLE_SCAN_CHARS = 1000
"""Only this much of a side chat name is looked at, whatever the service sends."""

_TITLE_SPACE_RUNS = re.compile(r"\s+")
# What joins or shapes an emoji: ZWJ, variation selectors, the keycap mark.
_EMOJI_JOINERS = frozenset("\u200d\ufe0e\ufe0f\u20e3")


def _is_emoji_part(char: str) -> bool:
    """Part of an emoji: a pictograph or other symbol (category So, regional indicators
    included), a skin tone, a tag character or a joiner."""
    code = ord(char)
    return (
        unicodedata.category(char) == "So"
        or char in _EMOJI_JOINERS
        or 0x1F3FB <= code <= 0x1F3FF  # skin tones
        or 0xE0020 <= code <= 0xE007F  # tags (subdivision flags)
    )


def _without_leading_emoji(title: str) -> str:
    """``title`` without the run of emoji at its start and the whitespace after it.

    On a device the title came as ``"<emoji> <name>"``: the emoji marks what Muse is doing
    and may change while the name stays (#76).
    """
    start = 0
    while start < len(title) and _is_emoji_part(title[start]):
        start += 1
    return title[start:].lstrip()


def session_title(event: Any, session_id: str) -> str | None:
    """The name Muse gave side chat ``session_id``, from a ``sessions.updated`` event (#76).

    The event's ``payload.session`` must be a dict whose ``session_id`` is ``session_id``,
    and the event must not name another chat. The ``title`` is made a Discord thread name:
    control characters go, runs of whitespace (newlines included) become one space, and it
    is trimmed and cut to :data:`MAX_TITLE_CHARS`. A run of emoji at the start (Muse's
    marker of what it is doing) is dropped first, so only the name counts. None for any other
    event, and for a title that is missing, not a string, blank or only emoji. The kind of
    change (``payload.change``) is not looked at.
    """
    if not isinstance(event, dict) or event.get("type", "event") != "event":
        return None
    if event_name(event) != "sessions.updated":
        return None
    session = _payload(event).get("session")
    if not isinstance(session, dict) or _valid_id(session.get("session_id")) != session_id:
        return None
    if _raw_session_id(event) and event_session_id(event) != session_id:
        return None
    title = session.get("title")
    if not isinstance(title, str):
        return None
    title = _TITLE_SPACE_RUNS.sub(" ", _strip_controls(title[:_TITLE_SCAN_CHARS])).strip()
    return _without_leading_emoji(title)[:MAX_TITLE_CHARS].strip() or None


def transcript_text(value: Any, message_id: str | None = None) -> str:
    """The assistant text in a ``transcript`` field; "" when there is none.

    A string is returned as is. A structured transcript is
    ``{"messages": [{"role", "id", "content": [{"type": "text", "text"}, ...]}, ...]}``:
    only assistant messages count, only those whose ``id`` is ``message_id`` when it
    is given, and of the last such message only the ``text`` items, one per line.
    """
    if isinstance(value, str):
        return value
    if not isinstance(value, dict) or not isinstance(value.get("messages"), list):
        return ""
    assistants = [
        message
        for message in value["messages"]
        if isinstance(message, dict)
        and message.get("role") == "assistant"
        and (message_id is None or message.get("id") == message_id)
    ]
    if not assistants or not isinstance(assistants[-1].get("content"), list):
        return ""
    return "\n".join(
        item["text"]
        for item in assistants[-1]["content"]
        if isinstance(item, dict)
        and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    )


def _strip_controls(text: str) -> str:
    return _CONTROL_CHARACTERS.sub("", text)


def _clean(text: str) -> str:
    return _strip_controls(text).strip()


def _completed_text(payload: dict, message_id: str) -> str:
    """The first non-empty of ``display_text``, ``transcript`` and ``content``, or ""."""
    for candidate in (
        payload.get("display_text"),
        transcript_text(payload.get("transcript"), message_id),
        payload.get("content"),
    ):
        if isinstance(candidate, str) and (text := _clean(candidate)):
            return text
    return ""


def _parent_id(payload: dict) -> str | None:
    return _valid_id(payload.get("reply_to_message_id") or payload.get("parent_message_id"))


def _truncate_utf8(text: str, limit: int) -> str:
    """At most ``limit`` UTF-8 bytes of ``text``, cut at a character boundary."""
    encoded = text.encode("utf-8")
    return text if len(encoded) <= limit else encoded[:limit].decode("utf-8", "ignore")


class _InProgress:
    """An assistant message seen but not final yet."""

    def __init__(self) -> None:
        self.started = False  # This assembler saw the message's delta.message_start.
        self.streamed = ""
        self.streamed_bytes = 0
        self.truncated = False
        self.row_text = ""  # From a message.assistant row not marked ready yet.
        self.parent_message_id: str | None = None

    def append(self, delta: str) -> bool:
        """Add streamed text up to MAX_TEXT_BYTES; True the first time text is dropped."""
        room = MAX_TEXT_BYTES - self.streamed_bytes
        kept = _truncate_utf8(delta, room)
        self.streamed += kept
        self.streamed_bytes += len(kept.encode("utf-8"))
        if kept == delta or self.truncated:
            return False
        self.truncated = True
        return True


class _Final:
    """An assistant message already returned; ``digest`` is that of its last returned text."""

    __slots__ = ("digest",)

    def __init__(self, text: str) -> None:
        self.digest = _digest(text)


def _digest(text: str) -> bytes:
    return hashlib.blake2b(comparable_text(text).encode("utf-8"), digest_size=16).digest()


class ReplyAssembler:
    """Follows one chat subscription and returns each assistant reply once, when final.

    Use one assembler per subscription stream and feed it every ``event`` in
    order. :meth:`feed` returns the replies that became final with that event, and the
    corrections of replies returned before:

    * Only ``delta.message_start`` / ``delta.text_append`` / ``delta.message_done`` /
      ``message.assistant`` events whose ``role`` is absent or ``"assistant"`` give
      replies. ``message.user`` never does: the bridge's own posts come back as user
      messages, and relaying them would loop. With ``relay_user_messages=True`` a
      ``message.user`` row (role absent or ``"user"``) with text gives one
      :class:`UserMessage` per message id; it is the bridge that must tell the echoes of
      its own posts from messages a person typed (#17). Status events, events of another
      chat (when both sides name one), and malformed events are ignored.
    * ``delta.text_append`` texts are joined per message id. The final text is the
      first non-empty of the final event's ``display_text``, ``transcript`` (see
      :func:`transcript_text`) and ``content``, a not-ready row's text, and the
      joined deltas. The deltas count only when this assembler saw the message's
      ``delta.message_start``: a subscription opened mid-stream holds just a tail.
    * A message is final on a ``message.assistant`` row (unless the row says
      ``display_text_ready: false``), or on ``delta.message_done`` when the done
      event carries text or the start was seen, whichever comes first, and only
      if the final text is non-empty. Otherwise the assembler keeps waiting, so a
      later row with the text is still returned.
    * Control characters other than tab and newline, and lone surrogates, are
      removed, and the text is trimmed. Text over :data:`MAX_REPLY_CHARS` is cut
      and ends with a note saying so.
    * Each message id is returned at most once as an :class:`AssistantReply`. A later
      ``message.assistant`` row for it that is ready and whose final text (cleaned
      and cut the same way) is non-empty and differs from the text last returned,
      other than in whitespace (:func:`comparable_text`), gives an
      :class:`AssistantCorrection`. Other events for it are ignored.
      Corrections are only seen within one subscription: a new assembler takes a
      replayed row for the first time and returns it as a reply.
    * ``seq`` repeats are replays and are dropped. Message rows (``message.user``,
      ``message.assistant``) and live events (deltas, statuses) are numbered
      apart, so each is compared only with its own series, as upstream does. A
      row may come again with the same ``seq`` when it changes, so only a lower
      row ``seq`` is a replay.

    Memory is bounded: at most ``max_tracked`` message ids (final or not) are
    remembered, least recently seen forgotten first, and at most
    :data:`MAX_TEXT_BYTES` of unfinished text is kept per message. A forgotten
    id can be returned again; the store's dedupe on message id catches that.
    """

    def __init__(
        self, session_id: str, *, max_tracked: int = 1024, relay_user_messages: bool = False
    ) -> None:
        if max_tracked < 1:
            raise ValueError("max_tracked must be at least 1")
        self._session_id = session_id
        self._relay_user_messages = relay_user_messages
        self._max_tracked = max_tracked
        # Message id -> its unfinished state, or what was last returned once it is final.
        self._tracked: OrderedDict[str, _InProgress | _Final] = OrderedDict()
        # Message rows carry the chat's own numbering; live delta and status events
        # carry another. Each is checked only against its own series.
        self._last_seq: dict[str, int] = {}

    def feed(self, event: dict) -> list[AssistantReply | AssistantCorrection | UserMessage]:
        """Read one chat event; returns the replies that became final with it, or a
        correction of a reply returned before, or (``relay_user_messages`` only) a
        :class:`UserMessage`."""
        if not isinstance(event, dict) or event.get("type") != "event":
            return []
        payload = event.get("payload")
        if not isinstance(payload, dict) or not self._in_session(event) or self._replayed(event):
            return []
        name = event_name(event)
        if name == "message.user":
            return self._user_message(payload, event)
        if name not in _REPLY_EVENTS or payload.get("role") not in (None, "assistant"):
            return []
        message_id = event_message_id(event)
        if message_id is None:
            return []
        progress = self._progress(message_id)
        if isinstance(progress, _Final):
            return self._correction(name, payload, message_id, progress)
        progress.parent_message_id = _parent_id(payload) or progress.parent_message_id
        if name == "delta.message_start":
            progress.started = True
        if name == "delta.text_append" and isinstance(payload.get("text"), str):
            first_cut = progress.append(_strip_controls(payload["text"]))
            if first_cut:
                log.warning(
                    "reply text over %d bytes was cut",
                    MAX_TEXT_BYTES,
                    extra={"session_id": self._session_id, "muse_message_id": message_id},
                )
        if name == "message.assistant" and payload.get("display_text_ready") is False:
            row_text = _completed_text(payload, message_id)
            progress.row_text = _truncate_utf8(row_text, MAX_TEXT_BYTES) or progress.row_text
            return []
        if name not in _FINAL_EVENTS:
            return []
        own_text = _completed_text(payload, message_id)
        if name == "delta.message_done" and not own_text and not progress.started:
            return []  # Subscribed mid-stream: the deltas are a tail; wait for the row.
        # Deltas are the whole reply only when this assembler saw the message start.
        streamed = _clean(progress.streamed) if progress.started else ""
        text = own_text or progress.row_text or streamed
        if not text:
            return []  # Not final yet: a later event (such as the row) may carry the text.
        text = self._capped(text, message_id)
        self._tracked[message_id] = _Final(text)
        return [
            AssistantReply(
                session_id=self._session_id,
                message_id=message_id,
                text=text,
                parent_message_id=progress.parent_message_id,
            )
        ]

    def _user_message(
        self, payload: dict, event: dict
    ) -> list[AssistantReply | AssistantCorrection | UserMessage]:
        """A ``message.user`` row as a :class:`UserMessage`, once per message id."""
        if not self._relay_user_messages or payload.get("role") not in (None, "user"):
            return []
        message_id = event_message_id(event)
        if message_id is None or message_id in self._tracked:
            return []  # a row that comes again as it changes is not a new message
        text = ""
        for candidate in (payload.get("display_text"), payload.get("content"), payload.get("text")):
            if isinstance(candidate, str) and (text := _clean(candidate)):
                break
        if not text:
            return []
        self._track(message_id, _Final(text))
        return [
            UserMessage(
                session_id=self._session_id,
                message_id=message_id,
                text=self._capped(text, message_id),
            )
        ]

    def _correction(
        self, name: str, payload: dict, message_id: str, final: _Final
    ) -> list[AssistantReply | AssistantCorrection]:
        """A correction when a ready row brings new non-empty text for a returned reply."""
        if name != "message.assistant" or payload.get("display_text_ready") is False:
            return []
        text = _completed_text(payload, message_id)
        if not text:
            return []
        text = self._capped(text, message_id)
        digest = _digest(text)
        if digest == final.digest:
            return []
        final.digest = digest
        log.info(
            "a reply already final was corrected",
            extra={"session_id": self._session_id, "muse_message_id": message_id},
        )
        return [AssistantCorrection(session_id=self._session_id, message_id=message_id, text=text)]

    def _capped(self, text: str, message_id: str) -> str:
        if len(text) <= MAX_REPLY_CHARS:
            return text
        log.warning(
            "reply over %d characters was cut",
            MAX_REPLY_CHARS,
            extra={"session_id": self._session_id, "muse_message_id": message_id},
        )
        return text[:MAX_REPLY_CHARS] + _CUT_NOTE

    def _in_session(self, event: dict) -> bool:
        if not _raw_session_id(event):
            return True  # Like upstream, an event that names no chat counts as this one.
        session = event_session_id(event)
        if session is None:
            return False  # Malformed: it cannot be shown to belong here.
        return session == self._session_id

    def _replayed(self, event: dict) -> bool:
        """True when ``seq`` is not past the last one of its series; else records it."""
        seq = event.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            return False
        series = "row" if event_name(event) in _ROW_EVENTS else "live"
        last = self._last_seq.get(series)
        # A row may be re-sent with the same seq when it changes (not ready -> ready);
        # duplicates are caught by message id. Live events never repeat a seq.
        if last is not None and (seq < last if series == "row" else seq <= last):
            return True
        self._last_seq[series] = seq
        return False

    def _progress(self, message_id: str) -> _InProgress | _Final:
        """The message's unfinished state (new if unseen), or its :class:`_Final` record."""
        if message_id in self._tracked:
            self._tracked.move_to_end(message_id)
            return self._tracked[message_id]
        progress = _InProgress()
        self._track(message_id, progress)
        return progress

    def _track(self, message_id: str, entry: _InProgress | _Final) -> None:
        """Remember ``entry``, forgetting the least recently seen ids beyond ``max_tracked``."""
        self._tracked[message_id] = entry
        self._tracked.move_to_end(message_id)
        while len(self._tracked) > self._max_tracked:
            dropped_id, dropped = self._tracked.popitem(last=False)
            if isinstance(dropped, _InProgress):
                log.warning(
                    "forgot an unfinished reply to stay within max_tracked",
                    extra={"session_id": self._session_id, "muse_message_id": dropped_id},
                )
