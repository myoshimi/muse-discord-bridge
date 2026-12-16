"""Run the actual online SQLite snapshot and host operations without Docker (#94)."""

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.docker.backup import bridge_backup as backup
from deploy.docker.backup import snapshot
from muse_discord_bridge.store import Binding, Store

PRIVATE = "private test data"


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / "live" / "bridge.sqlite3"
    monkeypatch.setenv("BRIDGE_DB_PATH", str(path))

    def fake_docker(command, *, stdin, stdout, **kwargs):
        assert command[:3] == ["docker", "exec", "-i"]
        assert command[4:] == ["python", "-I", "-"]
        assert stdin.read() == Path(snapshot.__file__).read_bytes()
        with monkeypatch.context() as child:
            child.setattr(sys, "stdout", SimpleNamespace(buffer=stdout))
            snapshot.snapshot(path)
            stdout.flush()

    monkeypatch.setattr(backup.subprocess, "run", fake_docker)
    with Store(path) as store:
        store.bind(Binding(2, "one"))
        store.ensure_thread(thread_id=1, forum_channel_id=2, guild_id=3, title=PRIVATE)
        yield store


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    def invoke(*args, container="one", key=None, success=True):
        command = ["backup", "--root", str(tmp_path / "backups"), "--container", container]
        if key is not None:
            command.extend(["--key-file", str(key)])
        monkeypatch.setattr(sys, "argv", [*command, *map(str, args)])
        result = backup.main()
        out, err = capsys.readouterr()
        assert (result == 0) == success, (out, err)
        assert PRIVATE not in out + err
        if not success:
            assert err and not out
        return out.strip()

    return invoke


def test_online_backup_includes_wal_commits_and_restores_offline(
    source, cli, tmp_path, monkeypatch
):
    # Hold an uncommitted change open throughout the snapshot.
    source._conn.execute("BEGIN IMMEDIATE")
    source._conn.execute("UPDATE thread_map SET thread_title='not committed'")
    assert (tmp_path / "live/bridge.sqlite3-wal").stat().st_size > 0
    name = cli("create")
    source._conn.rollback()
    path = tmp_path / "backups/one" / name
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700
    monkeypatch.setattr(backup.subprocess, "run", lambda *a, **k: pytest.fail("called Docker"))
    assert "verify OK" in cli("verify", name)
    dest = tmp_path / "restore"
    assert "restore OK" in cli("restore", name, dest)
    assert stat.S_IMODE((dest / "bridge.sqlite3").stat().st_mode) == 0o600
    with Store(dest / "bridge.sqlite3") as restored:
        assert restored.binding() == Binding(2, "one")
        assert restored.get_thread(1) == source.get_thread(1)
    # Restoring twice is never an in-place replacement, even with the same name.
    cli("restore", name, dest, success=False)
    cli("restore", name, tmp_path / "live", success=False)
    assert source.get_thread(1).title == PRIVATE


def test_failed_capture_never_prunes_or_leaks_partial_results(source, cli, tmp_path, monkeypatch):
    saved = cli("create")
    folder = tmp_path / "backups/one"

    def partial(*args, **kwargs):
        kwargs["stdout"].write(PRIVATE.encode())
        raise subprocess.CalledProcessError(1, PRIVATE)

    monkeypatch.setattr(backup.subprocess, "run", partial)
    cli("create", "--keep", 1, success=False)
    assert list(folder.iterdir()) == [folder / saved]
    cli("verify", saved)


def test_corrupt_file_or_invalid_foreign_key_never_displaces_good_snapshot(source, cli, tmp_path):
    good = cli("create")
    folder = tmp_path / "backups/one"
    source._conn.execute("PRAGMA foreign_keys=OFF")
    source._conn.execute("DELETE FROM thread_map")
    source._conn.execute(
        "INSERT INTO inbound_messages (discord_message_id,discord_thread_id,state,received_at,"
        "updated_at) VALUES (1,1,'pending','x','x')"
    )
    cli("create", "--keep", 1, success=False)
    assert list(folder.iterdir()) == [folder / good]
    (folder / good).write_bytes(b"truncated")
    cli("verify", good, success=False)
    cli("restore", good, tmp_path / "restore", success=False)
    assert not (tmp_path / "restore").exists()


def test_keep_is_per_container_and_only_counts_valid_generations(source, cli, tmp_path):
    folder = tmp_path / "backups/one"
    first = cli("create")
    second = cli("create")
    corrupt = cli("create")
    (folder / corrupt).write_bytes(b"invalid")
    (folder / "manual.sqlite3").touch()
    other = cli("create", container="two")
    latest = cli("create", "--keep", 2)
    assert not (folder / first).exists()
    assert {f.name for f in folder.iterdir()} == {second, latest, corrupt, "manual.sqlite3"}
    cli("verify", other, container="two")
    cli("create", "--keep", 0, success=False)
    cli("verify", latest)
    shutil.copyfile(folder / latest, folder.parent / "two" / latest)
    (folder.parent / "two" / latest).chmod(0o600)
    cli("verify", latest, container="two", success=False)


def test_authenticated_snapshot_binds_key_container_name_and_data(source, cli, tmp_path):
    key = tmp_path / "key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    name = cli("create", key=key)
    cli("verify", name, key=key)
    cli("verify", name, success=False)
    unsigned = cli("create")
    cli("verify", unsigned, key=key, success=False)
    path = tmp_path / "backups/one" / name
    renamed = "1999" + name[4:]
    path.rename(path.with_name(renamed))
    cli("verify", renamed, key=key, success=False)
    path.with_name(renamed).rename(path)
    key.write_bytes(os.urandom(32))
    cli("verify", name, key=key, success=False)
    key.chmod(0o644)
    cli("create", key=key, success=False)
    key.chmod(0o600)
    key.write_bytes(b"short")
    cli("create", key=key, success=False)


def test_unsafe_paths_and_overlapping_jobs_are_rejected(source, cli, tmp_path):
    for bad in ("..", "/x", "../test", "name with spaces"):
        cli("create", container=bad, success=False)
    name = cli("create")
    folder = tmp_path / "backups/one"
    with backup.locked(folder):
        cli("create", success=False)
    cli("verify", "../" + name, success=False)
    cli("restore", name, folder / "unsafe", success=False)
    dest = tmp_path / "dest"
    dest.mkdir(mode=0o700)
    (dest / "bridge.sqlite3-wal").touch()
    cli("restore", name, dest, success=False)
    link = tmp_path / "link"
    link.symlink_to(dest)
    cli("restore", name, link, success=False)
    (folder.parent / "two").symlink_to(dest)
    cli("create", container="two", success=False)
    saved = folder / name
    saved.rename(dest / "original")
    saved.symlink_to(dest / "original")
    cli("verify", name, success=False)
    folder.chmod(0o755)
    cli("create", success=False)


def test_unrelated_sqlite_and_missing_databases_are_rejected(tmp_path):
    path = tmp_path / "empty.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version=8")
    with pytest.raises(sqlite3.Error):
        backup.check_db(path)
    with pytest.raises(sqlite3.Error):
        backup.check_db(tmp_path / "missing")
    assert not (tmp_path / "missing").exists()
