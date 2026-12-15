import dataclasses
from datetime import UTC, datetime

from muse_discord_bridge.discord_io.formatting import STARTER_NOTE, format_for_muse
from muse_discord_bridge.discord_io.models import Attachment, ForumMessage

BASE = ForumMessage(
    guild_id=10,
    forum_channel_id=100,
    thread_id=1000,
    thread_title="質問スレッド",
    message_id=1001,
    author_id=500,
    author_name="Alice",
    content="こんにちは。\n2 行目です。",
    attachments=(),
    is_starter=False,
    created_at=datetime(2026, 1, 2, tzinfo=UTC),
)

PNG = Attachment(
    filename="a.png", url="https://cdn.example.com/a.png", content_type="image/png", size=1234
)


def test_starter_note_is_the_sentence_from_the_design():
    assert STARTER_NOTE == (
        "このサイドチャットは Discord のフォーラムスレッドと連携しています。"
        "あなたの返答は、そのスレッドへ投稿されます。"
    )


def test_text_only_post():
    assert format_for_muse(BASE) == (
        "[Discord] スレッド「質問スレッド」 (thread_id: 1000, message_id: 1001)\n"
        "投稿者: Alice (500)\n"
        "\n"
        "こんにちは。\n"
        "2 行目です。"
    )


def test_starter_post_adds_the_note_after_the_first_line():
    starter = dataclasses.replace(BASE, message_id=1000, is_starter=True)

    assert format_for_muse(starter) == (
        "[Discord] スレッド「質問スレッド」 (thread_id: 1000, message_id: 1000)\n"
        f"{STARTER_NOTE}\n"
        "投稿者: Alice (500)\n"
        "\n"
        "こんにちは。\n"
        "2 行目です。"
    )


def test_attachments_are_listed_after_the_content():
    unknown_type = Attachment(
        filename="data", url="https://cdn.example.com/data", content_type=None, size=0
    )
    message = dataclasses.replace(BASE, content="見てください", attachments=(PNG, unknown_type))

    assert format_for_muse(message) == (
        "[Discord] スレッド「質問スレッド」 (thread_id: 1000, message_id: 1001)\n"
        "投稿者: Alice (500)\n"
        "\n"
        "見てください\n"
        "\n"
        "添付:\n"
        "- a.png (image/png, 1234 bytes): https://cdn.example.com/a.png\n"
        "- data (0 bytes): https://cdn.example.com/data"
    )


def test_attachments_only_post_has_no_empty_content_block():
    message = dataclasses.replace(BASE, content="", attachments=(PNG,))

    assert format_for_muse(message) == (
        "[Discord] スレッド「質問スレッド」 (thread_id: 1000, message_id: 1001)\n"
        "投稿者: Alice (500)\n"
        "\n"
        "添付:\n"
        "- a.png (image/png, 1234 bytes): https://cdn.example.com/a.png"
    )


def test_whitespace_only_content_counts_as_empty():
    blank = dataclasses.replace(BASE, content=" \n ", attachments=(PNG,))
    empty = dataclasses.replace(BASE, content="", attachments=(PNG,))

    assert format_for_muse(blank) == format_for_muse(empty)


def test_content_is_kept_verbatim_including_markdown():
    content = "```python\n    print('x')\n```\n<@500> は @everyone"
    message = dataclasses.replace(BASE, content=content)

    assert format_for_muse(message).endswith("\n\n" + content)
