"""Text sent to Muse, and Muse's replies cut to fit Discord (design 9.3)."""

from __future__ import annotations

import re

from muse_discord_bridge.discord_io.models import Attachment, ForumMessage
from muse_discord_bridge.muse.events import comparable_text

STARTER_NOTE = (
    "このサイドチャットは Discord のフォーラムスレッドと連携しています。"
    "あなたの返答は、そのスレッドへ投稿されます。"
)


SENT_PREFIX = "[Discord] スレッド「"
"""How every message the bridge sends to Muse begins (see :func:`format_for_muse`). The
echo of such a send comes back as a ``message.user`` row that starts the same way."""


_IDS_FORMAT = "(thread_id: {thread_id}, message_id: {message_id})"
"""The ids marker in the first line of every send; also the source of :data:`_IDS_MARKER`."""

_IDS_MARKER = re.compile(
    re.escape(_IDS_FORMAT).replace(r"\{thread_id\}", r"\d+").replace(r"\{message_id\}", r"\d+")
)
_INVISIBLE = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
_MARKDOWN_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")


def _normalised(text: str) -> str:
    """``text`` with the rewrites a Muse may apply undone (only for recognising an echo).

    Zero-width characters and a BOM go, every Unicode space (NBSP, full-width, ...) becomes
    a plain space, and Markdown backslash escapes are removed.
    """
    text = _INVISIBLE.sub("", text)
    text = "".join(" " if c != "\n" and c.isspace() else c for c in text)
    return comparable_text(_MARKDOWN_ESCAPE.sub(r"\1", text))


def is_bridge_send(text: str) -> bool:
    """Whether ``text`` is the echo of a message this bridge sent to Muse.

    True when, after undoing the rewrites above, it begins with :data:`SENT_PREFIX` or its
    first line holds the ids marker, wherever in the line it sits. A person's text that
    merely looks like this is dropped too: the safe side.
    """
    normalised = _normalised(text)
    first_line = normalised.split("\n", 1)[0]
    return normalised.startswith(SENT_PREFIX) or _IDS_MARKER.search(first_line) is not None


def format_for_muse(msg: ForumMessage) -> str:
    """Render a forum post as the side-chat message Muse reads.

    The header gives Muse the thread and author; the first post of a thread
    also says that replies go back to the thread. The content block is left
    out when there is no text, so an attachments-only post has no empty gap.
    """
    lines = [
        f"{SENT_PREFIX}{msg.thread_title}」 "
        + _IDS_FORMAT.format(thread_id=msg.thread_id, message_id=msg.message_id)
    ]
    if msg.is_starter:
        lines.append(STARTER_NOTE)
    lines.append(f"投稿者: {msg.author_name} ({msg.author_id})")
    if msg.content.strip():
        lines += ["", msg.content]
    if msg.attachments:
        lines += ["", "添付:", *(_attachment_line(a) for a in msg.attachments)]
    return "\n".join(lines)


MUSE_USER_HEADER = "**\N{MOBILE PHONE} Muse アプリのユーザーが送ったメッセージ**"


def format_muse_user_message(text: str) -> str:
    """Render a message a person typed in the Muse app for the Discord thread.

    A header names where it came from, and the text is quoted so it cannot be mistaken
    for a Muse reply. Mentions are disabled when it is posted, whatever the text says.
    """
    quoted = "\n".join(f"> {line}" if line else ">" for line in text.splitlines())
    return f"{MUSE_USER_HEADER}\n{quoted}"


def _attachment_line(attachment: Attachment) -> str:
    details = f"{attachment.size} bytes"
    if attachment.content_type:
        details = f"{attachment.content_type}, {details}"
    return f"- {attachment.filename} ({details}): {attachment.url}"


DISCORD_MESSAGE_LIMIT = 2000

# Japanese text rarely has spaces, so a sentence end is as good a place to cut as a space.
_SENTENCE_ENDS = frozenset("。！？")

_FENCE = "```"
_CLOSE = "\n" + _FENCE
# A fence line is ``` plus an info string without backticks; "```x = 1``` ..." is inline code.
_FENCE_LINE = re.compile(r"\s*```[^`]*")


def split_for_discord(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Cut `text` into messages of at most `limit` characters.

    Each cut goes at the last blank line that fits, else the last newline,
    else the last space or Japanese sentence end, else exactly at `limit`.
    The whitespace at a cut is dropped; everything else is kept, including the
    indentation at the start of a line. Lengths are in code points, as Discord
    counts them. Blank text gives no messages.

    A message that ends inside a ``` code block gets a closing fence, and the
    next one reopens the block with the same opening line (language included),
    both counted within `limit`.
    """
    if limit < 1:
        raise ValueError(f"limit must be positive, got {limit}")
    chunks: list[str] = []
    rest = text
    fence: str | None = None  # opening line of the block the previous chunk ended inside
    while True:
        rest = rest.lstrip("\n")
        if not rest.strip():
            return chunks
        prefix = f"{fence}\n" if fence else ""
        budget = limit - len(prefix)
        cut, resume = _find_cut(rest, budget)
        if resume < len(rest) and budget > len(_CLOSE) and _open_fence(rest[:cut], fence)[0]:
            # This chunk ends inside a code block: leave room to close it.
            budget -= len(_CLOSE)
            cut, resume = _find_cut(rest, budget)
            opener, start = _open_fence(rest[:cut], fence)
            if opener and start is not None and not rest[start:cut].partition("\n")[2].strip():
                # Do not end on an empty block. Move its opening line to the next
                # chunk, or, if the block starts this chunk, cut inside its first line.
                cut = resume = start if rest[:start].strip() else budget
        piece = rest[:cut].rstrip()
        fence, start = _open_fence(piece, fence)
        # An opening line cut in two cannot be reused to reopen the block.
        opener_cut = start is not None and not 0 <= rest.find("\n", start) <= cut
        rest = rest[resume:]
        if not piece:
            continue
        if (
            fence
            and not opener_cut
            and rest.strip()
            and len(prefix) + len(piece) + len(_CLOSE) <= limit
        ):
            piece += _CLOSE
        else:
            # The text ends here, the opening line was cut, or there is no room to close:
            # leave the fences as the text has them.
            fence = None
        chunks.append(prefix + piece)


def _open_fence(text: str, fence: str | None) -> tuple[str | None, int | None]:
    """Follow ``` lines through `text`, starting inside `fence` if it is set.

    Return the opening line of the block `text` ends inside (None if it ends
    outside any), and where that line starts in `text` (None if the block was
    opened before `text`).
    """
    start: int | None = None
    pos = 0
    for line in text.split("\n"):
        if _FENCE_LINE.fullmatch(line):
            fence, start = (line.strip(), pos) if fence is None else (None, None)
        pos += len(line) + 1
    return fence, start


def _find_cut(text: str, budget: int) -> tuple[int, int]:
    """Return (end of this chunk, start of the rest) for a chunk of at most `budget`."""
    if len(text) <= budget:
        return len(text), len(text)
    for finder in (_paragraph_cut, _line_cut, _word_cut):
        found = finder(text, budget)
        if found is not None and text[: found[0]].strip():
            return found
    return budget, budget


def _paragraph_cut(text: str, budget: int) -> tuple[int, int] | None:
    pos = text.rfind("\n\n", 0, budget + 2)
    return (pos, pos + 2) if pos > 0 else None


def _line_cut(text: str, budget: int) -> tuple[int, int] | None:
    pos = text.rfind("\n", 0, budget + 1)
    return (pos, pos + 1) if pos > 0 else None


def _word_cut(text: str, budget: int) -> tuple[int, int] | None:
    space = next((i for i in range(budget, 0, -1) if text[i].isspace()), None)
    after_stop = next((i + 1 for i in range(budget - 1, -1, -1) if text[i] in _SENTENCE_ENDS), None)
    if after_stop is not None and (space is None or after_stop > space):
        return after_stop, after_stop
    if space is None:
        return None
    # Skip the whole run of spaces, but stop at a newline so the next line keeps its indent.
    resume = space
    while resume < len(text) and text[resume].isspace() and text[resume] != "\n":
        resume += 1
    return space, resume
