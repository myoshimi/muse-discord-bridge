"""One offline bridge process for test_multi_muse (#54).

Only the Discord transport is fake. Both bots see the same posts in the same guild.
Write the captured Discord replies to stdout on exit; the app's JSON logs go to stderr.
"""

from __future__ import annotations

import asyncio
import json
import sys

from muse_discord_bridge import app
from muse_discord_bridge.config import load_settings
from muse_discord_bridge.discord_io.bot import BridgeBot
from muse_discord_bridge.logging_setup import setup_logging
from tests.fakes.fake_discord import FakeClientUser, FakeGuild, FakeMember, FakeMessage
from tests.fakes.fake_webhook import FakeForum, FakeHistoryThread, FakeWebhook


class OfflineBot(BridgeBot):
    async def start(self, token: str, *, reconnect: bool = True) -> None:
        index = {"fake-a": 1, "fake-b": 2}[token]
        self._connection.user = FakeClientUser(id=900 + index)
        guild = FakeGuild()
        self.channels = {}
        for i in (1, 2):
            thread = FakeHistoryThread(id=i * 1000)
            thread.parent_id = i * 100
            thread.guild = guild
            hook = FakeWebhook(owner_id=900 + i, threads={thread.id: thread})
            forum = FakeForum([hook])
            forum.id = thread.parent_id
            self.channels[forum.id] = forum
            self.channels[thread.id] = thread

        await self.on_ready()
        for i in (1, 2):
            thread = self.channels[i * 1000]
            # The first user is allowed by both bots. The next two are each allowed by
            # just one. Bot and webhook IDs pass the allowlists to test loop prevention.
            for offset, author in enumerate((500, 501, 502, 901, 902, 700)):
                await self.on_message(
                    FakeMessage(
                        channel=thread,
                        id=thread.id + offset,
                        author=FakeMember(id=author, bot=author in (901, 902)),
                        webhook_id=700 if author == 700 else None,
                        content=f"question-{i}-{author}",
                    )
                )
        await asyncio.Event().wait()  # app.run handles SIGTERM and closes the bot

    def get_channel(self, channel_id: int):
        return self.channels.get(channel_id)

    async def close(self) -> None:
        await super().close()
        replies = []
        for channel in self.channels.values():
            if isinstance(channel, FakeForum):
                for hook in channel.hooks:
                    for message in hook.messages:
                        replies.append(
                            [channel.id, message.channel.id, message.author.name, message.content]
                        )
            else:
                for text, _ in channel.sent:
                    replies.append([channel.parent_id, channel.id, "bot", text])
        print(json.dumps(replies))


if __name__ == "__main__":
    settings = load_settings(json.loads(sys.argv[1]))
    setup_logging("INFO", stream=sys.stderr, instance=settings.instance_name)
    sys.exit(asyncio.run(app.run(settings, bot_factory=OfflineBot)))
