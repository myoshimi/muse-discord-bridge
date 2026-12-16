"""Create, check and restore bridge SQLite snapshots on a Linux Docker host (#94)."""

import argparse
import fcntl
import hashlib
import hmac
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

CONTAINER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
GENERATION = re.compile(r"(\d{8}T\d{12}Z)-(sha256|hmac)-([0-9a-f]{64})\.sqlite3")


class BackupError(Exception):
    """A fixed, non-sensitive message suitable for the timer's log."""


def private_file(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
    ):
        raise BackupError("expected a private, owned regular file")


def private_dir(path: Path, *, create: bool) -> None:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise BackupError("expected an owned directory with mode 0700")


@contextmanager
def locked(directory: Path) -> Iterator[int]:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def check_db(path: Path) -> int:
    # Snapshots are closed, standalone files. Do not open a new WAL or migrate a DB.
    uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 7:
            raise BackupError("expected a bridge database (schema 7 or newer)")
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise BackupError("SQLite integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise BackupError("SQLite foreign key check failed")
        db.execute("SELECT discord_thread_id, muse_session_id, origin FROM thread_map LIMIT 0")
        db.execute("SELECT discord_message_id, state FROM inbound_messages LIMIT 0")
        db.execute("SELECT muse_message_id, discord_message_ids FROM outbound_messages LIMIT 0")
        if version >= 8:
            db.execute("SELECT event_key FROM outbound_messages LIMIT 0")
        db.execute("SELECT key, value FROM bridge_state LIMIT 0")
        db.execute("SELECT after_message_id FROM backfill_unread LIMIT 0")
        db.execute("SELECT discord_message_id FROM missing_reply_warnings LIMIT 0")
        return version


def digest(path: Path, container: str, stamp: str, key: bytes | None) -> str:
    mac = hashlib.sha256() if key is None else hmac.new(key, digestmod="sha256")
    mac.update(f"{container}\0{stamp}\0".encode())
    with path.open("rb") as src:
        while block := src.read(1024 * 1024):
            mac.update(block)
    return mac.hexdigest()


def verify(path: Path, name: str, container: str, key: bytes | None) -> int:
    match = GENERATION.fullmatch(name)
    if not match or match[2] != ("sha256" if key is None else "hmac"):
        raise BackupError("invalid generation name or authentication mode")
    private_file(path)
    if not hmac.compare_digest(match[3], digest(path, container, match[1], key)):
        raise BackupError("snapshot checksum or authentication failed")
    return check_db(path)


def publish(temp: Path, path: Path, directory_fd: int) -> None:
    # Atomic and no-clobber, including if someone creates a file during a restore.
    os.link(temp, path)
    temp.unlink()
    os.fsync(directory_fd)


def create(directory: Path, fd: int, container: str, key: bytes | None, keep: int) -> str:
    if keep < 1:
        raise BackupError("keep must be positive")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    method = "sha256" if key is None else "hmac"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
        temp = Path(out.name)
    try:
        with temp.open("wb") as dst, Path(__file__).with_name("snapshot.py").open("rb") as script:
            subprocess.run(
                ["docker", "exec", "-i", container, "python", "-I", "-"],
                stdin=script,
                stdout=dst,
                stderr=subprocess.DEVNULL,
                timeout=300,
                check=True,
            )
            os.fsync(dst.fileno())
        name = f"{stamp}-{method}-{digest(temp, container, stamp, key)}.sqlite3"
        verify(temp, name, container, key)
        publish(temp, directory / name, fd)
    finally:
        temp.unlink(missing_ok=True)

    # Count only intact snapshots. A corrupt or unrelated file must never cause
    # the last known-good copy to be pruned. Leave other signing modes alone.
    valid = 1
    for old in sorted(directory.iterdir(), reverse=True):
        match = GENERATION.fullmatch(old.name)
        if not match or match[2] != method or match[1] >= stamp:
            continue
        try:
            verify(old, old.name, container, key)
        except (BackupError, OSError, sqlite3.Error):
            print("warning: invalid older generation left untouched", file=sys.stderr)
            continue
        valid += 1
        if valid > keep:
            old.unlink()
    return name


def restore(source: Path, dest: Path, container: str, key: bytes | None) -> int:
    private_dir(dest, create=True)
    with locked(dest) as fd:
        if any(dest.iterdir()):
            raise BackupError("restore requires a new or empty directory")
        with tempfile.NamedTemporaryFile(dir=dest, delete=False) as out:
            temp = Path(out.name)
        try:
            with source.open("rb") as src, temp.open("wb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            version = verify(temp, source.name, container, key)
            if any(p != temp for p in dest.iterdir()):
                raise BackupError("restore destination is no longer empty")
            publish(temp, dest / "bridge.sqlite3", fd)
            return version
        finally:
            temp.unlink(missing_ok=True)


def run(args: argparse.Namespace) -> None:
    if not CONTAINER.fullmatch(args.container):
        raise BackupError("invalid container name")
    root = args.root
    private_dir(root, create=args.operation == "create")
    directory = root / args.container
    private_dir(directory, create=args.operation == "create")
    key = None
    if args.key_file:
        private_file(args.key_file)
        if args.key_file.resolve().is_relative_to(root.resolve()):
            raise BackupError("keep the signing key outside the backup root")
        if not 32 <= args.key_file.stat().st_size <= 4096:
            raise BackupError("expected a 32 to 4096 byte signing key")
        key = args.key_file.read_bytes()
    with locked(directory) as fd:
        if args.operation == "create":
            print(create(directory, fd, args.container, key, args.keep))
            return
        if not GENERATION.fullmatch(args.name):
            raise BackupError("invalid generation name")
        path = directory / args.name
        version = verify(path, args.name, args.container, key)
        if args.operation == "restore":
            if args.destination.resolve().is_relative_to(root.resolve()):
                raise BackupError("restore outside the backup root")
            version = restore(path, args.destination, args.container, key)
        print(f"{args.operation} OK (schema {version})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--container", required=True)
    parser.add_argument("--key-file", type=Path)
    operations = parser.add_subparsers(dest="operation", required=True)
    operations.add_parser("create").add_argument("--keep", type=int, default=14)
    operations.add_parser("verify").add_argument("name")
    restore_parser = operations.add_parser("restore")
    restore_parser.add_argument("name")
    restore_parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        run(args)
    except BackupError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"backup operation failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
