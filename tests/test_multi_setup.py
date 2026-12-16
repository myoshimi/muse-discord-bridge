"""Offline checks for independent Compose instances (#54)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from muse_discord_bridge.multi_setup import check

DIRECTORY = "/etc/muse-discord-bridge"
PRIVATE = "sensitive-instance"
TOKEN = "synthetic-private-token"
FORUM = "812345"
BRIDGE = "muse-discord-bridge"
SCRIPT = Path(__file__).parents[1] / "deploy/docker/musegadget/check-instances.sh"


def project(name=PRIVATE, forum=FORUM, token=TOKEN):
    prefix = "muse-contained-" + name if name else BRIDGE + "-contained"
    filename = "${BRIDGE_INSTANCE_NAME}.env" if name else "env"
    template = {"services": {"bridge": {"env_file": [{"path": f"{DIRECTORY}/{filename}"}]}}}
    env = {
        "DISCORD_FORUM_CHANNEL_ID": forum,
        "DISCORD_BOT_TOKEN": token,
        "BRIDGE_ALLOWED_USER_IDS": "501",
        "BRIDGE_DB_PATH": "/data/bridge.sqlite3",
        "MUSEGADGET_SOCKET": "/run/musegadget/musegadget.sock",
    }
    if name:
        env["BRIDGE_INSTANCE_NAME"] = name

    def mount(key, path, ro=False):
        return dict(type="volume", source=key, target=path, read_only=ro)

    bridge = {
        "container_name": prefix + "-bridge" if name else BRIDGE,
        "environment": env,
        "volumes": [
            mount("bridge-data", "/data"),
            mount("musegadget-socket", "/run/musegadget", True),
        ],
    }
    gadget = {
        "volumes": [
            mount("musegadget-state", "/var/lib/musegadget"),
            mount("musegadget-socket", "/run/musegadget"),
            mount("muse-home", "/home/muse"),
        ]
    }
    volumes = {
        key: {"name": prefix + "_" + key}
        for key in ("musegadget-state", "musegadget-socket", "muse-home")
    }
    volumes["bridge-data"] = {
        "name": (prefix if name else BRIDGE) + "_bridge-data",
        "external": True,
    }
    return [
        name,
        template,
        {"name": prefix, "volumes": volumes, "services": {"bridge": bridge, "musegadget": gadget}},
    ]


def check_result(capsys, second, expected, first=None):
    code = check([first or project("a", "501", "fake-a"), second], DIRECTORY)
    out, err = capsys.readouterr()
    for secret in (PRIVATE, TOKEN, FORUM, "501", "fake-a"):
        assert secret not in out + err
    if expected:
        assert code == 2 and expected in err
        assert not out
    else:
        assert code == 0 and "OK" in out
    return err


def test_default_and_named_projects_and_allowlist_overlap(capsys):
    assert not check_result(capsys, project(), None, first=project("", "501", "fake-a"))
    assert not check_result(capsys, project(), None)


def test_unsafe_or_invalid_settings(capsys, monkeypatch):
    monkeypatch.setenv("BRIDGE_ALLOW_EVERYONE", "true")
    second = project()
    env = second[2]["services"]["bridge"]["environment"]
    env["BRIDGE_ALLOWED_USER_IDS"] = None
    check_result(capsys, second, "BRIDGE_ALLOWED_USER_IDS")
    env["BRIDGE_ALLOW_EVERYONE"] = "true"
    assert "WARNING" in check_result(capsys, second, None)
    env["BRIDGE_REBIND_FORUM"] = "yes"
    check_result(capsys, second, "BRIDGE_REBIND_FORUM")
    env["BRIDGE_SEND_MAX_ATTEMPTS"] = TOKEN
    check_result(capsys, second, "BRIDGE_SEND_MAX_ATTEMPTS")


@pytest.mark.parametrize(
    ("first", "expected"),
    [
        (project(PRIVATE, "91", "another"), "duplicate instance"),
        (project("a", "0" + FORUM, "another"), "duplicate forum"),
        (project("a", "91", " " + TOKEN), "duplicate bot token"),
    ],
)
def test_duplicates_are_compared_after_parsing(capsys, first, expected):
    check_result(capsys, project(), expected, first=first)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("name",), PRIVATE),
        (("services", "bridge", "container_name"), BRIDGE),
        (("services", "bridge", "environment", "BRIDGE_INSTANCE_NAME"), "other"),
        (("services", "bridge", "environment", "BRIDGE_DB_PATH"), "/tmp/file"),
        (("services", "bridge", "environment", "MUSEGADGET_SOCKET"), "/tmp/socket"),
        (("volumes", "bridge-data", "external"), False),
        (("volumes", "bridge-data", "name"), BRIDGE + "_bridge-data"),
        (("volumes", "musegadget-state", "name"), "shared"),
        (("volumes", "muse-home", "name"), "shared"),
        (("volumes", "musegadget-socket", "name"), "shared"),
        (("services", "bridge", "volumes", 1, "read_only"), False),
        (("services", "musegadget", "volumes", 0, "type"), "bind"),
        (("services", "bridge", "volumes", 0, "source"), "muse-home"),
    ],
)
def test_wrong_project_or_volume(capsys, path, value):
    second = project()
    obj = second[2]
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = value
    check_result(capsys, second, "check project")


def test_env_file_must_replace_the_default(capsys):
    second = project()
    second[1]["services"]["bridge"]["env_file"].append({"path": DIRECTORY + "/env"})
    check_result(capsys, second, "unexpected env_file")


@pytest.mark.parametrize("payload", [TOKEN, "{}", "[]", json.dumps([project(), [PRIVATE, {}, {}]])])
def test_cli_handles_incomplete_or_malformed_compose_output_without_echoing_it(payload):
    proc = subprocess.run(
        [sys.executable, "-m", "muse_discord_bridge.multi_setup", DIRECTORY],
        input=payload,
        text=True,
        capture_output=True,
    )
    assert proc.returncode == 2 and not proc.stdout
    assert proc.stderr == "ERROR: check Compose version, files and configuration\n"


def test_script_checks_file_permissions_and_redacts_compose_failures(tmp_path):
    # The fake engine runs the checker locally. No Docker daemon or credentials required.
    script = tmp_path / SCRIPT.name
    script.write_text(SCRIPT.read_text().replace(DIRECTORY, str(tmp_path)))
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/bash
set -e
if [[ $1 == run ]]; then
    exec "$PYTHON" -m muse_discord_bridge.multi_setup "$PWD"
fi
if [[ -n ${COMPOSE_ENV_FILES:-} || $COMPOSE_DISABLE_ENV_FILE != 1 ]]; then
    echo "unexpected environment" > "$PWD/failure"
fi
echo "$FAKE_TOKEN" >&2
exit 1
"""
    )
    docker.chmod(0o700)

    def invoke(first):
        result = subprocess.run(
            ["bash", str(script), first, "b"],
            env={
                **os.environ,
                "PYTHON": sys.executable,
                "FAKE_TOKEN": TOKEN,
                "COMPOSE_ENV_FILES": TOKEN,
                "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            },
            text=True,
            capture_output=True,
        )
        assert result.returncode and not result.stdout
        assert PRIVATE not in result.stderr and TOKEN not in result.stderr
        assert not (tmp_path / "failure").exists()
        return result.stderr

    assert "invalid instance name" in invoke("../" + PRIVATE)
    path = tmp_path / (PRIVATE + ".env")
    path.touch()
    path.chmod(0o644)
    assert "permissions" in invoke(PRIVATE)
    path.chmod(0o600)
    assert "permissions" not in invoke(PRIVATE)
    (tmp_path / "alias.env").symlink_to(path)
    assert "permissions" in invoke("alias")
    (tmp_path / "another.env").hardlink_to(path)
    assert "permissions" in invoke(PRIVATE)
    directory = tmp_path / "wrong.env"
    directory.mkdir()
    nested = directory / "env"
    nested.touch()
    nested.chmod(0o600)
    assert "permissions" in invoke("wrong")
