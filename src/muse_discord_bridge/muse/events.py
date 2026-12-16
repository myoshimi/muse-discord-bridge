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

_VS15 = "\ufe0e"
_VS16 = "\ufe0f"
_ZWJ = "\u200d"
_KEYCAP = "\u20e3"
_KEYCAP_BASES = frozenset("0123456789#*")

# Extended_Pictographic of Unicode's emoji-data.txt (emoji 15.1), as code point ranges. A
# symbol in the BMP among these is an emoji only when it is shown as one by default (below)
# or is followed by VS16; elsewhere (``★``, ``ℹ`` without VS16) it is text.
_PICTOGRAPHIC_BMP = (
    (0x00A9, 0x00A9), (0x00AE, 0x00AE), (0x203C, 0x203C), (0x2049, 0x2049),
    (0x2122, 0x2122), (0x2139, 0x2139), (0x2194, 0x2199), (0x21A9, 0x21AA),
    (0x231A, 0x231B), (0x2328, 0x2328), (0x2388, 0x2388), (0x23CF, 0x23CF),
    (0x23E9, 0x23F3), (0x23F8, 0x23FA), (0x24C2, 0x24C2), (0x25AA, 0x25AB),
    (0x25B6, 0x25B6), (0x25C0, 0x25C0), (0x25FB, 0x25FE), (0x2600, 0x2605),
    (0x2607, 0x2612), (0x2614, 0x2685), (0x2690, 0x2705), (0x2708, 0x2712),
    (0x2714, 0x2714), (0x2716, 0x2716), (0x271D, 0x271D), (0x2721, 0x2721),
    (0x2728, 0x2728), (0x2733, 0x2734), (0x2744, 0x2744), (0x2747, 0x2747),
    (0x274C, 0x274C), (0x274E, 0x274E), (0x2753, 0x2755), (0x2757, 0x2757),
    (0x2763, 0x2767), (0x2795, 0x2797), (0x27A1, 0x27A1), (0x27B0, 0x27B0),
    (0x27BF, 0x27BF), (0x2934, 0x2935), (0x2B05, 0x2B07), (0x2B1B, 0x2B1C),
    (0x2B50, 0x2B50), (0x2B55, 0x2B55), (0x3030, 0x3030), (0x303D, 0x303D),
    (0x3297, 0x3297), (0x3299, 0x3299),
)  # fmt: skip
# Emoji_Presentation in the BMP: shown as emoji without VS16.
_EMOJI_PRESENTATION_BMP = (
    (0x231A, 0x231B), (0x23E9, 0x23EC), (0x23F0, 0x23F0), (0x23F3, 0x23F3),
    (0x25FD, 0x25FE), (0x2614, 0x2615), (0x2648, 0x2653), (0x267F, 0x267F),
    (0x2693, 0x2693), (0x26A1, 0x26A1), (0x26AA, 0x26AB), (0x26BD, 0x26BE),
    (0x26C4, 0x26C5), (0x26CE, 0x26CE), (0x26D4, 0x26D4), (0x26EA, 0x26EA),
    (0x26F2, 0x26F3), (0x26F5, 0x26F5), (0x26FA, 0x26FA), (0x26FD, 0x26FD),
    (0x2705, 0x2705), (0x270A, 0x270B), (0x2728, 0x2728), (0x274C, 0x274C),
    (0x274E, 0x274E), (0x2753, 0x2755), (0x2757, 0x2757), (0x2795, 0x2797),
    (0x27B0, 0x27B0), (0x27BF, 0x27BF), (0x2B1B, 0x2B1C), (0x2B50, 0x2B50),
    (0x2B55, 0x2B55),
)  # fmt: skip
# Beyond the BMP every one of these counts, whatever its default presentation.
_PICTOGRAPHIC_SMP = (
    (0x1F000, 0x1F0FF), (0x1F10D, 0x1F10F), (0x1F12F, 0x1F12F), (0x1F16C, 0x1F171),
    (0x1F17E, 0x1F17F), (0x1F18E, 0x1F18E), (0x1F191, 0x1F19A), (0x1F1AD, 0x1F1E5),
    (0x1F201, 0x1F20F), (0x1F21A, 0x1F21A), (0x1F22F, 0x1F22F), (0x1F232, 0x1F23A),
    (0x1F23C, 0x1F23F), (0x1F249, 0x1F3FA), (0x1F400, 0x1F53D), (0x1F546, 0x1F64F),
    (0x1F680, 0x1F6FF), (0x1F774, 0x1F77F), (0x1F7D5, 0x1F7FF), (0x1F80C, 0x1F80F),
    (0x1F848, 0x1F84F), (0x1F85A, 0x1F85F), (0x1F888, 0x1F88F), (0x1F8AE, 0x1F8FF),
    (0x1F90C, 0x1F93A), (0x1F93C, 0x1F945), (0x1F947, 0x1FAFF), (0x1FC00, 0x1FFFD),
)  # fmt: skip


def _in(code: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(low <= code <= high for low, high in ranges)


def _is_pictographic(char: str) -> bool:
    code = ord(char)
    return _in(code, _PICTOGRAPHIC_SMP if code > 0xFFFF else _PICTOGRAPHIC_BMP)


def _is_regional_indicator(code: int) -> bool:
    """Half of a flag."""
    return 0x1F1E6 <= code <= 0x1F1FF


def _is_modifier(char: str) -> bool:
    """What may follow an emoji inside it: a variation selector, the keycap mark, a skin
    tone or a tag character (subdivision flags)."""
    code = ord(char)
    return (
        char in (_VS15, _VS16, _KEYCAP)
        or 0x1F3FB <= code <= 0x1F3FF  # skin tones
        or 0xE0020 <= code <= 0xE007F  # tags
    )


def _emoji_end(text: str, start: int) -> int:
    """Where the emoji at ``text[start]`` ends; ``start`` when no emoji begins there.

    An emoji is a keycap (``1️⃣``, ``#️⃣``), a regional indicator (half a flag), or a
    pictograph (Extended_Pictographic) that is shown as an emoji: beyond the BMP always, in
    the BMP when it is by default or VS16 follows (``ℹ️``, ``‼️``, but not ``★``). Then come
    its modifiers and the pictographs joined to it with ZWJ.
    """
    char = text[start]
    after = text[start + 1 : start + 3]
    code = ord(char)
    if char in _KEYCAP_BASES:
        if after[:1] == _KEYCAP:
            end = start + 2
        elif after == _VS16 + _KEYCAP:
            end = start + 3
        else:
            return start
    elif _is_regional_indicator(code) or (
        _is_pictographic(char)
        and (code > 0xFFFF or _in(code, _EMOJI_PRESENTATION_BMP) or after[:1] == _VS16)
    ):
        end = start + 1
    else:
        return start
    while end < len(text):
        if _is_modifier(text[end]):
            end += 1
        elif text[end] == _ZWJ and end + 1 < len(text) and _is_pictographic(text[end + 1]):
            end += 2
        else:
            break
    return end


def _without_leading_emoji(title: str) -> str:
    """``title`` without the run of emoji at its start and the whitespace after it.

    On a device the title came as ``"<emoji> <name>"``: the emoji marks what Muse is doing
    and may change while the name stays (#76). A symbol that is text (``★``, ``㈱``) stays.
    """
    start = 0
    while start < len(title) and (end := _emoji_end(title, start)) > start:
        start = end
    return title[start:].lstrip()


def _side_chat_name(title: str) -> str:
    """A side chat's ``title`` as its name: control characters dropped, whitespace runs made
    one space, trimmed, and the leading emoji removed. Only the start is read."""
    title = _TITLE_SPACE_RUNS.sub(" ", _strip_controls(title[:_TITLE_SCAN_CHARS])).strip()
    return _without_leading_emoji(title)


def _updated_session(event: Any) -> dict | None:
    """``payload.session`` of a ``sessions.updated`` event, when it names a valid side chat
    and the event does not name another chat; else None."""
    if not isinstance(event, dict) or event.get("type", "event") != "event":
        return None
    if event_name(event) != "sessions.updated":
        return None
    session = _payload(event).get("session")
    if not isinstance(session, dict):
        return None
    session_id = _valid_id(session.get("session_id"))
    if session_id is None:
        return None
    if _raw_session_id(event) and event_session_id(event) != session_id:
        return None
    return session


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
    session = _updated_session(event)
    if session is None or session.get("session_id") != session_id:
        return None
    title = session.get("title")
    if not isinstance(title, str):
        return None
    return _side_chat_name(title)[:MAX_TITLE_CHARS].strip() or None


MAX_SNIPPET_CHARS = 1000
"""Most characters of a side chat's ``snippet`` kept."""


@dataclass(frozen=True)
class SideChatUpdate:
    """A ``sessions.updated`` event about some side chat, as the main chat's subscription
    gets it for every side chat that gets a message (#78).

    ``name`` is the ``title`` without its leading emoji, cleaned as by :func:`session_title`
    but not cut to a thread name's length ("" when blank or only emoji). ``snippet`` is the
    latest message's start, without control characters other than newlines and tabs, at most
    :data:`MAX_SNIPPET_CHARS` ("" when absent). ``archived``: the side chat is archived.
    """

    session_id: str
    name: str
    snippet: str
    archived: bool


def side_chat_update(event: Any) -> SideChatUpdate | None:
    """The side chat a ``sessions.updated`` event is about, or None (#78).

    None for any other event, for the main chat (``is_primary``) or a session that is not a
    side chat (``is_thread: false``), and when the title is missing or not a string (such an
    event says nothing about the name). The event must not name another chat than its
    ``payload.session.session_id``.
    """
    session = _updated_session(event)
    if session is None or session.get("is_primary") is True or session.get("is_thread") is False:
        return None
    title = session.get("title")
    if not isinstance(title, str):
        return None
    snippet = session.get("snippet")
    return SideChatUpdate(
        session_id=session["session_id"],
        name=_side_chat_name(title),
        snippet=_clean(snippet[:MAX_SNIPPET_CHARS]) if isinstance(snippet, str) else "",
        archived=session.get("archived") is True,
    )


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

    __slots__ = ("digest", "done_source")

    def __init__(self, text: str, *, done_source: str | None = None) -> None:
        self.digest = _digest(text)
        # Until the first ready row, remember where message_done got its text (#79).
        self.done_source = done_source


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
    * Each message id is tracked separately for the user and the assistant (#87).
      It is returned at most once as an :class:`AssistantReply`. A later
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
        # (role, message id) -> unfinished or final. Both roles share the same memory bound.
        self._tracked: OrderedDict[tuple[str, str], _InProgress | _Final] = OrderedDict()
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
        key = ("assistant", message_id)
        progress = self._progress(key)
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
        done_source = None
        if name == "delta.message_done":
            done_source = "done" if own_text else "draft" if progress.row_text else "stream"
        self._tracked[key] = _Final(text, done_source=done_source)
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
        if message_id is None or ("user", message_id) in self._tracked:
            return []  # a row that comes again as it changes is not a new message
        text = ""
        for candidate in (payload.get("display_text"), payload.get("content"), payload.get("text")):
            if isinstance(candidate, str) and (text := _clean(candidate)):
                break
        if not text:
            return []
        self._track(("user", message_id), _Final(text))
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
        if final.done_source is not None:
            # Count each pair once, after the very same cleaning and comparison as an edit.
            # Replayed rows and later corrections must not inflate the sample.
            log.info(
                "compared the first ready assistant row after message_done",
                extra={"text_source": final.done_source, "different": digest != final.digest},
            )
            final.done_source = None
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

    def _progress(self, key: tuple[str, str]) -> _InProgress | _Final:
        """The message's unfinished state (new if unseen), or its :class:`_Final` record."""
        if key in self._tracked:
            self._tracked.move_to_end(key)
            return self._tracked[key]
        progress = _InProgress()
        self._track(key, progress)
        return progress

    def _track(self, key: tuple[str, str], entry: _InProgress | _Final) -> None:
        """Remember ``entry``, forgetting the least recently seen ids beyond ``max_tracked``."""
        self._tracked[key] = entry
        self._tracked.move_to_end(key)
        while len(self._tracked) > self._max_tracked:
            (_, dropped_id), dropped = self._tracked.popitem(last=False)
            if isinstance(dropped, _InProgress):
                log.warning(
                    "forgot an unfinished reply to stay within max_tracked",
                    extra={"session_id": self._session_id, "muse_message_id": dropped_id},
                )
