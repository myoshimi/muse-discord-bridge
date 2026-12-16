"""Two bridges, two Unix sockets, two forums in one Discord guild (#54)."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from muse_discord_bridge.store import Binding, Store
from tests.fakes.fake_musegadget import FakeMusegadget
from tests.test_bridge import reply_event

ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def run_bridge(
    name: str, forum: int, server: FakeMusegadget, db: Path, webhook: bool, expected: str
):
    # A real process per bot: app.run installs process-wide signal handlers, and each
    # instance needs its own log label. No host settings, credentials or .env are read.
    settings = {
        "DISCORD_BOT_TOKEN": f"fake-{name}",
        "DISCORD_FORUM_CHANNEL_ID": str(forum),
        "BRIDGE_INSTANCE_NAME": name,
        "BRIDGE_DB_PATH": str(db),
        "MUSEGADGET_SOCKET": str(server.path),
        "BRIDGE_ALLOWED_USER_IDS": f"500,{501 if name == 'a' else 502},901,902,700",
        "BRIDGE_POST_VIA_WEBHOOK": str(webhook),
        "BRIDGE_BACKFILL_MAX_MESSAGES": "0",
        "BRIDGE_STOP_REPLY_WAIT_S": "0",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.fakes.multi_muse_bridge",
        json.dumps(settings),
        cwd=ROOT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stderr is not None

    async def wait_for_log(message: str, count: int = 1) -> None:
        async with asyncio.timeout(10):
            while line := await proc.stderr.readline():
                record = json.loads(line)
                assert record["instance"] == name
                assert record["level"] not in {"ERROR", "CRITICAL"}, record
                if record["msg"] == message:
                    count -= 1
                    if count == 0:
                        return
        pytest.fail(f"bridge {name} exited before logging {message}")

    try:
        yield wait_for_log
        proc.terminate()
        out, logs = await asyncio.wait_for(proc.communicate(), 5)
        assert proc.returncode == 0, logs
        assert all(json.loads(line)["instance"] == name for line in logs.splitlines())
        assert json.loads(out) == [
            [forum, forum * 10, server.muse_name if webhook else "bot", expected]
        ]
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.parametrize("webhook", [False, True], ids=["bot", "webhook"])
async def test_two_bridges_route_both_ways_and_restart_independently(tmp_path, webhook):
    db_a, db_b = tmp_path / "a.sqlite3", tmp_path / "b.sqlite3"
    async with (
        FakeMusegadget(muse_name="Muse A") as a,
        FakeMusegadget(muse_name="Muse B") as b,
        run_bridge("b", 200, b, db_b, webhook, "reply-b") as log_b,
    ):
        async with run_bridge("a", 100, a, db_a, webhook, "reply-a") as log_a:
            # Wait for both acknowledgements before sending a reply or stopping a bridge.
            await asyncio.gather(log_a("relayed to muse", 2), log_b("relayed to muse", 2))
            sid_a, sid_b = a.sent[0]["session_id"], b.sent[0]["session_id"]
            assert sid_a != sid_b
            sub_a, sub_b = await asyncio.gather(a.wait_subscribed(sid_a), b.wait_subscribed(sid_b))
            assert await sub_a.push(reply_event(sid_a, "same-id", "reply-a"))
            await log_a("relayed to discord")

        await sub_a.wait_closed()
        # Restart only A. Its repeated gateway messages and repeated reply are duplicates.
        # The same reply ID on B is independent and must be posted there.
        async with run_bridge("a", 100, a, db_a, webhook, "after-restart") as restarted:
            again = await a.wait_subscribed(sid_a, within_s=5)
            assert await again.push(reply_event(sid_a, "same-id", "reply-a"))
            assert await sub_b.push(reply_event(sid_b, "same-id", "reply-b"))
            assert await again.push(reply_event(sid_a, "next-id", "after-restart"))
            await asyncio.gather(log_b("relayed to discord"), restarted("relayed to discord"))

    for server, db, name, i, sid in ((a, db_a, "a", 1, sid_a), (b, db_b, "b", 2, sid_b)):
        assert [r["message"].splitlines()[-1] for r in server.sent] == [
            f"question-{i}-500",
            f"question-{i}-{500 + i}",
        ]
        assert {r["session_id"] for r in server.requests if r.get("op") != "muse_name"} == {sid}
        with Store(db) as store:
            assert store.binding() == Binding(i * 100, name)
            assert [(m.thread_id, m.session_id) for m in store.active_threads()] == [
                (i * 1000, sid)
            ]
            assert store.get_outbound("same-id").state == "posted"
