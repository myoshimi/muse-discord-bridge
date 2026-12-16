"""Plain data copied out of discord.py objects, so the rest of the bridge never touches them."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import discord


@dataclass(frozen=True)
class Attachment:
    filename: str
    url: str
    content_type: str | None
    size: int


@dataclass(frozen=True)
class ForumMessage:
    """A post in a thread of the bridged forum channel."""

    guild_id: int
    forum_channel_id: int
    thread_id: int
    thread_title: str
    message_id: int
    author_id: int
    author_name: str
    content: str
    attachments: tuple[Attachment, ...]
    is_starter: bool
    created_at: datetime
    thread_locked: bool = False


def to_forum_message(message: discord.Message) -> ForumMessage:
    """Copy what the bridge needs out of a message posted in a forum thread.

    `content` is `clean_content`, so mentions read as `@name` / `#channel`
    rather than `<@id>`. A forum post's first message has the same ID as its
    thread, which is how `is_starter` is decided.
    """
    thread = message.channel
    if not isinstance(thread, discord.Thread):
        raise TypeError(f"expected a message in a discord.Thread, got {type(thread).__name__}")
    return ForumMessage(
        guild_id=thread.guild.id,
        forum_channel_id=thread.parent_id,
        thread_id=thread.id,
        thread_title=thread.name,
        thread_locked=thread.locked,
        message_id=message.id,
        author_id=message.author.id,
        author_name=message.author.display_name,
        content=message.clean_content,
        attachments=tuple(
            Attachment(
                filename=attachment.filename,
                url=attachment.url,
                content_type=attachment.content_type,
                size=attachment.size,
            )
            for attachment in message.attachments
        ),
        is_starter=message.id == thread.id,
        created_at=message.created_at,
    )
