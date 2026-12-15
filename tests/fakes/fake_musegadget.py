"""A stand-in for the musegadget service's local socket (design doc 3.2).

It speaks the same protocol as the real service over a real Unix socket: one
request per connection, a request is one JSON line, a send gets one JSON line
back, ``subscribe_chat`` gets an NDJSON stream (``ready``, ``chat_event``…,
``error``) and ``muse_name`` gets one line. Requests are checked the way the
service checks them, so a client that builds a bad request gets the service's
error text.

Basic use::

    async with FakeMusegadget() as fake:  # socket in a fresh, short temp dir
        client = MuseClient(fake.path)
        ack = await client.send("hello", "chat-1")  # auto-acked
        assert fake.sent[0]["message"] == "hello"

Scripting sends (each send request takes the next scripted behaviour; once the
script is empty, sends are auto-acked again)::

    fake.script_send(
        fail("not connected to the Muse"),        # {"ok": false, "error": ...}
        fail(status=503),                         # {"ok": false, "status": 503}
        ack("m-1", "chat-1", nested=True),        # ack inside response.result
        Reply({"ok": True, "response": {}}),      # any reply, verbatim
        Raw(b"not json\\n"),                       # bytes as they are
        NoReply(),                                # read it, never answer
        Hangup(),                                 # read it, close without answering
    )
    fake.reset_next_connection()                  # close the next connection unread
    fake.stall_next_connection()                  # accept it, never read it

Subscriptions::

    fake.script_subscribe("chat-1", SubscribeScript(replay=(event_a, event_b)))
    fake.script_subscribe("chat-1", SubscribeScript(fail="Muse chat subscription failed"))
    sub = await fake.wait_subscribed("chat-1")    # ready (and replay) written
    await fake.push_event("chat-1", event)        # to every open subscription of chat-1
    await fake.end_subscriptions("chat-1")        # error record, then close
    await fake.end_subscriptions("chat-1", error=None)  # plain EOF
    await sub.wait_closed()                       # the client left (or the fake ended it)

``muse_name`` answers ``fake.muse_name``; ``script_muse_name`` takes the same
behaviours as ``script_send``.

As with the real service, a side chat can be subscribed to only after a send to
it was acked (or after its ID was put in ``fake.known_sessions``): a chat that
does not exist yet cannot be subscribed to. Pass ``require_existing_chat=False``
to allow any side chat.

Also as with the service, a subscriber that does not read is dropped: when a
write to it does not finish within ``subscription_write_timeout_s`` (10 s), the
fake queues an error record and closes the connection. Kernel socket buffers can
hold megabytes; set ``socket_send_buffer`` (bytes) to make the fake's writes
block sooner.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import re
import shutil
import socket
import tempfile
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_REQUEST = 4 * 1024 * 1024
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")
_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
_MAX_IMAGE = 2 * 1024 * 1024
_SUBSCRIPTION_FAILED = "Muse chat subscription failed"


# --- behaviours for one send or muse_name request -------------------------------------------


@dataclass(frozen=True)
class Reply:
    """Answer with exactly ``body`` (after ``delay`` seconds)."""

    body: dict[str, Any]
    delay: float = 0.0


@dataclass(frozen=True)
class Raw:
    """Answer with these bytes as they are (for malformed replies)."""

    data: bytes


@dataclass(frozen=True)
class NoReply:
    """Read the request, never answer; the connection stays open until the client leaves."""


@dataclass(frozen=True)
class Hangup:
    """Read the request, then close the connection without answering."""


Behaviour = Reply | Raw | NoReply | Hangup


def fail(error: str | None = None, *, status: int | None = None, **extra: Any) -> Reply:
    """A failure reply: ``{"ok": false}`` plus ``error``, ``status`` and any ``extra`` keys."""
    body: dict[str, Any] = {"ok": False}
    if error is not None:
        body["error"] = error
    if status is not None:
        body["status"] = status
    body.update(extra)
    return Reply(body)


def ack(
    message_id: str | None = "fake-msg", session_id: str | None = None, *, nested: bool = False
) -> Reply:
    """A success reply whose acknowledgement carries ``message_id`` and ``session_id``.

    ``nested`` puts the acknowledgement under ``response.result`` instead of
    directly in ``response`` (the client must read both).
    """
    acknowledgement: dict[str, Any] = {}
    if message_id is not None:
        acknowledgement["message_id"] = message_id
    if session_id is not None:
        acknowledgement["session_id"] = session_id
    response = {"result": acknowledgement} if nested else acknowledgement
    return Reply({"ok": True, "status": 200, "response": response})


# --- subscriptions --------------------------------------------------------------------------


@dataclass(frozen=True)
class SubscribeScript:
    """How the fake answers one ``subscribe_chat`` request.

    - ``fail``: send this error record instead of ``ready``, then close
    - ``never_ready``: send nothing and hold the connection until the client leaves
    - ``replay``: chat events written right after ``ready`` (as a reopened
      subscription may replay earlier events)
    - ``then_error`` / ``then_eof``: after the replay, end the subscription with
      that error record, or close it without one
    """

    fail: str | None = None
    never_ready: bool = False
    replay: Sequence[dict[str, Any]] = ()
    then_error: str | None = None
    then_eof: bool = False


class FakeSubscription:
    """The fake's end of one open subscription."""

    def __init__(
        self,
        session_id: str | None,
        request: dict[str, Any],
        writer: asyncio.StreamWriter,
        write_timeout_s: float = 10.0,
    ) -> None:
        self.session_id = session_id
        self.write_timeout_s = write_timeout_s
        self.request = request
        self.delivered: list[dict[str, Any]] = []  # chat events written to the client
        self.ready = asyncio.Event()  # set once ready and the replay were written
        self.closed = asyncio.Event()  # set once the connection is gone
        self._writer = writer
        self._lock = asyncio.Lock()

    @property
    def open(self) -> bool:
        return self.ready.is_set() and not self.closed.is_set()

    async def push(self, event: dict[str, Any]) -> bool:
        """Write one ``chat_event``; False if the connection is gone."""
        if not await self._write({"type": "chat_event", "event": event}):
            return False
        self.delivered.append(event)
        return True

    async def end(self, error: str | None = "Muse connection ended") -> None:
        """End the subscription with an error record (or plain EOF when ``error`` is None)."""
        if error is not None:
            await self._write({"type": "error", "error": error})
        self._close()

    async def wait_closed(self, within_s: float = 2.0) -> None:
        await asyncio.wait_for(self.closed.wait(), within_s)

    async def _write(self, record: dict[str, Any]) -> bool:
        if self.closed.is_set():
            return False
        async with self._lock:
            try:
                self._writer.write(_line(record))
                await asyncio.wait_for(self._writer.drain(), self.write_timeout_s)
            except TimeoutError:
                # The service's words for it; the record waits behind the unread ones.
                self._writer.write(_line(_error(_SUBSCRIPTION_FAILED)))
                self._close()
                return False
            except (ConnectionError, OSError):
                self._close()
                return False
        return True

    def _close(self) -> None:
        self.closed.set()
        self._writer.close()


# --- the server -----------------------------------------------------------------------------


class FakeMusegadget:
    """An asyncio Unix-socket server that behaves like the musegadget service.

    Attributes tests read or set:

    - ``path``: the socket path to hand to the client
    - ``requests``: every request line read, parsed, in order (all ops)
    - ``sent``: every send request read, in order, whatever the answer was
    - ``connections``: how many connections were accepted
    - ``muse_name``: what ``{"op": "muse_name"}`` answers
    - ``known_sessions``: side chats that exist (see ``require_existing_chat``)
    """

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        muse_name: str | None = "Muse",
        require_existing_chat: bool = True,
        subscription_write_timeout_s: float = 10.0,
        socket_send_buffer: int | None = None,
    ) -> None:
        self._tmpdir: str | None = None
        if path is None:
            # AF_UNIX paths are limited to ~107 bytes; pytest's tmp_path can be longer.
            self._tmpdir = tempfile.mkdtemp(prefix="mg-", dir="/tmp")
            path = Path(self._tmpdir) / "mg.sock"
        self.path = Path(path)
        self.muse_name = muse_name
        self.require_existing_chat = require_existing_chat
        self.subscription_write_timeout_s = subscription_write_timeout_s
        self.socket_send_buffer = socket_send_buffer
        self.known_sessions: set[str] = set()
        self.requests: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.connections = 0
        self._send_script: deque[Behaviour] = deque()
        self._muse_name_script: deque[Behaviour] = deque()
        self._subscribe_scripts: defaultdict[str | None, deque[SubscribeScript]] = defaultdict(
            deque
        )
        self._resets = 0
        self._stalls = 0
        self._subscriptions: list[FakeSubscription] = []
        self._changed = asyncio.Condition()
        self._handlers: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.AbstractServer | None = None
        self._message_ids = 0

    # -- lifecycle

    async def __aenter__(self) -> FakeMusegadget:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.stop()

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(
            self._handle, str(self.path), limit=MAX_REQUEST
        )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for writer in list(self._writers):
            writer.close()
        for task in list(self._handlers):
            task.cancel()
        if self._handlers:
            await asyncio.wait(self._handlers, timeout=2)
        if self._server is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._server.wait_closed(), 2)
            self._server = None
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None

    # -- scripting

    def script_send(self, *behaviours: Behaviour) -> None:
        """Queue how the next send requests are answered (then auto-ack again)."""
        self._send_script.extend(behaviours)

    def script_muse_name(self, *behaviours: Behaviour) -> None:
        """Queue how the next muse_name requests are answered (then ``self.muse_name``)."""
        self._muse_name_script.extend(behaviours)

    def script_subscribe(self, session_id: str | None, *scripts: SubscribeScript) -> None:
        """Queue how the next subscriptions to ``session_id`` go (then: ready, no replay)."""
        self._subscribe_scripts[session_id].extend(scripts)

    def reset_next_connection(self, count: int = 1) -> None:
        """Close the next ``count`` connections at once, without reading the request."""
        self._resets += count

    def stall_next_connection(self, count: int = 1) -> None:
        """Accept the next ``count`` connections but never read them (until the fake stops)."""
        self._stalls += count

    # -- waiting and pushing

    async def wait_sent(self, count: int = 1, *, within_s: float = 2.0) -> list[dict[str, Any]]:
        """Wait until at least ``count`` send requests were read; return ``sent``."""
        await self._wait_for(lambda: len(self.sent) >= count, within_s)
        return self.sent

    def subscriptions(self, session_id: str | None = None) -> list[FakeSubscription]:
        """The open (ready, not closed) subscriptions to ``session_id``."""
        return [s for s in self._subscriptions if s.session_id == session_id and s.open]

    async def wait_subscribed(
        self, session_id: str | None = None, *, within_s: float = 2.0
    ) -> FakeSubscription:
        """Wait for an open subscription to ``session_id`` (ready and replay written)."""
        await self._wait_for(lambda: bool(self.subscriptions(session_id)), within_s)
        return self.subscriptions(session_id)[-1]

    async def push_event(self, session_id: str | None, event: dict[str, Any]) -> int:
        """Send ``event`` to every open subscription to ``session_id``; return how many got it."""
        results = [await s.push(event) for s in self.subscriptions(session_id)]
        return sum(results)

    async def end_subscriptions(
        self, session_id: str | None, error: str | None = "Muse connection ended"
    ) -> int:
        """End every open subscription to ``session_id`` (error record, or EOF if None)."""
        subs = self.subscriptions(session_id)
        for sub in subs:
            await sub.end(error)
        return len(subs)

    # -- internals

    async def _wait_for(self, predicate: Any, within_s: float) -> None:
        async with asyncio.timeout(within_s), self._changed:
            await self._changed.wait_for(predicate)

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        self._writers.add(writer)
        self.connections += 1
        try:
            if self.socket_send_buffer is not None:
                writer.get_extra_info("socket").setsockopt(
                    socket.SOL_SOCKET, socket.SO_SNDBUF, self.socket_send_buffer
                )
            if self._resets:
                self._resets -= 1
                return
            if self._stalls:
                self._stalls -= 1
                # asyncio buffers incoming data on its own; stop that, too.
                writer.transport.pause_reading()
                await asyncio.Event().wait()
            await self._serve(reader, writer)
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            self._writers.discard(writer)
            self._handlers.discard(task)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
        except ValueError:  # over the stream limit
            writer.write(_line({"ok": False, "error": "the request is over 4 MiB"}))
            await writer.drain()
            with contextlib.suppress(ValueError):  # read the rest so closing doesn't reset
                await asyncio.wait_for(_discard_line(reader), 10)
            return
        if not line:
            return
        try:
            request = json.loads(line)
        except ValueError as exc:
            await _reply(writer, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return
        self.requests.append(request)
        op = request.get("op") if isinstance(request, dict) else None
        if op == "subscribe_chat":
            await self._subscribe(request, reader, writer)
        elif op == "muse_name":
            await self._answer(
                self._muse_name_script, {"ok": True, "muse_name": self.muse_name}, reader, writer
            )
        else:
            await self._send(request, reader, writer)

    async def _send(
        self, request: Any, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.sent.append(request)
        await self._notify()
        error = _check_send(request)
        if error is not None:
            await _reply(writer, {"ok": False, "error": error})
            return
        session_id = request.get("session_id")
        self._message_ids += 1
        default = ack(f"fake-msg-{self._message_ids}", session_id).body
        body = await self._answer(self._send_script, default, reader, writer)
        if body is not None and body.get("ok") is True and session_id is not None:
            self.known_sessions.add(session_id)

    async def _answer(
        self,
        script: deque[Behaviour],
        default: dict[str, Any],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> dict[str, Any] | None:
        behaviour: Behaviour = script.popleft() if script else Reply(default)
        if isinstance(behaviour, Hangup):
            return None
        if isinstance(behaviour, NoReply):
            await _until_eof(reader)
            return None
        if isinstance(behaviour, Raw):
            writer.write(behaviour.data)
            await writer.drain()
            return None
        if behaviour.delay:
            await asyncio.sleep(behaviour.delay)
        await _reply(writer, behaviour.body)
        return behaviour.body

    async def _subscribe(
        self, request: dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        session_id = request.get("session_id")
        if session_id is not None and not (
            isinstance(session_id, str) and _SESSION_ID_RE.fullmatch(session_id)
        ):
            await _reply(writer, _error("session_id must be letters, digits and dashes"))
            return
        queued = self._subscribe_scripts.get(session_id)
        script = queued.popleft() if queued else SubscribeScript()
        if script.fail is not None:
            await _reply(writer, _error(script.fail))
            return
        if (
            self.require_existing_chat
            and session_id is not None
            and session_id not in self.known_sessions
        ):
            await _reply(writer, _error(_SUBSCRIPTION_FAILED))
            return
        if script.never_ready:
            await _until_eof(reader)
            return
        sub = FakeSubscription(session_id, request, writer, self.subscription_write_timeout_s)
        self._subscriptions.append(sub)
        try:
            await sub._write({"type": "ready"})
            for event in script.replay:
                await sub.push(event)
            sub.ready.set()
            await self._notify()
            if script.then_error is not None or script.then_eof:
                await sub.end(script.then_error)
                return
            leaving = asyncio.ensure_future(_until_eof(reader))
            ended = asyncio.ensure_future(sub.closed.wait())
            try:
                await asyncio.wait({leaving, ended}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                leaving.cancel()
                ended.cancel()
        finally:
            sub._close()
            self._subscriptions.remove(sub)
            await self._notify()


def _check_send(request: Any) -> str | None:
    """The service's own checks of a send request (its error texts)."""
    message = request.get("message") if isinstance(request, dict) else None
    if not isinstance(message, str) or not message.strip():
        return 'expected {"message": "..."}'
    session_id = request.get("session_id")
    if session_id is not None and not (
        isinstance(session_id, str) and _SESSION_ID_RE.fullmatch(session_id)
    ):
        return "session_id must be letters, digits and dashes"
    image = request.get("image")
    if image is None:
        return None
    if not (
        isinstance(image, dict)
        and isinstance(image.get("mime_type"), str)
        and isinstance(image.get("data_base64"), str)
        and isinstance(image.get("filename", ""), str)
    ):
        return "image must be {mime_type, data_base64, filename}"
    try:
        data = base64.b64decode(image["data_base64"], validate=True)
    except binascii.Error:
        return "image data_base64 is not valid base64"
    if image["mime_type"] not in _IMAGE_TYPES:
        return "images must be JPEG, PNG, GIF or WebP"
    if not data:
        return "the image is empty"
    if len(data) > _MAX_IMAGE:
        return f"the image is {len(data):,} bytes; images must be 2 MiB or less"
    return None


def _line(value: dict[str, Any]) -> bytes:
    return json.dumps(value).encode() + b"\n"


def _error(error: str) -> dict[str, Any]:
    return {"type": "error", "error": error}


async def _reply(writer: asyncio.StreamWriter, value: dict[str, Any]) -> None:
    writer.write(_line(value))
    await writer.drain()


async def _until_eof(reader: asyncio.StreamReader) -> None:
    with contextlib.suppress(ConnectionError, OSError):
        while await reader.read(65536):
            pass


async def _discard_line(reader: asyncio.StreamReader) -> None:
    while True:
        chunk = await reader.read(65536)
        if not chunk or chunk.endswith(b"\n"):
            return
