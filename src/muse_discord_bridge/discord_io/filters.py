"""Which Discord messages are relayed to Muse (design 9.1, step 1).

Skipping bots, the bridge itself and webhooks is the Discord half of the loop
prevention in design section 10: the bridge's own replies in a thread must
never be sent back to Muse.
"""

from __future__ import annotations

import discord

_RELAYED_TYPES = frozenset({discord.MessageType.default, discord.MessageType.reply})


def skip_reason(
    message: discord.Message, *, forum_channel_id: int, bot_user_id: int | None
) -> str | None:
    """Return why `message` is not relayed, or None if it should be.

    The reason is a short fixed token meant for logs: `own_message`,
    `bot_author`, `webhook`, `not_a_thread`, `other_channel`,
    `system_message` or `empty`.

    `bot_user_id` is the bridge's own user ID (`client.user.id`); None before
    the client is ready, in which case only the `author.bot` flag applies.
    """
    author = message.author
    if bot_user_id is not None and author.id == bot_user_id:
        return "own_message"
    if author.bot:
        return "bot_author"
    if message.webhook_id is not None:
        return "webhook"
    channel = message.channel
    # A real type check rather than "has a parent_id": text channels have
    # category IDs and other look-alikes, and only threads are bridged.
    if not isinstance(channel, discord.Thread):
        return "not_a_thread"
    if channel.parent_id != forum_channel_id:
        return "other_channel"
    if message.type not in _RELAYED_TYPES:
        return "system_message"
    if not message.content.strip() and not message.attachments:
        return "empty"
    return None


def should_relay(
    message: discord.Message, *, forum_channel_id: int, bot_user_id: int | None
) -> bool:
    """True if `message` is a user's post in a thread of the bridged forum."""
    return skip_reason(message, forum_channel_id=forum_channel_id, bot_user_id=bot_user_id) is None
