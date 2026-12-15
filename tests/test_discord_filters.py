import discord
import pytest

from muse_discord_bridge.discord_io.filters import should_relay, skip_reason
from tests.fakes.fake_discord import (
    BOT_USER_ID,
    FORUM_CHANNEL_ID,
    OTHER_CHANNEL_ID,
    FakeAttachment,
    FakeMember,
    FakeMessage,
    FakeTextChannel,
    FakeThread,
)


def relay(message: FakeMessage, *, bot_user_id: int | None = BOT_USER_ID) -> bool:
    return should_relay(message, forum_channel_id=FORUM_CHANNEL_ID, bot_user_id=bot_user_id)


def reason(message: FakeMessage, *, bot_user_id: int | None = BOT_USER_ID) -> str | None:
    return skip_reason(message, forum_channel_id=FORUM_CHANNEL_ID, bot_user_id=bot_user_id)


def test_relays_a_user_post_in_a_forum_thread():
    message = FakeMessage(content="質問です")

    assert relay(message) is True
    assert reason(message) is None


def test_relays_a_reply():
    assert relay(FakeMessage(type=discord.MessageType.reply)) is True


def test_relays_attachments_without_text():
    assert relay(FakeMessage(content="", attachments=[FakeAttachment()])) is True


def test_skips_other_bots():
    message = FakeMessage(author=FakeMember(id=777, bot=True))

    assert relay(message) is False
    assert reason(message) == "bot_author"


def test_skips_its_own_messages_even_if_not_flagged_as_bot():
    message = FakeMessage(author=FakeMember(id=BOT_USER_ID, bot=False))

    assert relay(message) is False
    assert reason(message) == "own_message"


def test_bot_user_id_none_means_the_client_is_not_ready_and_only_bot_flag_applies():
    assert relay(FakeMessage(author=FakeMember(id=BOT_USER_ID)), bot_user_id=None) is True


def test_skips_webhook_messages():
    message = FakeMessage(webhook_id=4242)

    assert relay(message) is False
    assert reason(message) == "webhook"


def test_skips_channels_that_are_not_threads():
    message = FakeMessage(channel=FakeTextChannel())

    assert relay(message) is False
    assert reason(message) == "not_a_thread"


def test_skips_a_non_thread_channel_even_if_it_has_a_matching_parent_id():
    channel = FakeTextChannel(id=FORUM_CHANNEL_ID)
    channel.parent_id = FORUM_CHANNEL_ID  # type: ignore[attr-defined]

    assert reason(FakeMessage(channel=channel)) == "not_a_thread"


def test_skips_threads_of_other_channels():
    message = FakeMessage(channel=FakeThread(parent_id=OTHER_CHANNEL_ID))

    assert relay(message) is False
    assert reason(message) == "other_channel"


@pytest.mark.parametrize(
    "message_type",
    [
        discord.MessageType.thread_starter_message,
        discord.MessageType.pins_add,
        discord.MessageType.new_member,
        discord.MessageType.channel_name_change,
        discord.MessageType.chat_input_command,
    ],
)
def test_skips_system_messages(message_type):
    message = FakeMessage(type=message_type)

    assert relay(message) is False
    assert reason(message) == "system_message"


@pytest.mark.parametrize("content", ["", "   ", "\n\t"])
def test_skips_empty_posts(content):
    message = FakeMessage(content=content, attachments=[])

    assert relay(message) is False
    assert reason(message) == "empty"
