import io
import json
import logging

from muse_discord_bridge.logging_setup import setup_logging


def _records(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_records_are_json_lines_with_extra_fields():
    stream = io.StringIO()
    setup_logging("INFO", stream)
    logging.getLogger("muse_discord_bridge.test").info(
        "sent %d characters", 12, extra={"thread_id": 42, "session_id": "abc"}
    )
    [record] = _records(stream)
    assert record["level"] == "INFO"
    assert record["logger"] == "muse_discord_bridge.test"
    assert record["msg"] == "sent 12 characters"
    assert record["thread_id"] == 42
    assert record["session_id"] == "abc"
    assert record["ts"].endswith("+00:00")


def test_level_filters_and_exceptions_are_included():
    stream = io.StringIO()
    setup_logging("WARNING", stream)
    log = logging.getLogger("muse_discord_bridge.test")
    log.info("hidden")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        log.exception("failed")
    [record] = _records(stream)
    assert record["msg"] == "failed"
    assert "RuntimeError: boom" in record["exc"]


def test_non_json_values_are_stringified_and_unicode_kept():
    stream = io.StringIO()
    setup_logging("INFO", stream)
    logging.getLogger("x").info("日本語", extra={"obj": object()})
    [record] = _records(stream)
    assert record["msg"] == "日本語"
    assert isinstance(record["obj"], str)


def test_without_an_instance_name_records_have_no_instance_field():
    stream = io.StringIO()
    setup_logging("INFO", stream)
    logging.getLogger("muse_discord_bridge.test").info("hello")
    [record] = _records(stream)
    assert "instance" not in record


def test_an_instance_name_is_on_every_record():
    # Two bridges side by side write to one log store; this tells their lines apart (#54).
    stream = io.StringIO()
    setup_logging("INFO", stream, instance="muse-b")
    logging.getLogger("muse_discord_bridge.test").info("one", extra={"thread_id": 1})
    logging.getLogger("discord.gateway").warning("two")
    records = _records(stream)
    assert [r["instance"] for r in records] == ["muse-b", "muse-b"]
    assert records[0]["thread_id"] == 1
