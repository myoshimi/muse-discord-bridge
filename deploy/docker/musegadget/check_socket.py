"""Exercise the real client across the shared volume without a token or a network."""

import asyncio
import os
import sys
from pathlib import Path


async def serve() -> None:
    from fake_musegadget import FakeMusegadget, SubscribeScript

    path = Path("/run/musegadget/musegadget.sock")
    async with FakeMusegadget(path, muse_name=os.environ["TEST_NAME"]) as fake:
        os.chown(path, 0, 10002)
        os.chmod(path, 0o660)
        # The unaffected instance is checked both before and after its peer restarts.
        replay = SubscribeScript(replay=[{"type": "event", "source": fake.muse_name}])
        fake.script_subscribe("chat", replay, replay)
        await asyncio.Event().wait()


async def check() -> None:
    from muse_discord_bridge.muse.client import MuseClient, MuseError

    name = os.environ["BRIDGE_INSTANCE_NAME"]
    client = MuseClient(os.environ["MUSEGADGET_SOCKET"])
    assert os.getuid() == 10001 and 10002 in os.getgroups()
    assert "DISCORD_BOT_TOKEN" not in os.environ
    assert os.statvfs(client.socket_path.parent).f_flag & os.ST_RDONLY
    async with asyncio.timeout(15):
        while True:
            try:
                actual = await client.muse_name()
                break
            except MuseError:
                await asyncio.sleep(0.1)
        assert actual == name
        ack = await client.send("test", "chat")
        assert ack.session_id == "chat" and ack.message_id
        async with client.subscribe("chat") as events:
            assert await anext(events) == {"type": "event", "source": name}
    print("OK: read-only socket, name, send and subscription", name)


if __name__ == "__main__":
    asyncio.run(serve() if sys.argv[1:] == ["serve"] else check())
