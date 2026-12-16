"""Docker health probe (#93). No tokens, message contents or network listeners."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path

from muse_discord_bridge.config import DEFAULT_MUSEGADGET_SOCKET
from muse_discord_bridge.muse.client import MuseClient, MuseError


@asynccontextmanager
async def serve(path: Path | None, status: Callable[[], str]) -> AsyncIterator[None]:
    """Answer on the bridge's own event loop, only while the client is running."""
    if path is None:
        yield
        return

    def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write((status() + "\n").encode("ascii"))
        writer.close()

    with _bound_socket(path) as sock:
        async with await asyncio.start_unix_server(respond, sock=sock):
            yield


@contextmanager
def _bound_socket(path: Path) -> Iterator[socket.socket]:
    # Binding ourselves avoids asyncio unlinking another service's existing socket.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))
        original = path.lstat()
        try:
            path.chmod(0o600)
            sock.setblocking(False)
            yield sock
        finally:
            # Python 3.12 leaves the socket behind. Don't remove a replacement.
            with suppress(FileNotFoundError):
                if os.path.samestat(original, path.lstat()):
                    path.unlink()


async def check(path: Path, gadget: Path, *, timeout_s: float = 2.0) -> str:
    """Return only known labels. Docker retains stdout and stderr in its health log."""
    try:
        async with asyncio.timeout(timeout_s):
            reader, writer = await asyncio.open_unix_connection(str(path), limit=64)
            try:
                state = await reader.readline()
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, ValueError):
        return "bridge-unavailable"
    if state == b"starting\n":
        return "starting"
    if state == b"discord-disconnected\n":
        return "discord-disconnected"
    if state != b"ready\n":
        return "bridge-unavailable"
    try:
        async with asyncio.timeout(timeout_s):
            # This local, read-only operation can succeed even before the name is known.
            await MuseClient(gadget).muse_name()
    except (MuseError, OSError, ValueError, RecursionError):
        return "musegadget-unavailable"
    return "healthy"


def main() -> int:
    path = os.environ.get("BRIDGE_HEALTH_SOCKET", "").strip()
    gadget = os.environ.get("MUSEGADGET_SOCKET", "").strip()
    if not path:
        print("health-disabled")
        return 1
    result = asyncio.run(check(Path(path), Path(gadget) if gadget else DEFAULT_MUSEGADGET_SOCKET))
    print(result)
    return 0 if result == "healthy" else 1


if __name__ == "__main__":
    sys.exit(main())
