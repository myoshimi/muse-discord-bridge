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
