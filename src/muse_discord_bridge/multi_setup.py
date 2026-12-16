"""Validate contained Compose projects before pairing or starting a second Muse (#54).

The input is a private pipe from check-instances.sh. Never print the Compose model,
an exception from its parser, argument values or anything supplied by an env file.
"""

from __future__ import annotations

import json
import re
import sys

from muse_discord_bridge.config import ConfigError, load_settings

_BASE = "muse-discord-bridge"
_DB = "/data/bridge.sqlite3"
_SOCKET = "/run/musegadget/musegadget.sock"


def _isolated(config: dict, name: str) -> bool:
    project = "muse-contained-" + name if name else _BASE + "-contained"
    bridge = config["services"]["bridge"]
    gadget = config["services"]["musegadget"]
    env = bridge["environment"]
    if (
        config["name"] != project
        or bridge["container_name"] != (project + "-bridge" if name else _BASE)
        or (name and env.get("BRIDGE_INSTANCE_NAME") != name)
        or env.get("BRIDGE_DB_PATH") != _DB
        or env.get("MUSEGADGET_SOCKET") != _SOCKET
    ):
        return False
    volumes = config["volumes"]
    if not volumes["bridge-data"].get("external"):
        return False
    for key in ("bridge-data", "musegadget-state", "musegadget-socket", "muse-home"):
        prefix = _BASE if not name and key == "bridge-data" else project
        if volumes[key]["name"] != prefix + "_" + key:
            return False

    def mounts(service: dict) -> set[tuple[str, str, bool]]:
        return {
            (v["target"], v["source"], v.get("read_only", False))
            for v in service["volumes"]
            if v["type"] == "volume"
        }

    return mounts(bridge) == {
        ("/data", "bridge-data", False),
        ("/run/musegadget", "musegadget-socket", True),
    } and mounts(gadget) == {
        ("/var/lib/musegadget", "musegadget-state", False),
        ("/run/musegadget", "musegadget-socket", False),
        ("/home/muse", "muse-home", False),
    }


def check(projects: list, directory: str) -> int:
    """Only emit fixed messages and ordinal project numbers, in argument order."""
    if not isinstance(projects, list) or len(projects) < 2:
        raise ValueError
    seen = {"instance": {}, "forum": {}, "bot token": {}}
    errors = []
    for number, (name, template, config) in enumerate(projects, 1):
        if not (name == "" and number == 1) and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", name):
            raise ValueError
        label = f"project {number}"
        expected = "${BRIDGE_INSTANCE_NAME}.env" if name else "env"
        sources = template["services"]["bridge"]["env_file"]
        if [entry["path"] for entry in sources] != [directory + "/" + expected]:
            errors.append(f"{label}: unexpected env_file")
        if not _isolated(config, name):
            errors.append(f"{label}: check project, container, DB and gadget volumes")
        env = config["services"]["bridge"]["environment"]
        try:
            settings = load_settings({k: v for k, v in env.items() if v is not None})
        except ConfigError as exc:
            errors.extend(f"{label}: {problem}" for problem in exc.problems)
            continue
        if settings.rebind_forum:
            errors.append(f"{label}: disable BRIDGE_REBIND_FORUM before starting multiple bots")
        if settings.allow_everyone:
            print(f"WARNING {label}: BRIDGE_ALLOW_EVERYONE is enabled", file=sys.stderr)
        for field, value in (
            ("instance", settings.instance_name),
            ("forum", settings.discord_forum_channel_id),
            ("bot token", settings.discord_bot_token),
        ):
            previous = seen[field].setdefault(value, number)
            if previous != number:
                errors.append(f"projects {previous} and {number}: duplicate {field}")
    for error in errors:
        print("ERROR", error, file=sys.stderr)
    if errors:
        return 2
    print(f"OK: {len(projects)} Compose projects checked offline")
    return 0


def main() -> int:
    try:
        return check(json.load(sys.stdin.buffer), sys.argv[1])
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        print("ERROR: check Compose version, files and configuration", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
