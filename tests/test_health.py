"""Exercise the health command, bridge event loop and real Unix sockets together (#93)."""

import asyncio
import os
import signal
import stat
import sys

import pytest

from muse_discord_bridge import app, health
from muse_discord_bridge.config import Settings, load_settings
from muse_discord_bridge.discord_io.bot import BridgeBot
from tests.fakes.fake_musegadget import FakeMusegadget, NoReply, Raw, fail


@pytest.fixture
async def gadget():
    async with FakeMusegadget(muse_name="private-name") as fake:
        yield fake


def test_health_is_opt_in_and_whitespace_is_ignored():
    env = {
        "DISCORD_BOT_TOKEN": "private-token",
        "DISCORD_FORUM_CHANNEL_ID": "1",
        "BRIDGE_ALLOW_EVERYONE": "true",
    }
    assert load_settings(env).health_socket is None
    env["BRIDGE_HEALTH_SOCKET"] = " /tmp/health.sock "
    assert str(load_settings(env).health_socket) == "/tmp/health.sock"


async def test_bridge_startup_disconnect_resume_and_shutdown(gadget, monkeypatch):
    path = gadget.path.with_name("status.sock")
    settings = Settings(
        discord_bot_token="private-token",
        discord_forum_channel_id=1,
        musegadget_socket=gadget.path,
        health_socket=path,
        db_path=":memory:",
        backfill_max_messages=0,
    )
    starting = asyncio.Event()
    allow_start = asyncio.Event()
    ready = asyncio.Event()
    original_start = app.Bridge.start

    async def slow_start(self):
        starting.set()
        await allow_start.wait()
        await original_start(self)

    monkeypatch.setattr(app.Bridge, "start", slow_start)

    class OfflineBot(BridgeBot):
        async def start(self, token):
            await self.on_ready()
            ready.set()
            await asyncio.Event().wait()

    def create(**kwargs):
        nonlocal bot
        bot = OfflineBot(**kwargs)
        return bot

    bot = None
    running = asyncio.create_task(app.run(settings, bot_factory=create))
    try:
        await asyncio.wait_for(starting.wait(), timeout=3)
        assert await health.check(path, gadget.path) == "starting"
        assert not gadget.requests
        await bot.on_disconnect()
        allow_start.set()
        await asyncio.wait_for(ready.wait(), timeout=3)
        assert await health.check(path, gadget.path) == "discord-disconnected"
        await bot.on_resumed()
        assert await health.check(path, gadget.path) == "healthy"
        await bot.on_disconnect()
        assert await health.check(path, gadget.path) == "discord-disconnected"
        await bot.on_ready()
        assert await health.check(path, gadget.path) == "healthy"
        assert gadget.requests == [{"op": "muse_name"}] * 2
    finally:
        if not running.done():
            os.kill(os.getpid(), signal.SIGTERM)
        assert await asyncio.wait_for(running, timeout=3) == app.EXIT_OK
    assert await health.check(path, gadget.path) == "bridge-unavailable"


async def test_probe_does_not_steal_an_existing_socket(gadget, caplog):
    settings = Settings(
        discord_bot_token="private-token",
        discord_forum_channel_id=1,
        musegadget_socket=gadget.path,
        health_socket=gadget.path,
        db_path=":memory:",
    )
    login = asyncio.Event()

    class OfflineBot(BridgeBot):
        async def start(self, token):
            login.set()

    assert await app.run(settings, bot_factory=OfflineBot) == app.EXIT_BAD_SETTINGS
    assert not login.is_set()
    assert "could not open the health socket" in caplog.text
    assert "private-token" not in caplog.text
    async with health.serve(gadget.path.with_name("status.sock"), lambda: "ready"):
        assert await health.check(gadget.path.with_name("status.sock"), gadget.path) == "healthy"


async def test_missing_or_frozen_event_loop_and_bad_status(gadget):
    path = gadget.path.with_name("status.sock")
    assert await health.check(path, gadget.path) == "bridge-unavailable"
    async with health.serve(path, lambda: "untrusted"):
        assert await health.check(path, gadget.path) == "bridge-unavailable"

    async def stalled(reader, writer):
        await reader.read()
        writer.close()

    async with await asyncio.start_unix_server(stalled, path=path):
        assert await health.check(path, gadget.path, timeout_s=0.1) == "bridge-unavailable"
    assert not gadget.requests


async def test_gadget_unavailable_then_healthy_without_sending_a_message(gadget):
    path = gadget.path.with_name("status.sock")
    gadget.script_muse_name(NoReply(), Raw(b"broken\n"), fail("private-error"))
    async with health.serve(path, lambda: "ready"):
        assert await health.check(path, path.with_name("missing")) == "musegadget-unavailable"
        for _ in range(3):
            assert await health.check(path, gadget.path, timeout_s=0.1) == "musegadget-unavailable"
        gadget.muse_name = None  # a known service, but the name has not arrived yet
        assert await health.check(path, gadget.path) == "healthy"
    assert gadget.requests == [{"op": "muse_name"}] * 4


async def test_cli_output_is_safe_for_docker_health_logs(gadget):
    path = gadget.path.with_name("status.sock")

    async def invoke(status, message, enabled=True):
        env = {
            "DISCORD_BOT_TOKEN": "private-token",
            "MUSEGADGET_SOCKET": str(gadget.path),
        }
        if enabled:
            env["BRIDGE_HEALTH_SOCKET"] = str(path)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "muse_discord_bridge.health",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=6)
        assert proc.returncode == status
        assert stdout == message.encode() + b"\n"
        assert not stderr

    await invoke(1, "health-disabled", enabled=False)
    async with health.serve(path, lambda: "ready"):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        gadget.script_muse_name(fail("private-error"))
        await invoke(1, "musegadget-unavailable")
        await invoke(0, "healthy")
    await invoke(1, "bridge-unavailable")
