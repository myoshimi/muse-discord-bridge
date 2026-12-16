"""Choosing and naming the side chats made in the Muse app that are synced (#78)."""

from __future__ import annotations

import pytest

from muse_discord_bridge.side_chat_sync import (
    DEFAULT_THREAD_NAME,
    has_marker,
    starter_message,
    thread_name,
    without_marker,
)

MARKER = "[discord]"


@pytest.mark.parametrize(
    "name",
    ["旅行の計画 [discord]", "[discord] 旅行の計画", "旅行[DISCORD]の計画", "[Discord]"],
)
def test_a_name_with_the_marker_anywhere_in_any_case_is_synced(name):
    assert has_marker(name, MARKER) is True


@pytest.mark.parametrize("name", ["旅行の計画", "旅行の計画 discord", "[discord", ""])
def test_a_name_without_the_marker_is_not_synced(name):
    assert has_marker(name, MARKER) is False


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("旅行の計画 [discord]", "旅行の計画"),
        ("[DISCORD]  旅行の  計画", "旅行の 計画"),
        ("旅行[discord]の計画[discord]", "旅行の計画"),
        ("[discord]", ""),
    ],
)
def test_without_marker_removes_every_marker_and_tidies_the_spaces(name, expected):
    assert without_marker(name, MARKER) == expected


def test_the_thread_name_is_at_most_100_characters_or_a_generic_one():
    assert thread_name("あ" * 150 + " [discord]", MARKER) == "あ" * 100
    assert thread_name(" [discord] ", MARKER) == DEFAULT_THREAD_NAME
    assert thread_name("a" * 99 + " b", MARKER) == "a" * 99


def test_the_starter_says_where_it_came_from_and_quotes_the_snippet():
    text = starter_message("最新の\nメッセージ", MARKER)

    assert "Muse アプリのサイドチャット" in text
    assert "前の会話" in text  # it cannot be copied
    assert "[discord]" in text  # how to stop
    assert text.endswith("> 最新の\n> メッセージ")


def test_the_starter_cuts_a_long_snippet_and_leaves_out_an_empty_one():
    long = starter_message("あ" * 1000, MARKER)
    assert "あ" * 300 + "…" in long
    assert "あ" * 301 not in long
    assert len(long) < 2000
    assert ">" not in starter_message("", MARKER)


def test_emoji_count_as_one_code_point_after_removing_the_marker():
    name = "題" + "🧪" * 99
    assert thread_name(MARKER + name + "余", MARKER) == name
