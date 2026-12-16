"""Exercise the deployed bridge and its health probe without Discord credentials."""

import asyncio
import os
import signal
import sys

from muse_discord_bridge import app
from muse_discord_bridge.config import load_settings
from muse_discord_bridge.discord_io.bot import BridgeBot


class OfflineBot(BridgeBot):
    async def start(self, token: str, *, reconnect: bool = True) -> None:
        # Use real gateway handlers and startup work. No login or outbound network.
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGUSR1, lambda: loop.create_task(self.on_disconnect()))
        loop.add_signal_handler(signal.SIGUSR2, lambda: loop.create_task(self.on_resumed()))
        # Let docker exec finish sending the signal before PID 1 exits.
        loop.add_signal_handler(signal.SIGQUIT, loop.call_later, 0.5, os._exit, 1)
        await self.on_ready()
        await asyncio.Event().wait()


if __name__ == "__main__":
    assert "DISCORD_BOT_TOKEN" not in os.environ
    settings = load_settings(
        dict(
            os.environ,
            DISCORD_BOT_TOKEN="offline",
            DISCORD_FORUM_CHANNEL_ID="100",
            BRIDGE_ALLOWED_USER_IDS="500",
            BRIDGE_BACKFILL_MAX_MESSAGES="0",
        )
    )
    sys.exit(asyncio.run(app.run(settings, bot_factory=OfflineBot)))
