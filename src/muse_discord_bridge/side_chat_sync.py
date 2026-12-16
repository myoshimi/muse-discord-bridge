"""Which side chats made in the Muse app are synced to the forum, and how (#78, design 9.5).

Opt-in (``BRIDGE_SYNC_MUSE_SIDE_CHATS=true``): it shows conversations of the Muse app in
Discord. Only a side chat whose name (the title without its leading emoji, see
:class:`~muse_discord_bridge.muse.events.SideChatUpdate`) holds the marker, by default
``[discord]`` in any case, is synced. The bridge keeps the orchestration; this module holds
only the pure parts. Nothing here logs: names and snippets are what people and Muse wrote.
"""

from __future__ import annotations

import re

from muse_discord_bridge.muse.events import MAX_TITLE_CHARS

DEFAULT_SIDE_CHAT_MARKER = "[discord]"
DEFAULT_THREAD_NAME = "Muse のサイドチャット"
"""A synced thread's name when the side chat's name is only the marker."""

MAX_STARTER_SNIPPET_CHARS = 300

_SPACE_RUNS = re.compile(r"\s+")


def _marker_pattern(marker: str) -> re.Pattern[str]:
    return re.compile(re.escape(marker), re.IGNORECASE)


def has_marker(name: str, marker: str) -> bool:
    """Whether the side chat's ``name`` holds ``marker`` anywhere, in any case."""
    return bool(marker) and _marker_pattern(marker).search(name) is not None


def without_marker(name: str, marker: str) -> str:
    """``name`` with every ``marker`` removed, runs of whitespace made one space, trimmed."""
    return _SPACE_RUNS.sub(" ", _marker_pattern(marker).sub("", name)).strip()


def thread_name(name: str, marker: str) -> str:
    """The name of a synced side chat's thread: :func:`without_marker`, cut to Discord's limit,
    or :data:`DEFAULT_THREAD_NAME` when nothing is left."""
    return without_marker(name, marker)[:MAX_TITLE_CHARS].strip() or DEFAULT_THREAD_NAME


def starter_message(snippet: str, marker: str) -> str:
    """The first post of a synced side chat's thread.

    It says where the thread came from, that what was said before cannot be copied (the
    service has no history), and how to stop; then it quotes the start of the latest message
    (``snippet``, cut to :data:`MAX_STARTER_SNIPPET_CHARS`), when there is one. It is posted
    with every mention disabled.
    """
    lines = [
        "**\N{LINK SYMBOL} Muse アプリのサイドチャットから同期しました**",
        "このスレッドには、同期を始めた後のメッセージだけが届きます。"
        "それより前の会話は写せません。",
        f"サイドチャットの名前から「{marker}」を外すと、同期をやめます。",
    ]
    snippet = snippet.strip()
    if snippet:
        if len(snippet) > MAX_STARTER_SNIPPET_CHARS:
            snippet = snippet[:MAX_STARTER_SNIPPET_CHARS] + "…"
        lines += ["", "最新のメッセージ (抜粋):"]
        lines += [f"> {line}" if line else ">" for line in snippet.splitlines()]
    return "\n".join(lines)
