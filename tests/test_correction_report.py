"""Correction observations from normal JSON log records, without raw events (#79)."""

import json
import logging
import subprocess
import sys

import pytest

from muse_discord_bridge.correction_report import summarize
from muse_discord_bridge.logging_setup import JsonFormatter
from muse_discord_bridge.muse.events import ReplyAssembler
from muse_discord_bridge.store import Store
from tests.fakes.fake_musegadget import FakeMusegadget
from tests.fakes.fake_port import FakeDiscordPort
from tests.test_bridge import make_bridge, reply_event, subscribed, wait_text
from tests.test_muse_events import SESSION, ev

EVENTS = "muse_discord_bridge.muse.events"
BRIDGE = "muse_discord_bridge.bridge"
DETECTED = "a reply already final was corrected"
EDITED = "edited the reply on discord"
SECRET = "秘密の本文"


@pytest.mark.parametrize("source", ["done", "draft", "stream"])
@pytest.mark.parametrize("different", [True, False])
def test_the_first_usable_row_after_done_is_compared_once(source, different, caplog):
    caplog.set_level(logging.INFO, logger=EVENTS)
    a = ReplyAssembler(SESSION)
    a.feed(ev("delta.message_start", message_id="m"))
    a.feed(ev("delta.text_append", message_id="m", text=SECRET))
    if source == "draft":
        a.feed(ev("message.assistant", message_id="m", display_text_ready=False, content=SECRET))
    assert a.feed(
        ev("delta.message_done", message_id="m", content=SECRET if source == "done" else "")
    )
    assert not a.feed(
        ev("message.assistant", message_id="m", display_text_ready=False, content="x")
    )
    assert not a.feed(ev("message.assistant", message_id="m", content=""))
    assert not a.feed(ev("message.assistant", message_id="m", session_id="other", content="x"))
    row = ev("message.assistant", message_id="m", content="変更" if different else f" {SECRET} \n")
    assert bool(a.feed(row)) == different
    assert not a.feed(row)
    assert a.feed(ev("message.assistant", message_id="m", content="後の訂正"))
    lines = [JsonFormatter().format(r) for r in caplog.records]
    assert all(
        SECRET not in line and "変更" not in line and "後の訂正" not in line for line in lines
    )
    [comparison] = [json.loads(line) for line in lines if "text_source" in line]
    assert comparison["text_source"] == source
    assert "session_id" not in comparison and "muse_message_id" not in comparison
    report = summarize(lines)
    prefix = "done" if source == "done" else "fallback"
    assert report[f"{prefix}_pairs"] == 1
    assert report[f"{prefix}_differences"] == int(different)
    assert report["detected"] == report["unmatched_detections"] == 1 + int(different)


async def test_an_actual_bridge_log_pairs_the_detection_with_the_edit(caplog):
    caplog.set_level(logging.INFO, logger="muse_discord_bridge")
    async with FakeMusegadget() as server:
        with Store(":memory:") as store:
            port = FakeDiscordPort()
            bridge = make_bridge(server, store, port, edit_corrections=True)
            await bridge.start()
            try:
                sub, sid = await subscribed(server, store, bridge)
                await sub.push(reply_event(sid, "m", "元の本文"))
                await wait_text(store, "m", "元の本文")
                await sub.push(reply_event(sid, "m", SECRET))
                await wait_text(store, "m", SECRET)
            finally:
                await bridge.stop()
    report = summarize(JsonFormatter(instance="private").format(r) for r in caplog.records)
    assert report["replies_posted"] == report["detected"] == report["completed"] == 1
    assert report["chunks"] == report["edited"] == 1
    assert report["unmatched_outcomes"] == report["unmatched_detections"] == 0
    assert report["done_pairs"] == report["fallback_pairs"] == 0


def log(msg, *, instance="bot", sid=SESSION, mid="m", **kwargs):
    return json.dumps(
        dict(
            logger=EVENTS if msg == DETECTED else BRIDGE,
            msg=msg,
            instance=instance,
            session_id=sid,
            muse_message_id=mid,
            **kwargs,
        )
    )


def test_a_partial_log_never_pairs_different_chats_replies_or_bridges():
    lines = [
        log(DETECTED),
        log(DETECTED),
        log(EDITED, instance="other"),
        log(EDITED, sid="different"),
        log(EDITED, mid="else"),
        log("will edit the reply again"),
        log("discord refused editing the reply"),
        log(EDITED, chunks=3, edited=1, skipped=1, posted=1, deleted=0),
        log(DETECTED),
        log("not applying a correction to a reply that is not posted"),
        log(DETECTED),
        log("relayed to discord", mid="user:from-app"),
    ]
    report = summarize(lines)
    assert report["detected"] == 4
    assert report["completed"] == report["failed"] == report["ignored"] == 1
    assert report["unmatched_detections"] == 1
    assert report["unmatched_outcomes"] == 3
    assert report["replies_posted"] == report["unreadable"] == 0
    assert report["chunks"] == 3
    assert report["posted"] == report["skipped"] == report["edited"] == 1


def test_the_cli_does_not_echo_identifiers_untrusted_fields_or_malformed_input():
    lines = [
        SECRET,
        "null",
        '{"msg": {}}',
        log(DETECTED, sid=[]),
        log(DETECTED, instance=SECRET),
        log(EDITED, instance=SECRET, chunks=SECRET, posted=0, edited=0, deleted=0, skipped=0),
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "muse_discord_bridge.correction_report"],
        input="\n".join(lines).encode() + b"\n\xff",
        capture_output=True,
        check=True,
    )
    assert not proc.stderr
    assert SESSION not in proc.stdout.decode() and SECRET not in proc.stdout.decode()
    report = json.loads(proc.stdout)
    assert report["unreadable"] == 6
    assert report["completed"] == 1 and report["chunks"] == 0
    assert all(type(n) is int for n in report.values())
