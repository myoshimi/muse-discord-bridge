"""Settings read from environment variables.

The variable names and defaults follow section 11 of the design document.
Values are never included in error messages, so a misplaced token cannot
leak into the logs.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from muse_discord_bridge.side_chat_sync import DEFAULT_SIDE_CHAT_MARKER

DEFAULT_MUSEGADGET_SOCKET = Path("/run/musegadget/musegadget.sock")
DEFAULT_DB_PATH = Path("data/bridge.sqlite3")
# Never close idle subscriptions: the service does not replay what a side chat got while its
# subscription was closed, so a reply the Muse writes on its own then is lost (#64).
DEFAULT_SUBSCRIPTION_IDLE_HOURS = 0.0
DEFAULT_STOP_REPLY_WAIT_S = 60.0
# The deploy examples give the stop 90 s before SIGKILL: this wait, the 10 s grace for sends
# and posts in flight, and closing Discord. A longer wait needs those raised too.
STOP_REPLY_WAIT_LIMIT_S = 300.0
BACKFILL_MAX_AGE_LIMIT_HOURS = 720.0  # 30 days; far more would overflow a timedelta
SUBSCRIPTION_IDLE_LIMIT_HOURS = 8760.0  # 365 days; far more would overflow a timedelta
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_TRUE = frozenset({"true", "1", "yes"})
_FALSE = frozenset({"false", "0", "no"})
# Kept to what a systemd instance, a compose project and a log field all take as is (#54).
_INSTANCE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
BAD_INSTANCE_NAME = (
    "BRIDGE_INSTANCE_NAME must be 1 to 32 lowercase letters, digits, '-' or '_', "
    "starting with a letter or digit"
)
BAD_AVATAR = "BRIDGE_BOT_AVATAR must be a file path or an https:// URL"

MAX_SIDE_CHAT_MARKER = 32
BAD_SIDE_CHAT_MARKER = (
    f"BRIDGE_SYNC_SIDE_CHAT_MARKER must be 1 to {MAX_SIDE_CHAT_MARKER} characters "
    "without control characters"
)
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")
NO_ALLOWLIST = (
    "set BRIDGE_ALLOWED_USER_IDS or BRIDGE_ALLOWED_ROLE_IDS, or BRIDGE_ALLOW_EVERYONE=true"
)


class ConfigError(ValueError):
    """One or more settings are missing or invalid. ``problems`` lists each one."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("invalid configuration: " + "; ".join(problems))


@dataclass(frozen=True)
class Settings:
    discord_bot_token: str
    discord_forum_channel_id: int
    musegadget_socket: Path = DEFAULT_MUSEGADGET_SOCKET
    db_path: Path = DEFAULT_DB_PATH
    send_max_attempts: int = 5
    muse_ack_timeout_s: float = 65.0
    log_level: str = "INFO"
    record_events_path: Path | None = None
    # Close the subscription of a thread with no posts or replies for this long; 0: never.
    subscription_idle_hours: float = DEFAULT_SUBSCRIPTION_IDLE_HOURS
    # On stop, wait this long at most for the replies still expected (#64); 0: do not wait.
    stop_reply_wait_s: float = DEFAULT_STOP_REPLY_WAIT_S
    # Who may reach Muse (design 11). The defaults allow nobody; load_settings
    # refuses to start unless at least one of them is set.
    allowed_user_ids: frozenset[int] = frozenset()
    allowed_role_ids: frozenset[int] = frozenset()
    allow_everyone: bool = False
    # Post replies through a forum webhook under the Muse's name (#19).
    post_via_webhook: bool = False
    # What startup reads back from the forum (issue #13). 0 posts turns it off.
    backfill_max_messages: int = 50
    backfill_max_age_hours: float = 24.0
    backfill_timeout_s: float = 90.0  # startup waits for it; cut short after this
    # Edit the Discord messages of a reply Muse corrected later (#16). Off until the
    # event behaviour is checked on a real device (design 13).
    edit_corrections: bool = False
    # Post what a person types in the side chat from the Muse app to the thread (#17).
    # Off until the event behaviour is checked on a real device (design 13).
    relay_muse_user_messages: bool = False
    # Tells side-by-side bridges apart in the logs (#54). None: one bridge, no label.
    instance_name: str | None = None
    # The bot's avatar (#65): a file path or an https:// URL. None leaves the avatar alone.
    bot_avatar: str | None = None
    # Set the bot's username to the Muse's name (#65).
    bot_name_from_muse: bool = False
    # Bind the database to this forum and instance name even if it belongs to others (#68).
    # For one start: remove it again afterwards.
    rebind_forum: bool = False
    # Rename each thread to the name Muse gave its side chat (#76). Off: it overwrites the
    # titles people gave their threads.
    sync_thread_title: bool = False
    # Make a thread for each side chat made in the Muse app whose name holds the marker, and
    # relay both ways (#78). Off: it shows conversations of the Muse app in Discord.
    sync_muse_side_chats: bool = False
    side_chat_marker: str = DEFAULT_SIDE_CHAT_MARKER
    # Local socket for the Docker health probe (#93). Other deployments opt in.
    health_socket: Path | None = None

    def __repr__(self) -> str:
        # Keep the token out of reprs, tracebacks and debug logs.
        return (
            f"Settings(discord_bot_token=<redacted>, "
            f"discord_forum_channel_id={self.discord_forum_channel_id}, "
            f"musegadget_socket={str(self.musegadget_socket)!r}, db_path={str(self.db_path)!r}, "
            f"send_max_attempts={self.send_max_attempts}, "
            f"muse_ack_timeout_s={self.muse_ack_timeout_s}, log_level={self.log_level!r}, "
            f"record_events_path={self.record_events_path and str(self.record_events_path)!r}, "
            f"subscription_idle_hours={self.subscription_idle_hours}, "
            f"stop_reply_wait_s={self.stop_reply_wait_s}, "
            f"allowed_user_ids={sorted(self.allowed_user_ids)}, "
            f"allowed_role_ids={sorted(self.allowed_role_ids)}, "
            f"allow_everyone={self.allow_everyone}, "
            f"post_via_webhook={self.post_via_webhook}, "
            f"backfill_max_messages={self.backfill_max_messages}, "
            f"backfill_max_age_hours={self.backfill_max_age_hours}, "
            f"backfill_timeout_s={self.backfill_timeout_s}, "
            f"edit_corrections={self.edit_corrections}, "
            f"relay_muse_user_messages={self.relay_muse_user_messages}, "
            f"instance_name={self.instance_name!r}, "
            f"bot_avatar={self.bot_avatar and avatar_source_for_logs(self.bot_avatar)!r}, "
            f"bot_name_from_muse={self.bot_name_from_muse}, "
            f"rebind_forum={self.rebind_forum}, "
            f"sync_thread_title={self.sync_thread_title}, "
            f"sync_muse_side_chats={self.sync_muse_side_chats}, "
            f"side_chat_marker={self.side_chat_marker!r})"
        )


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Build :class:`Settings` from ``environ`` (``os.environ`` by default).

    Every problem is collected before raising, so one run reports them all.
    """
    env = os.environ if environ is None else environ
    problems: list[str] = []

    def text(name: str) -> str | None:
        value = env.get(name, "").strip()
        return value or None

    token = text("DISCORD_BOT_TOKEN")
    if token is None:
        problems.append("DISCORD_BOT_TOKEN is required")

    forum_channel_id = _positive_int(
        text("DISCORD_FORUM_CHANNEL_ID"), "DISCORD_FORUM_CHANNEL_ID", problems, required=True
    )
    send_max_attempts = _positive_int(
        text("BRIDGE_SEND_MAX_ATTEMPTS"), "BRIDGE_SEND_MAX_ATTEMPTS", problems, default=5
    )
    ack_timeout = _positive_float(
        text("MUSE_ACK_TIMEOUT_S"), "MUSE_ACK_TIMEOUT_S", problems, default=65.0
    )

    idle_hours = _non_negative_float(
        text("BRIDGE_SUBSCRIPTION_IDLE_HOURS"),
        "BRIDGE_SUBSCRIPTION_IDLE_HOURS",
        problems,
        default=DEFAULT_SUBSCRIPTION_IDLE_HOURS,
    )
    if idle_hours is not None and idle_hours > SUBSCRIPTION_IDLE_LIMIT_HOURS:
        problems.append(
            f"BRIDGE_SUBSCRIPTION_IDLE_HOURS must be at most {SUBSCRIPTION_IDLE_LIMIT_HOURS:g}"
        )

    stop_reply_wait_s = _non_negative_float(
        text("BRIDGE_STOP_REPLY_WAIT_S"),
        "BRIDGE_STOP_REPLY_WAIT_S",
        problems,
        default=DEFAULT_STOP_REPLY_WAIT_S,
    )
    if stop_reply_wait_s > STOP_REPLY_WAIT_LIMIT_S:
        problems.append(f"BRIDGE_STOP_REPLY_WAIT_S must be at most {STOP_REPLY_WAIT_LIMIT_S:g}")

    log_level = (text("LOG_LEVEL") or "INFO").upper()
    if log_level not in LOG_LEVELS:
        problems.append("LOG_LEVEL must be one of " + ", ".join(LOG_LEVELS))

    socket_path = text("MUSEGADGET_SOCKET")
    health_socket = text("BRIDGE_HEALTH_SOCKET")
    db_path = text("BRIDGE_DB_PATH")
    record_events_path = text("BRIDGE_RECORD_EVENTS_PATH")

    allowed_user_ids = _id_set(text("BRIDGE_ALLOWED_USER_IDS"), "BRIDGE_ALLOWED_USER_IDS", problems)
    allowed_role_ids = _id_set(text("BRIDGE_ALLOWED_ROLE_IDS"), "BRIDGE_ALLOWED_ROLE_IDS", problems)
    allow_everyone = _flag(text("BRIDGE_ALLOW_EVERYONE"), "BRIDGE_ALLOW_EVERYONE", problems)
    # Only when all three parsed (None = invalid, already reported above).
    if allow_everyone is False and allowed_user_ids == frozenset() == allowed_role_ids:
        problems.append(NO_ALLOWLIST)
    post_via_webhook = _flag(text("BRIDGE_POST_VIA_WEBHOOK"), "BRIDGE_POST_VIA_WEBHOOK", problems)

    backfill_max_messages = _non_negative_int(
        text("BRIDGE_BACKFILL_MAX_MESSAGES"), "BRIDGE_BACKFILL_MAX_MESSAGES", problems, default=50
    )
    backfill_max_age_hours = _positive_float(
        text("BRIDGE_BACKFILL_MAX_AGE_HOURS"),
        "BRIDGE_BACKFILL_MAX_AGE_HOURS",
        problems,
        default=24.0,
    )
    if backfill_max_age_hours > BACKFILL_MAX_AGE_LIMIT_HOURS:
        problems.append(
            f"BRIDGE_BACKFILL_MAX_AGE_HOURS must be at most {BACKFILL_MAX_AGE_LIMIT_HOURS:g}"
        )
    backfill_timeout_s = _positive_float(
        text("BRIDGE_BACKFILL_TIMEOUT_S"), "BRIDGE_BACKFILL_TIMEOUT_S", problems, default=90.0
    )
    edit_corrections = _flag(text("BRIDGE_EDIT_CORRECTIONS"), "BRIDGE_EDIT_CORRECTIONS", problems)
    relay_muse_user_messages = _flag(
        text("BRIDGE_RELAY_MUSE_USER_MESSAGES"), "BRIDGE_RELAY_MUSE_USER_MESSAGES", problems
    )
    instance_name = text("BRIDGE_INSTANCE_NAME")
    if instance_name is not None and not _INSTANCE_NAME.fullmatch(instance_name):
        problems.append(BAD_INSTANCE_NAME)
    bot_avatar = text("BRIDGE_BOT_AVATAR")
    if bot_avatar is not None and not _is_avatar_source(bot_avatar):
        problems.append(BAD_AVATAR)
    bot_name_from_muse = _flag(
        text("BRIDGE_BOT_NAME_FROM_MUSE"), "BRIDGE_BOT_NAME_FROM_MUSE", problems
    )
    rebind_forum = _flag(text("BRIDGE_REBIND_FORUM"), "BRIDGE_REBIND_FORUM", problems)
    sync_thread_title = _flag(
        text("BRIDGE_SYNC_THREAD_TITLE"), "BRIDGE_SYNC_THREAD_TITLE", problems
    )
    sync_muse_side_chats = _flag(
        text("BRIDGE_SYNC_MUSE_SIDE_CHATS"), "BRIDGE_SYNC_MUSE_SIDE_CHATS", problems
    )
    side_chat_marker = text("BRIDGE_SYNC_SIDE_CHAT_MARKER") or DEFAULT_SIDE_CHAT_MARKER
    if len(side_chat_marker) > MAX_SIDE_CHAT_MARKER or _CONTROL.search(side_chat_marker):
        problems.append(BAD_SIDE_CHAT_MARKER)

    if problems:
        raise ConfigError(problems)
    assert token is not None and forum_channel_id is not None
    assert allowed_user_ids is not None and allowed_role_ids is not None
    assert allow_everyone is not None
    assert post_via_webhook is not None and edit_corrections is not None
    assert relay_muse_user_messages is not None and bot_name_from_muse is not None
    assert rebind_forum is not None and sync_thread_title is not None
    assert sync_muse_side_chats is not None
    return Settings(
        discord_bot_token=token,
        discord_forum_channel_id=forum_channel_id,
        musegadget_socket=Path(socket_path) if socket_path else DEFAULT_MUSEGADGET_SOCKET,
        db_path=Path(db_path) if db_path else DEFAULT_DB_PATH,
        send_max_attempts=send_max_attempts or 5,
        muse_ack_timeout_s=ack_timeout or 65.0,
        log_level=log_level,
        record_events_path=Path(record_events_path) if record_events_path else None,
        subscription_idle_hours=idle_hours,
        stop_reply_wait_s=stop_reply_wait_s,
        allowed_user_ids=allowed_user_ids,
        allowed_role_ids=allowed_role_ids,
        allow_everyone=allow_everyone,
        post_via_webhook=post_via_webhook,
        backfill_max_messages=backfill_max_messages,
        backfill_max_age_hours=backfill_max_age_hours,
        backfill_timeout_s=backfill_timeout_s,
        edit_corrections=edit_corrections,
        relay_muse_user_messages=relay_muse_user_messages,
        instance_name=instance_name,
        bot_avatar=bot_avatar,
        bot_name_from_muse=bot_name_from_muse,
        rebind_forum=rebind_forum,
        sync_thread_title=sync_thread_title,
        sync_muse_side_chats=sync_muse_side_chats,
        side_chat_marker=side_chat_marker,
        health_socket=Path(health_socket) if health_socket else None,
    )


def is_avatar_url(source: str) -> bool:
    """Whether ``BRIDGE_BOT_AVATAR`` names a URL rather than a file."""
    return "://" in source


def avatar_source_for_logs(source: str) -> str:
    """``BRIDGE_BOT_AVATAR`` as it may be logged: a URL without its credentials, query and
    fragment, which may grant access to the image (a signed URL); a file path as it is."""
    if not is_avatar_url(source):
        return source
    try:
        parts = urlsplit(source)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<invalid URL>"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _is_avatar_source(source: str) -> bool:
    if not is_avatar_url(source):
        return True
    try:
        parts = urlsplit(source)
        return parts.scheme.lower() == "https" and bool(parts.hostname)
    except ValueError:  # a malformed port or IPv6 host
        return False


def _positive_int(
    raw: str | None,
    name: str,
    problems: list[str],
    *,
    required: bool = False,
    default: int | None = None,
) -> int | None:
    if raw is None:
        if required:
            problems.append(f"{name} is required")
        return default
    try:
        value = int(raw)
    except ValueError:
        problems.append(f"{name} must be an integer")
        return default
    if value <= 0:
        problems.append(f"{name} must be positive")
        return default
    return value


def _non_negative_int(raw: str | None, name: str, problems: list[str], *, default: int) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        problems.append(f"{name} must be zero or a positive integer")
        return default
    return value


def _positive_float(raw: str | None, name: str, problems: list[str], *, default: float) -> float:
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        problems.append(f"{name} must be a number")
        return default
    if not value > 0 or value == float("inf"):
        problems.append(f"{name} must be a positive finite number")
        return default
    return value


def _non_negative_float(
    raw: str | None, name: str, problems: list[str], *, default: float
) -> float:
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        problems.append(f"{name} must be a finite number, 0 or more")
        return default
    return value


def _id_set(raw: str | None, name: str, problems: list[str]) -> frozenset[int] | None:
    """Parse a comma-separated list of Discord IDs. Blank items are ignored.

    Returns None (and records a problem) if any item is not a positive integer.
    """
    if raw is None:
        return frozenset()
    ids: set[int] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            value = int(item)
        except ValueError:
            value = 0
        if value <= 0:
            problems.append(f"{name} must be a comma-separated list of positive integers")
            return None
        ids.add(value)
    return frozenset(ids)


def _flag(raw: str | None, name: str, problems: list[str]) -> bool | None:
    if raw is None:
        return False
    value = raw.lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    problems.append(f"{name} must be true or false")
    return None
