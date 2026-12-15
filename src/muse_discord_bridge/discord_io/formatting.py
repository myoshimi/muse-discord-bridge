"""Text sent to Muse, and Muse's replies cut to fit Discord (design 9.3)."""

from __future__ import annotations

from muse_discord_bridge.discord_io.models import Attachment, ForumMessage

STARTER_NOTE = (
    "このサイドチャットは Discord のフォーラムスレッドと連携しています。"
    "あなたの返答は、そのスレッドへ投稿されます。"
)


def format_for_muse(msg: ForumMessage) -> str:
    """Render a forum post as the side-chat message Muse reads.

    The header gives Muse the thread and author; the first post of a thread
    also says that replies go back to the thread. The content block is left
    out when there is no text, so an attachments-only post has no empty gap.
    """
    lines = [
        f"[Discord] スレッド「{msg.thread_title}」 "
        f"(thread_id: {msg.thread_id}, message_id: {msg.message_id})"
    ]
    if msg.is_starter:
        lines.append(STARTER_NOTE)
    lines.append(f"投稿者: {msg.author_name} ({msg.author_id})")
    if msg.content.strip():
        lines += ["", msg.content]
    if msg.attachments:
        lines += ["", "添付:", *(_attachment_line(a) for a in msg.attachments)]
    return "\n".join(lines)


def _attachment_line(attachment: Attachment) -> str:
    details = f"{attachment.size} bytes"
    if attachment.content_type:
        details = f"{attachment.content_type}, {details}"
    return f"- {attachment.filename} ({details}): {attachment.url}"


DISCORD_MESSAGE_LIMIT = 2000

# Japanese text rarely has spaces, so a sentence end is as good a place to cut as a space.
_SENTENCE_ENDS = frozenset("。！？")


def split_for_discord(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Cut `text` into messages of at most `limit` characters.

    Each cut goes at the last blank line that fits, else the last newline,
    else the last space or Japanese sentence end, else exactly at `limit`.
    The whitespace at a cut is dropped; everything else is kept, including the
    indentation at the start of a line. Lengths are in code points, as Discord
    counts them. Blank text gives no messages.
    """
    if limit < 1:
        raise ValueError(f"limit must be positive, got {limit}")
    chunks: list[str] = []
    rest = text
    while True:
        rest = rest.lstrip("\n")
        if not rest.strip():
            return chunks
        cut, resume = _find_cut(rest, limit)
        piece = rest[:cut].rstrip()
        if piece:
            chunks.append(piece)
        rest = rest[resume:]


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
