from pathlib import Path

import pytest

from muse_discord_bridge.config import (
    DEFAULT_DB_PATH,
    DEFAULT_MUSEGADGET_SOCKET,
    ConfigError,
    load_settings,
)

REQUIRED = {"DISCORD_BOT_TOKEN": "token-value", "DISCORD_FORUM_CHANNEL_ID": "123456789012345678"}


def test_required_only_uses_defaults():
    settings = load_settings(REQUIRED)
    assert settings.discord_bot_token == "token-value"
    assert settings.discord_forum_channel_id == 123456789012345678
    assert settings.musegadget_socket == DEFAULT_MUSEGADGET_SOCKET
    assert settings.db_path == DEFAULT_DB_PATH
    assert settings.send_max_attempts == 5
    # upstream's own request timeout is 60 s; a shorter wait marks slow sends unknown
    assert settings.muse_ack_timeout_s == 65.0
    assert settings.log_level == "INFO"
    assert settings.record_events_path is None


def test_optional_values_are_read():
    settings = load_settings(
        {
            **REQUIRED,
            "MUSEGADGET_SOCKET": "/tmp/mg.sock",
            "BRIDGE_DB_PATH": "/tmp/bridge.sqlite3",
            "BRIDGE_SEND_MAX_ATTEMPTS": "3",
            "MUSE_ACK_TIMEOUT_S": "2.5",
            "LOG_LEVEL": "debug",
            "BRIDGE_RECORD_EVENTS_PATH": "/tmp/events.jsonl",
        }
    )
    assert settings.musegadget_socket == Path("/tmp/mg.sock")
    assert settings.db_path == Path("/tmp/bridge.sqlite3")
    assert settings.send_max_attempts == 3
    assert settings.muse_ack_timeout_s == 2.5
    assert settings.log_level == "DEBUG"
    assert settings.record_events_path == Path("/tmp/events.jsonl")


def test_blank_values_count_as_unset():
    settings = load_settings({**REQUIRED, "MUSEGADGET_SOCKET": "  ", "LOG_LEVEL": ""})
    assert settings.musegadget_socket == DEFAULT_MUSEGADGET_SOCKET
    assert settings.log_level == "INFO"


def test_all_problems_are_reported_together():
    with pytest.raises(ConfigError) as caught:
        load_settings(
            {
                "DISCORD_FORUM_CHANNEL_ID": "not-a-number",
                "BRIDGE_SEND_MAX_ATTEMPTS": "0",
                "MUSE_ACK_TIMEOUT_S": "-1",
                "LOG_LEVEL": "LOUD",
            }
        )
    problems = caught.value.problems
    assert "DISCORD_BOT_TOKEN is required" in problems
    assert "DISCORD_FORUM_CHANNEL_ID must be an integer" in problems
    assert "BRIDGE_SEND_MAX_ATTEMPTS must be positive" in problems
    assert any(p.startswith("MUSE_ACK_TIMEOUT_S") for p in problems)
    assert any(p.startswith("LOG_LEVEL") for p in problems)


def test_errors_never_echo_values():
    secret = "super-secret-token-should-not-leak"
    with pytest.raises(ConfigError) as caught:
        load_settings({"DISCORD_BOT_TOKEN": secret, "DISCORD_FORUM_CHANNEL_ID": secret})
    assert secret not in str(caught.value)


def test_repr_redacts_the_token():
    settings = load_settings(REQUIRED)
    assert "token-value" not in repr(settings)
    assert "<redacted>" in repr(settings)
