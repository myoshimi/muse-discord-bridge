import dataclasses
import random
from datetime import UTC, datetime

import pytest

from muse_discord_bridge.discord_io.formatting import (
    SENT_PREFIX,
    STARTER_NOTE,
    format_for_muse,
    is_bridge_send,
    split_for_discord,
)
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


# --- split_for_discord ----------------------------------------------------


def assert_valid_chunks(chunks: list[str], limit: int) -> None:
    assert chunks, "expected at least one chunk"
    for chunk in chunks:
        assert chunk.strip(), f"empty chunk in {chunks!r}"
        assert len(chunk) <= limit, f"{len(chunk)} > {limit}: {chunk!r}"


@pytest.mark.parametrize("text", ["", " ", "\n\n", " \t\n "])
def test_split_empty_or_blank_text_gives_no_chunks(text):
    assert split_for_discord(text) == []


def test_split_short_text_is_one_chunk():
    assert split_for_discord("こんにちは") == ["こんにちは"]


def test_split_default_limit_is_discords_2000_characters():
    assert split_for_discord("a" * 2000) == ["a" * 2000]
    assert split_for_discord("a" * 2001) == ["a" * 2000, "a"]


def test_split_text_of_exactly_the_limit_is_kept_whole():
    text = "word " * 3 + "end"  # 18 characters

    assert split_for_discord(text, limit=18) == [text]


def test_split_long_single_word_is_hard_cut():
    word = "x" * 4500

    chunks = split_for_discord(word)

    assert [len(c) for c in chunks] == [2000, 2000, 500]
    assert "".join(chunks) == word


def test_split_prefers_a_blank_line_over_a_later_newline_or_space():
    text = "first para\n\nsecond line\nthird words here"

    assert split_for_discord(text, limit=30) == ["first para", "second line\nthird words here"]


def test_split_falls_back_to_the_last_newline():
    text = "line one\nline two\nline three"

    assert split_for_discord(text, limit=20) == ["line one\nline two", "line three"]


def test_split_falls_back_to_the_last_space():
    text = "alpha beta gamma delta"

    assert split_for_discord(text, limit=12) == ["alpha beta", "gamma delta"]


def test_split_boundary_right_after_the_limit_still_counts():
    text = "a" * 10 + " " + "b"

    assert split_for_discord(text, limit=10) == ["a" * 10, "b"]


def test_split_many_paragraphs_packs_whole_paragraphs():
    paragraphs = [f"段落 {i} の本文です。" + "あ" * (i % 40) for i in range(400)]
    text = "\n\n".join(paragraphs)

    chunks = split_for_discord(text)

    assert_valid_chunks(chunks, 2000)
    assert "\n\n".join(chunks) == text
    # Packed greedily: adding the next paragraph would have gone over the limit.
    for chunk, following in zip(chunks, chunks[1:], strict=False):
        assert len(chunk) + 2 + len(following.split("\n\n")[0]) > 2000


def test_split_keeps_indentation_after_a_line_break():
    text = "def f():\n    return 1\n    # done"

    assert split_for_discord(text, limit=22) == ["def f():\n    return 1", "    # done"]


def test_split_cjk_without_spaces_cuts_after_a_sentence_end():
    text = "これは一つ目の文です。これは二つ目の文です。"

    assert split_for_discord(text, limit=15) == ["これは一つ目の文です。", "これは二つ目の文です。"]


def test_split_cjk_without_any_boundary_is_hard_cut_by_characters():
    text = "あ" * 2500

    chunks = split_for_discord(text)

    assert [len(c) for c in chunks] == [2000, 500]
    assert "".join(chunks) == text


def test_split_counts_astral_characters_as_one_each_and_never_splits_them():
    text = "😀" * 2500

    chunks = split_for_discord(text)

    assert chunks == ["😀" * 2000, "😀" * 500]


def test_split_drops_only_the_whitespace_at_the_cut():
    text = "one two  three\n\n\n\nfour"

    chunks = split_for_discord(text, limit=9)

    assert_valid_chunks(chunks, 9)
    assert chunks == ["one two", "three", "four"]


def test_split_never_returns_blank_chunks_for_long_whitespace_runs():
    text = "a" + " " * 50 + "b"

    assert split_for_discord(text, limit=10) == ["a", "b"]


def test_split_random_texts_stay_within_the_limit_and_keep_every_word():
    rng = random.Random(9)
    pieces = ["word", "語", "😀", " ", "  ", "\n", "\n\n", "。", "x" * 30]
    for _ in range(200):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 120)))
        limit = rng.randint(5, 60)

        chunks = split_for_discord(text, limit=limit)

        if not text.strip():
            assert chunks == []
            continue
        assert_valid_chunks(chunks, limit)
        assert "".join("".join(chunks).split()) == "".join(text.split())


def test_split_rejects_a_non_positive_limit():
    with pytest.raises(ValueError):
        split_for_discord("text", limit=0)


def test_split_inside_a_code_block_closes_and_reopens_it():
    text = "```py\naaaa\nbbbb\ncccc\ndddd\n```"

    assert split_for_discord(text, limit=20) == [
        "```py\naaaa\nbbbb\n```",
        "```py\ncccc\ndddd\n```",
    ]


def test_split_long_code_block_keeps_language_and_every_line():
    code_lines = [f"print({i})  # 行 {i}" for i in range(300)]
    text = "コードです。\n\n```python\n" + "\n".join(code_lines) + "\n```\n\n以上です。"

    chunks = split_for_discord(text)

    assert_valid_chunks(chunks, 2000)
    assert len(chunks) > 2
    assert chunks[0].startswith("コードです。")
    for chunk in chunks[1:-1]:
        assert chunk.startswith("```python\n")
        assert chunk.endswith("\n```")
    assert chunks[-1].endswith("```\n\n以上です。")
    lines = [line for chunk in chunks for line in chunk.split("\n")]
    assert [line for line in lines if line.startswith("print(")] == code_lines


def test_split_does_not_end_a_chunk_with_an_empty_code_block():
    text = "intro\n```\n" + "x" * 30 + "\n```"

    assert split_for_discord(text, limit=20) == [
        "intro",
        "```\n" + "x" * 12 + "\n```",
        "```\n" + "x" * 12 + "\n```",
        "```\n" + "x" * 6 + "\n```",
    ]


def test_split_leaves_an_unclosed_block_that_fits_unchanged():
    assert split_for_discord("```py\nprint(1)", limit=20) == ["```py\nprint(1)"]


def test_split_random_texts_with_code_fences_stay_within_the_limit():
    rng = random.Random(10)
    pieces = ["word", "語", " ", "\n", "\n\n", "```", "```python", "x" * 25]
    for _ in range(300):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 120)))
        limit = rng.randint(1, 60)

        chunks = split_for_discord(text, limit=limit)

        if text.strip():
            assert_valid_chunks(chunks, limit)
        else:
            assert chunks == []


def test_split_inline_triple_backticks_are_not_a_fence():
    text = "```x = 1``` is how you set it.\n\nsecond paragraph here\n\nthird paragraph here"

    assert split_for_discord(text, limit=30) == [
        "```x = 1``` is how you set it.",
        "second paragraph here",
        "third paragraph here",
    ]


def test_split_inline_triple_backticks_inside_a_block_do_not_close_it():
    text = "```\n```x``` here\n" + "y" * 10 + "\n```"

    assert split_for_discord(text, limit=24) == [
        "```\n```x``` here\n```",
        "```\n" + "y" * 10 + "\n```",
    ]


def test_split_does_not_reopen_with_a_cut_opening_line():
    text = "```python\nab\ncd\nef"

    chunks = split_for_discord(text, limit=11)

    assert_valid_chunks(chunks, 11)
    assert not any(chunk.endswith("\n```") for chunk in chunks)
    assert not any(chunk.startswith("```pyth\n") for chunk in chunks)


@pytest.mark.parametrize("starter", [False, True])
@pytest.mark.parametrize("title", ["質問スレッド", "", "  空白 \n改行", "「」"])
def test_everything_sent_to_muse_is_recognised_as_a_send_of_ours(starter, title):
    msg = dataclasses.replace(BASE, is_starter=starter, thread_title=title, attachments=(PNG,))
    assert format_for_muse(msg).startswith(SENT_PREFIX)
    assert is_bridge_send(format_for_muse(msg))
    assert is_bridge_send("  " + format_for_muse(msg))


def test_ordinary_text_is_not_a_send_of_ours():
    assert not is_bridge_send("こんにちは")
    assert not is_bridge_send("[Discord] とだけ打った")


_REWRITES = {
    "bom": lambda t: "\ufeff" + t,
    "zero-width": lambda t: "\u200b" + t.replace("[Discord]", "[Disc\u200bord]"),
    "markdown-escape": lambda t: t.replace("[Discord]", "\\[Discord\\]"),
    "escaped-underscore": lambda t: t.replace("thread_id", "thread\\_id").replace(
        "message_id", "message\\_id"
    ),
    "nbsp": lambda t: t.replace("] ", "]\u00a0"),
    "full-width-space": lambda t: t.replace("] ", "]\u3000"),
    "all-spaces": lambda t: t.replace(" ", "\u00a0"),
    "all-at-once": lambda t: "\ufeff" + t.replace("[Discord] ", "\\[Discord\\]\u3000"),
}


@pytest.mark.parametrize("rewrite", _REWRITES.values(), ids=_REWRITES.keys())
@pytest.mark.parametrize("starter", [False, True])
def test_a_rewritten_echo_is_still_a_send_of_ours(rewrite, starter):
    msg = dataclasses.replace(BASE, is_starter=starter, attachments=(PNG,))
    assert is_bridge_send(rewrite(format_for_muse(msg)))


def test_the_ids_marker_alone_identifies_a_send_wherever_it_sits_in_the_first_line():
    assert is_bridge_send("Re: スレッド「質問」 (thread_id: 123, message_id: 456) 以下略")
    assert is_bridge_send("\n\n> (thread_id: 123, message_id: 456)\n本文")


def test_attachments_only_and_blank_lines_before_are_recognised():
    msg = dataclasses.replace(BASE, content="", attachments=(PNG,))
    assert is_bridge_send("\n\n" + format_for_muse(msg))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Discord のスレッドを見て",
        "[Discord] とだけ打った",
        "\\[Discord\\] の話です",
        "thread_id: 123 って何?",
        "(thread_id: abc, message_id: def)",
        "今日の天気を教えて\n(thread_id: 123, message_id: 456)",
        "\ufeffこんにちは\u3000世界",
    ],
)
def test_ordinary_human_text_is_not_a_send_of_ours(text):
    assert not is_bridge_send(text)
