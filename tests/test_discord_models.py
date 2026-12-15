import dataclasses

import pytest

from muse_discord_bridge.discord_io.models import Attachment, ForumMessage, to_forum_message
from tests.fakes.fake_discord import (
    CREATED_AT,
    FORUM_CHANNEL_ID,
    GUILD_ID,
    THREAD_ID,
    FakeAttachment,
    FakeGuild,
    FakeMember,
    FakeMessage,
    FakeTextChannel,
    FakeThread,
)


def test_copies_thread_message_and_author_fields():
    message = FakeMessage(
        id=THREAD_ID + 1,
        channel=FakeThread(id=THREAD_ID, name="Bot の質問", guild=FakeGuild(id=GUILD_ID)),
        author=FakeMember(id=501, display_name="Alice さん", name="alice"),
        content="本文",
    )

    assert to_forum_message(message) == ForumMessage(
        guild_id=GUILD_ID,
        forum_channel_id=FORUM_CHANNEL_ID,
        thread_id=THREAD_ID,
        thread_title="Bot の質問",
        message_id=THREAD_ID + 1,
        author_id=501,
        author_name="Alice さん",
        content="本文",
        attachments=(),
        is_starter=False,
        created_at=CREATED_AT,
    )


def test_content_uses_clean_content_so_mentions_are_readable():
    message = FakeMessage(content="<@501> 見て", clean_content="@Alice さん 見て")

    assert to_forum_message(message).content == "@Alice さん 見て"


def test_author_name_is_the_display_name_not_the_username():
    message = FakeMessage(author=FakeMember(display_name="サーバーでの名前", name="username"))

    assert to_forum_message(message).author_name == "サーバーでの名前"


def test_forum_starter_message_shares_the_thread_id():
    starter = FakeMessage(id=THREAD_ID, channel=FakeThread(id=THREAD_ID))
    follow_up = FakeMessage(id=THREAD_ID + 7, channel=FakeThread(id=THREAD_ID))

    assert to_forum_message(starter).is_starter is True
    assert to_forum_message(follow_up).is_starter is False


def test_attachments_keep_order_and_metadata():
    png_url = "https://cdn.example.com/a.png"
    notes_url = "https://cdn.example.com/notes"
    message = FakeMessage(
        content="",
        attachments=[
            FakeAttachment(filename="a.png", url=png_url, size=10, content_type="image/png"),
            FakeAttachment(filename="notes", url=notes_url, size=0, content_type=None),
        ],
    )

    assert to_forum_message(message).attachments == (
        Attachment(filename="a.png", url=png_url, content_type="image/png", size=10),
        Attachment(filename="notes", url=notes_url, content_type=None, size=0),
    )


def test_forum_message_is_immutable():
    forum_message = to_forum_message(FakeMessage())

    with pytest.raises(dataclasses.FrozenInstanceError):
        forum_message.content = "changed"  # type: ignore[misc]


def test_rejects_a_message_outside_a_thread():
    with pytest.raises(TypeError, match="Thread"):
        to_forum_message(FakeMessage(channel=FakeTextChannel()))
