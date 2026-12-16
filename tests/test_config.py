from pathlib import Path

import pytest

from muse_discord_bridge.config import (
    DEFAULT_DB_PATH,
    DEFAULT_MUSEGADGET_SOCKET,
    ConfigError,
    load_settings,
)

REQUIRED = {
    "DISCORD_BOT_TOKEN": "token-value",
    "DISCORD_FORUM_CHANNEL_ID": "123456789012345678",
    "BRIDGE_ALLOWED_USER_IDS": "500",
}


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
    # Never closed: the service does not replay what an idle side chat got meanwhile (#64).
    assert settings.subscription_idle_hours == 0.0
    assert settings.stop_reply_wait_s == 60.0
    assert settings.edit_corrections is False  # opt-in until checked on a real device
    assert settings.relay_muse_user_messages is False  # opt-in too (#17)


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
            "BRIDGE_SUBSCRIPTION_IDLE_HOURS": "1.5",
            "BRIDGE_STOP_REPLY_WAIT_S": "12.5",
            "BRIDGE_EDIT_CORRECTIONS": "true",
            "BRIDGE_RELAY_MUSE_USER_MESSAGES": "true",
        }
    )
    assert settings.musegadget_socket == Path("/tmp/mg.sock")
    assert settings.db_path == Path("/tmp/bridge.sqlite3")
    assert settings.send_max_attempts == 3
    assert settings.muse_ack_timeout_s == 2.5
    assert settings.log_level == "DEBUG"
    assert settings.record_events_path == Path("/tmp/events.jsonl")
    assert settings.subscription_idle_hours == 1.5
    assert settings.stop_reply_wait_s == 12.5
    assert settings.edit_corrections is True
    assert settings.relay_muse_user_messages is True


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
        load_settings(
            {
                "DISCORD_BOT_TOKEN": secret,
                "DISCORD_FORUM_CHANNEL_ID": secret,
                "BRIDGE_ALLOWED_USER_IDS": secret,
                "BRIDGE_ALLOWED_ROLE_IDS": secret,
                "BRIDGE_ALLOW_EVERYONE": secret,
            }
        )
    assert secret not in str(caught.value)


def test_repr_redacts_the_token():
    settings = load_settings(REQUIRED)
    assert "token-value" not in repr(settings)
    assert "<redacted>" in repr(settings)


def without_allowlist() -> dict[str, str]:
    return {k: v for k, v in REQUIRED.items() if k != "BRIDGE_ALLOWED_USER_IDS"}


def test_allowlists_are_comma_separated_with_blanks_and_spaces_ignored():
    settings = load_settings(
        {
            **without_allowlist(),
            "BRIDGE_ALLOWED_USER_IDS": " 500 , 501,,",
            "BRIDGE_ALLOWED_ROLE_IDS": "300",
        }
    )
    assert settings.allowed_user_ids == frozenset({500, 501})
    assert settings.allowed_role_ids == frozenset({300})
    assert settings.allow_everyone is False


def test_role_list_alone_is_enough():
    settings = load_settings({**without_allowlist(), "BRIDGE_ALLOWED_ROLE_IDS": "300"})
    assert settings.allowed_user_ids == frozenset()
    assert settings.allowed_role_ids == frozenset({300})


@pytest.mark.parametrize("raw", ["true", "TRUE", "1", "yes", " Yes "])
def test_allow_everyone_true_values(raw):
    settings = load_settings({**without_allowlist(), "BRIDGE_ALLOW_EVERYONE": raw})
    assert settings.allow_everyone is True


@pytest.mark.parametrize("raw", ["false", "False", "0", "no", ""])
def test_allow_everyone_false_values(raw):
    settings = load_settings({**REQUIRED, "BRIDGE_ALLOW_EVERYONE": raw})
    assert settings.allow_everyone is False


def test_no_allowlist_is_a_configuration_error():
    with pytest.raises(ConfigError) as caught:
        load_settings({**without_allowlist(), "BRIDGE_ALLOWED_USER_IDS": " , "})
    assert caught.value.problems == [
        "set BRIDGE_ALLOWED_USER_IDS or BRIDGE_ALLOWED_ROLE_IDS, or BRIDGE_ALLOW_EVERYONE=true"
    ]


def test_allow_everyone_false_with_no_lists_is_a_configuration_error():
    with pytest.raises(ConfigError):
        load_settings({**without_allowlist(), "BRIDGE_ALLOW_EVERYONE": "false"})


def test_invalid_allowlist_values_are_reported():
    with pytest.raises(ConfigError) as caught:
        load_settings(
            {
                **without_allowlist(),
                "BRIDGE_ALLOWED_USER_IDS": "500,abc",
                "BRIDGE_ALLOWED_ROLE_IDS": "0",
                "BRIDGE_ALLOW_EVERYONE": "maybe",
            }
        )
    assert caught.value.problems == [
        "BRIDGE_ALLOWED_USER_IDS must be a comma-separated list of positive integers",
        "BRIDGE_ALLOWED_ROLE_IDS must be a comma-separated list of positive integers",
        "BRIDGE_ALLOW_EVERYONE must be true or false",
    ]


def test_repr_shows_the_allowlists():
    settings = load_settings(
        {**REQUIRED, "BRIDGE_ALLOWED_ROLE_IDS": "300", "BRIDGE_ALLOW_EVERYONE": "no"}
    )
    text = repr(settings)
    assert "allowed_user_ids=[500]" in text
    assert "allowed_role_ids=[300]" in text
    assert "allow_everyone=False" in text
    assert "token-value" not in text


def test_posting_via_webhook_is_off_by_default():
    assert load_settings(REQUIRED).post_via_webhook is False


@pytest.mark.parametrize("raw", ["true", "1", "YES"])
def test_posting_via_webhook_can_be_turned_on(raw):
    settings = load_settings({**REQUIRED, "BRIDGE_POST_VIA_WEBHOOK": raw})
    assert settings.post_via_webhook is True
    assert "post_via_webhook=True" in repr(settings)


def test_an_invalid_webhook_flag_is_reported():
    with pytest.raises(ConfigError) as info:
        load_settings({**REQUIRED, "BRIDGE_POST_VIA_WEBHOOK": "maybe"})
    assert info.value.problems == ["BRIDGE_POST_VIA_WEBHOOK must be true or false"]


# --- startup backfill (issue #13) --------------------------------------------


def test_backfill_bounds_default_to_50_posts_and_24_hours():
    settings = load_settings(REQUIRED)
    assert settings.backfill_max_messages == 50
    assert settings.backfill_max_age_hours == 24.0


def test_backfill_bounds_are_read():
    settings = load_settings(
        {
            **REQUIRED,
            "BRIDGE_BACKFILL_MAX_MESSAGES": "10",
            "BRIDGE_BACKFILL_MAX_AGE_HOURS": "1.5",
        }
    )
    assert settings.backfill_max_messages == 10
    assert settings.backfill_max_age_hours == 1.5


def test_zero_backfill_messages_turns_the_backfill_off():
    settings = load_settings({**REQUIRED, "BRIDGE_BACKFILL_MAX_MESSAGES": "0"})
    assert settings.backfill_max_messages == 0


def test_invalid_backfill_bounds_are_reported():
    with pytest.raises(ConfigError) as caught:
        load_settings(
            {
                **REQUIRED,
                "BRIDGE_BACKFILL_MAX_MESSAGES": "-1",
                "BRIDGE_BACKFILL_MAX_AGE_HOURS": "0",
            }
        )
    assert caught.value.problems == [
        "BRIDGE_BACKFILL_MAX_MESSAGES must be zero or a positive integer",
        "BRIDGE_BACKFILL_MAX_AGE_HOURS must be a positive finite number",
    ]


def test_backfill_max_age_can_be_30_days():
    settings = load_settings({**REQUIRED, "BRIDGE_BACKFILL_MAX_AGE_HOURS": "720"})
    assert settings.backfill_max_age_hours == 720.0


@pytest.mark.parametrize("raw", ["720.5", "1e300"])
def test_a_backfill_max_age_over_30_days_is_reported(raw):
    # A huge value would overflow the timedelta made from it at startup.
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_BACKFILL_MAX_AGE_HOURS": raw})
    assert caught.value.problems == ["BRIDGE_BACKFILL_MAX_AGE_HOURS must be at most 720"]


def test_backfill_time_limit_defaults_to_90_seconds_and_is_read():
    assert load_settings(REQUIRED).backfill_timeout_s == 90.0
    settings = load_settings({**REQUIRED, "BRIDGE_BACKFILL_TIMEOUT_S": "30"})
    assert settings.backfill_timeout_s == 30.0


@pytest.mark.parametrize("raw", ["0", "-5", "inf", "soon"])
def test_an_invalid_backfill_time_limit_is_reported(raw):
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_BACKFILL_TIMEOUT_S": raw})
    assert [p.split(" must ")[0] for p in caught.value.problems] == ["BRIDGE_BACKFILL_TIMEOUT_S"]


def test_repr_shows_the_backfill_bounds():
    text = repr(load_settings(REQUIRED))
    assert "backfill_max_messages=50" in text
    assert "backfill_max_age_hours=24.0" in text
    assert "backfill_timeout_s=90.0" in text


def test_subscription_idle_hours_zero_turns_closing_idle_subscriptions_off():
    settings = load_settings({**REQUIRED, "BRIDGE_SUBSCRIPTION_IDLE_HOURS": "0"})
    assert settings.subscription_idle_hours == 0.0


@pytest.mark.parametrize("raw", ["-1", "soon", "inf", "nan"])
def test_invalid_subscription_idle_hours_are_reported(raw):
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_SUBSCRIPTION_IDLE_HOURS": raw})
    assert caught.value.problems == [
        "BRIDGE_SUBSCRIPTION_IDLE_HOURS must be a finite number, 0 or more"
    ]


def test_repr_shows_the_subscription_idle_hours():
    settings = load_settings({**REQUIRED, "BRIDGE_SUBSCRIPTION_IDLE_HOURS": "24"})
    assert "subscription_idle_hours=24.0" in repr(settings)


def test_invalid_edit_corrections_is_reported():
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_EDIT_CORRECTIONS": "maybe"})
    assert caught.value.problems == ["BRIDGE_EDIT_CORRECTIONS must be true or false"]


def test_repr_shows_edit_corrections():
    settings = load_settings({**REQUIRED, "BRIDGE_EDIT_CORRECTIONS": "yes"})
    assert "edit_corrections=True" in repr(settings)


def test_subscription_idle_hours_can_be_a_year():
    settings = load_settings({**REQUIRED, "BRIDGE_SUBSCRIPTION_IDLE_HOURS": "8760"})
    assert settings.subscription_idle_hours == 8760.0


@pytest.mark.parametrize("raw", ["8760.5", "1e300"])
def test_subscription_idle_hours_over_a_year_are_reported(raw):
    # A huge value would overflow the timedelta made from it at startup (exit 1, not 2).
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_SUBSCRIPTION_IDLE_HOURS": raw})
    assert caught.value.problems == ["BRIDGE_SUBSCRIPTION_IDLE_HOURS must be at most 8760"]


def test_invalid_relay_muse_user_messages_is_reported():
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_RELAY_MUSE_USER_MESSAGES": "maybe"})
    assert caught.value.problems == ["BRIDGE_RELAY_MUSE_USER_MESSAGES must be true or false"]


def test_stop_reply_wait_zero_turns_the_wait_off():
    settings = load_settings({**REQUIRED, "BRIDGE_STOP_REPLY_WAIT_S": "0"})
    assert settings.stop_reply_wait_s == 0.0


@pytest.mark.parametrize("raw", ["-1", "soon", "inf", "nan"])
def test_invalid_stop_reply_wait_is_reported(raw):
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_STOP_REPLY_WAIT_S": raw})
    assert caught.value.problems == ["BRIDGE_STOP_REPLY_WAIT_S must be a finite number, 0 or more"]


def test_stop_reply_wait_can_be_five_minutes():
    settings = load_settings({**REQUIRED, "BRIDGE_STOP_REPLY_WAIT_S": "300"})
    assert settings.stop_reply_wait_s == 300.0


def test_stop_reply_wait_over_five_minutes_is_reported():
    # The service manager kills a stop that takes longer than its own limit.
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_STOP_REPLY_WAIT_S": "300.5"})
    assert caught.value.problems == ["BRIDGE_STOP_REPLY_WAIT_S must be at most 300"]


def test_repr_shows_the_stop_reply_wait():
    settings = load_settings({**REQUIRED, "BRIDGE_STOP_REPLY_WAIT_S": "5"})
    assert "stop_reply_wait_s=5.0" in repr(settings)


def test_instance_name_is_unset_by_default():
    assert load_settings(REQUIRED).instance_name is None


@pytest.mark.parametrize("name", ["b", "muse-b", "home_2", "0", "a" * 32])
def test_instance_name_is_read(name):
    settings = load_settings({**REQUIRED, "BRIDGE_INSTANCE_NAME": name})
    assert settings.instance_name == name
    assert f"instance_name={name!r}" in repr(settings)


@pytest.mark.parametrize("name", ["Muse", "muse b", "-b", "_b", "a" * 33, "b/c", "b.c"])
def test_invalid_instance_name_is_reported(name):
    # The name labels the logs and can name the systemd instance and the compose project,
    # so it keeps to what all three take.
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_INSTANCE_NAME": name})
    assert caught.value.problems == [
        "BRIDGE_INSTANCE_NAME must be 1 to 32 lowercase letters, digits, '-' or '_', "
        "starting with a letter or digit"
    ]


def test_instance_name_does_not_change_the_default_paths():
    # Adding a name to a running setup must not move it to a new, empty database.
    settings = load_settings({**REQUIRED, "BRIDGE_INSTANCE_NAME": "b"})
    assert settings.db_path == DEFAULT_DB_PATH
    assert settings.musegadget_socket == DEFAULT_MUSEGADGET_SOCKET


def test_the_bot_profile_settings_default_to_off():
    settings = load_settings(REQUIRED)
    assert settings.bot_avatar is None  # the avatar is left as it is
    assert settings.bot_name_from_muse is False


@pytest.mark.parametrize(
    "raw",
    ["/path/to/avatar.png", "avatar.webp", "https://images.example.com/bot.png?size=512"],
)
def test_the_bot_avatar_is_a_file_path_or_an_https_url(raw):
    settings = load_settings({**REQUIRED, "BRIDGE_BOT_AVATAR": f"  {raw} "})
    assert settings.bot_avatar == raw


@pytest.mark.parametrize(
    "raw",
    [
        "http://images.example.com/bot.png",
        "ftp://images.example.com/bot.png",
        "file:///path/to/avatar.png",
        "https:///bot.png",
        "https://",
    ],
)
def test_a_bot_avatar_that_is_neither_a_path_nor_an_https_url_is_reported(raw):
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_BOT_AVATAR": raw})
    assert caught.value.problems == ["BRIDGE_BOT_AVATAR must be a file path or an https:// URL"]


def test_the_bot_name_from_muse_flag_is_read():
    settings = load_settings({**REQUIRED, "BRIDGE_BOT_NAME_FROM_MUSE": "true"})
    assert settings.bot_name_from_muse is True
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_BOT_NAME_FROM_MUSE": "maybe"})
    assert caught.value.problems == ["BRIDGE_BOT_NAME_FROM_MUSE must be true or false"]


def test_repr_keeps_the_avatar_urls_query_and_credentials_out():
    url = "https://user:secret-pass@images.example.com/bot.png?sig=secret-sig#frag"
    settings = load_settings(
        {**REQUIRED, "BRIDGE_BOT_AVATAR": url, "BRIDGE_BOT_NAME_FROM_MUSE": "yes"}
    )
    text = repr(settings)
    assert "bot_avatar='https://images.example.com/bot.png'" in text
    assert "secret" not in text
    assert "bot_name_from_muse=True" in text


def test_the_rebind_forum_flag_is_off_by_default_and_read():
    assert load_settings(REQUIRED).rebind_forum is False
    settings = load_settings({**REQUIRED, "BRIDGE_REBIND_FORUM": "true"})
    assert settings.rebind_forum is True
    assert "rebind_forum=True" in repr(settings)
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_REBIND_FORUM": "maybe"})
    assert caught.value.problems == ["BRIDGE_REBIND_FORUM must be true or false"]


def test_the_sync_thread_title_flag_is_off_by_default_and_read():
    # Renaming threads overwrites the titles people gave them, so it is opt-in (#76).
    assert load_settings(REQUIRED).sync_thread_title is False
    assert "sync_thread_title=False" in repr(load_settings(REQUIRED))
    settings = load_settings({**REQUIRED, "BRIDGE_SYNC_THREAD_TITLE": "yes"})
    assert settings.sync_thread_title is True
    assert "sync_thread_title=True" in repr(settings)
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_SYNC_THREAD_TITLE": "maybe"})
    assert caught.value.problems == ["BRIDGE_SYNC_THREAD_TITLE must be true or false"]


def test_syncing_side_chats_made_in_the_muse_app_is_off_by_default_and_read():
    # It shows private conversations in Discord, so it is opt-in (#78).
    settings = load_settings(REQUIRED)
    assert settings.sync_muse_side_chats is False
    assert settings.side_chat_marker == "[discord]"
    assert "sync_muse_side_chats=False" in repr(settings)
    settings = load_settings(
        {
            **REQUIRED,
            "BRIDGE_SYNC_MUSE_SIDE_CHATS": "true",
            "BRIDGE_SYNC_SIDE_CHAT_MARKER": "  #bridge  ",
        }
    )
    assert settings.sync_muse_side_chats is True
    assert settings.side_chat_marker == "#bridge"
    assert "sync_muse_side_chats=True" in repr(settings)
    assert "side_chat_marker='#bridge'" in repr(settings)


def test_a_blank_marker_takes_the_default():
    settings = load_settings({**REQUIRED, "BRIDGE_SYNC_SIDE_CHAT_MARKER": "   "})
    assert settings.side_chat_marker == "[discord]"


@pytest.mark.parametrize("marker", ["x" * 33, "a\tb", "a\x07"])
def test_a_marker_too_long_or_with_control_characters_is_reported(marker):
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_SYNC_SIDE_CHAT_MARKER": marker})
    assert caught.value.problems == [
        "BRIDGE_SYNC_SIDE_CHAT_MARKER must be 1 to 32 characters without control characters"
    ]


def test_an_invalid_sync_muse_side_chats_flag_is_reported():
    with pytest.raises(ConfigError) as caught:
        load_settings({**REQUIRED, "BRIDGE_SYNC_MUSE_SIDE_CHATS": "maybe"})
    assert caught.value.problems == ["BRIDGE_SYNC_MUSE_SIDE_CHATS must be true or false"]
