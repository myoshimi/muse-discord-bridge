"""Run via docker exec as the bridge user. Only the database goes to stdout."""

import os
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path


def snapshot(source: Path) -> None:
    if os.environ["BRIDGE_DB_PATH"] != str(source) or source.is_symlink():
        raise ValueError("unexpected database path")
    deadline = time.monotonic() + 240

    def check_time(status: int, remaining: int, total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError("database backup timed out")

    # /tmp in the bridge is small. A private, short-lived copy in /data also works
    # for databases larger than memory. Never use immutable=1 on the live WAL.
    with tempfile.TemporaryDirectory(dir=source.parent) as work:
        copy = Path(work) / "snapshot"
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live,
            closing(sqlite3.connect(copy)) as target,
        ):
            live.backup(target, pages=256, progress=check_time)
        with copy.open("rb") as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer)


if __name__ == "__main__":
    os.umask(0o077)
    snapshot(Path("/data/bridge.sqlite3"))
