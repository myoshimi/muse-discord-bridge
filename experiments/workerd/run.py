"""Run the #24 probes twice with the same disposable workerd storage."""

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from muse_discord_bridge.store import _MIGRATIONS

HERE = Path(__file__).resolve().parent
WORKERD = "workerd@1.20261214.1"

# Change only the snowflakes and cursors in the Python schema. SQLite does not
# imply NOT NULL for a TEXT primary key, unlike INTEGER PRIMARY KEY.
ID_COLUMN = re.compile(
    r"\b(discord_thread_id|forum_channel_id|guild_id|discord_message_id|after_message_id)"
    r"\s+INTEGER\b(?:\s+NOT NULL)?"
)


def main() -> None:
    migrations = [
        [ID_COLUMN.sub(r"\1 TEXT NOT NULL", sql) for sql in version] for version in _MIGRATIONS
    ]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for name in ("config.capnp", "probe.js", "peer.js"):
            shutil.copyfile(HERE / name, root / name)
        (root / "state").mkdir()
        for restart in (False, True):
            # The second process has no access to the first one's JS heap.
            params = {"migrations": migrations, "restart": restart}
            (root / "schema.js").write_text(f"export default {json.dumps(params)};\n")
            subprocess.run(
                ["npx", "--yes", WORKERD, "test", "config.capnp", "-d", "state=state"],
                cwd=root,
                check=True,
                timeout=120,
            )


if __name__ == "__main__":
    main()
