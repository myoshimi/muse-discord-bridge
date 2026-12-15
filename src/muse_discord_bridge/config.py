"""Settings read from environment variables.

The variable names and defaults follow section 11 of the design document.
Values are never included in error messages, so a misplaced token cannot
leak into the logs.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MUSEGADGET_SOCKET = Path("/run/musegadget/musegadget.sock")
DEFAULT_DB_PATH = Path("data/bridge.sqlite3")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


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
    muse_ack_timeout_s: float = 30.0
    log_level: str = "INFO"
    record_events_path: Path | None = None

    def __repr__(self) -> str:
        # Keep the token out of reprs, tracebacks and debug logs.
        return (
            f"Settings(discord_bot_token=<redacted>, "
            f"discord_forum_channel_id={self.discord_forum_channel_id}, "
            f"musegadget_socket={str(self.musegadget_socket)!r}, db_path={str(self.db_path)!r}, "
            f"send_max_attempts={self.send_max_attempts}, "
            f"muse_ack_timeout_s={self.muse_ack_timeout_s}, log_level={self.log_level!r}, "
            f"record_events_path={self.record_events_path and str(self.record_events_path)!r})"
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
        text("MUSE_ACK_TIMEOUT_S"), "MUSE_ACK_TIMEOUT_S", problems, default=30.0
    )

    log_level = (text("LOG_LEVEL") or "INFO").upper()
    if log_level not in LOG_LEVELS:
        problems.append("LOG_LEVEL must be one of " + ", ".join(LOG_LEVELS))

    socket_path = text("MUSEGADGET_SOCKET")
    db_path = text("BRIDGE_DB_PATH")
    record_events_path = text("BRIDGE_RECORD_EVENTS_PATH")

    if problems:
        raise ConfigError(problems)
    assert token is not None and forum_channel_id is not None
    return Settings(
        discord_bot_token=token,
        discord_forum_channel_id=forum_channel_id,
        musegadget_socket=Path(socket_path) if socket_path else DEFAULT_MUSEGADGET_SOCKET,
        db_path=Path(db_path) if db_path else DEFAULT_DB_PATH,
        send_max_attempts=send_max_attempts or 5,
        muse_ack_timeout_s=ack_timeout or 30.0,
        log_level=log_level,
        record_events_path=Path(record_events_path) if record_events_path else None,
    )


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
