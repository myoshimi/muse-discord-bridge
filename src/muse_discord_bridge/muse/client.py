"""Client for the musegadget service's local Unix socket (design doc 3.2).

One request per connection; a request is one JSON line. A failed send is
classified as in the design doc's retry table (section 10):

- :class:`MuseNotSent`: could not connect, could not write the request within
  ``write_timeout_s``, the service says it was not sent / not connected, or Muse
  answered 5xx (except 502 and 504) or 429: retry with backoff
- :class:`MuseRejected`: Muse answered 4xx, or the request failed the service's
  checks: don't retry
- :class:`MuseSendUnknown`: anything after the request was written that is not a
  clear answer (timeout, EOF, unreadable or unknown reply, or a gateway's 502 / 504,
  behind which Muse may have taken the message), or a write that timed out with
  at most its newline unsent: don't resend
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# A chat event can be up to 256 KiB; leave room for the record around it.
STREAM_LIMIT = 1024 * 1024
# How long a graceful close may wait for buffered bytes to go out before aborting.
_CLOSE_TIMEOUT_S = 1.0
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")

# Error texts that say the service never passed the message on. "not connected"
# covers the service's own check and LinkSession's, both made before anything goes out.
_NOT_SENT_MARKERS = ("not connected", "was not sent")
# The service's checks of the request itself: the same request would fail again.
_VALIDATION_PREFIXES = (
    'expected {"message"',
    "session_id must be",
    "image",  # "image must be …", "image data_base64 …", "images must be JPEG, …"
    "the image is",
    "the request is over",
    "wait must be",
)


class MuseError(Exception):
    """Talking to the musegadget service failed."""


class MuseNotSent(MuseError):
    """The message certainly did not reach Muse; sending it again is safe."""


class MuseRejected(MuseError):
    """The service or Muse refused the message; sending it again would fail the same way."""

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason if status is None else f"{reason} (HTTP {status})")
        self.reason = reason
        self.status = status


class MuseSendUnknown(MuseError):
    """The message may have reached Muse; sending it again could post it twice."""


# The service's error record when it will not open a subscription, as for a side chat
# that does not exist.
SUBSCRIPTION_REFUSED = "Muse chat subscription failed"


class MuseSubscriptionError(MuseError):
    """A chat subscription could not open, or it ended; subscribe again to go on.

    ``refused``: the service was reached and refused to open it with its generic error
    (``SUBSCRIPTION_REFUSED``), which is its answer for a side chat that does not exist.
    False for any outage: no connection, no ``ready`` in time, other errors, a closed stream,
    and anything after ``ready``.
    """

    def __init__(self, reason: str, *, refused: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.refused = refused


@dataclass(frozen=True)
class ImagePayload:
    """One picture to send with a message (the service takes JPEG, PNG, GIF, WebP up to 2 MiB)."""

    mime_type: str
    data: bytes = field(repr=False)
    filename: str = ""


@dataclass(frozen=True)
class SendAck:
    """Muse's acknowledgement of a delivered message.

    ``message_id`` is None when Muse accepted the message without naming it.
    ``raw`` is the service's whole reply.
    """

    message_id: str | None
    session_id: str | None
    raw: dict[str, Any] = field(repr=False)


class MuseClient:
    def __init__(
        self,
        socket_path: Path | str,
        *,
        ack_timeout_s: float = 65.0,
        connect_timeout_s: float = 5.0,
        ready_timeout_s: float = 30.0,
        write_timeout_s: float = 10.0,
    ) -> None:
        # The service waits up to 60 s for Muse's answer to a send; wait a little longer
        # so that a slow but successful send is not taken for an unknown one.
        self.socket_path = Path(socket_path)
        self.ack_timeout_s = ack_timeout_s
        self.connect_timeout_s = connect_timeout_s
        self.ready_timeout_s = ready_timeout_s
        self.write_timeout_s = write_timeout_s

    def subscribe(self, session_id: str | None = None) -> Subscription:
        """Follow the side chat ``session_id`` (or the main chat); see :class:`Subscription`."""
        return Subscription(self, session_id)

    async def muse_name(self) -> str | None:
        """The name the user gave their Muse, or None while the service does not know it.

        Raises :class:`MuseError` when the service cannot be asked.
        """
        try:
            reader, writer = await self._connect()
        except (OSError, TimeoutError) as exc:
            raise MuseError(f"could not connect to the musegadget service: {exc!r}") from exc
        try:
            writer.write(b'{"op": "muse_name"}\n')
            await asyncio.wait_for(writer.drain(), self.write_timeout_s)
            reply = await self._read_reply(reader)
        except BaseException as exc:
            _abort(writer)
            if isinstance(exc, OSError | MuseSendUnknown):  # TimeoutError is an OSError
                raise MuseError(f"asking for the Muse's name failed: {exc}") from exc
            raise
        await _close(writer)
        if reply.get("ok") is not True:
            raise MuseError(f"asking for the Muse's name failed: {reply.get('error')}")
        name = reply.get("muse_name")
        return name if isinstance(name, str) and name.strip() else None

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.wait_for(
            asyncio.open_unix_connection(str(self.socket_path), limit=STREAM_LIMIT),
            self.connect_timeout_s,
        )

    async def send(
        self, message: str, session_id: str | None = None, *, image: ImagePayload | None = None
    ) -> SendAck:
        """Post ``message`` (and ``image``) to the side chat ``session_id``, or the main chat.

        Raises :class:`MuseNotSent` (safe to retry), :class:`MuseRejected` (don't
        retry) or :class:`MuseSendUnknown` (may have been delivered; don't resend).

        Cancelling a send (directly or through an outer timeout) drops the
        connection at once, but once the request may have been written the
        message may still reach Muse: treat a cancelled send as unknown, never
        retry it. Use ``ack_timeout_s`` rather than an outer timeout, so the
        outcome comes back classified.
        """
        if not isinstance(message, str) or not message.strip():
            raise MuseRejected("the message is blank")
        _check_session_id(session_id, MuseRejected)
        request: dict[str, Any] = {"message": message}
        if session_id is not None:
            request["session_id"] = session_id
        if image is not None:
            request["image"] = {
                "mime_type": image.mime_type,
                "data_base64": base64.b64encode(image.data).decode("ascii"),
                "filename": image.filename,
            }
        fields = {
            "session_id": session_id,
            "length": len(message),
            "image_bytes": len(image.data) if image else 0,
        }
        try:
            return await self._send(request, fields)
        except MuseError as exc:
            log.warning(
                "send to muse failed",
                extra={**fields, "error_class": type(exc).__name__, "reason": str(exc)},
            )
            raise

    async def _send(self, request: dict[str, Any], fields: dict[str, Any]) -> SendAck:
        try:
            reader, writer = await self._connect()
        except (OSError, TimeoutError) as exc:
            raise MuseNotSent(f"could not connect to the musegadget service: {exc!r}") from exc
        try:
            try:
                writer.write(json.dumps(request).encode() + b"\n")
                await asyncio.wait_for(writer.drain(), self.write_timeout_s)
            except OSError as exc:  # includes TimeoutError
                # Aborting drops what is still in our buffer, but the service's readline
                # returns a partial line at EOF: once the closing "}" has left (only the
                # newline, or nothing, is unsent), it may still get the whole request.
                if isinstance(exc, TimeoutError) and writer.transport.get_write_buffer_size() < 2:
                    raise MuseSendUnknown(
                        f"the request was written but for its last bytes: {exc!r}"
                    ) from exc
                raise MuseNotSent(f"the request could not be written: {exc!r}") from exc
            reply = await self._read_reply(reader)
        except BaseException:
            _abort(writer)  # never wait on a stalled service, not even when cancelled
            raise
        await _close(writer)
        result = _classify(reply)
        log.info("sent to muse", extra={**fields, "muse_message_id": result.message_id})
        return result

    async def _read_reply(self, reader: asyncio.StreamReader) -> dict[str, Any]:
        """The reply to a request that was written; anything else means \"maybe delivered\"."""
        try:
            line = await asyncio.wait_for(reader.readline(), self.ack_timeout_s)
        except TimeoutError as exc:
            raise MuseSendUnknown(f"no reply within {self.ack_timeout_s:g} s") from exc
        except (OSError, ValueError) as exc:
            raise MuseSendUnknown(f"reading the reply failed: {exc!r}") from exc
        if not line.endswith(b"\n"):
            raise MuseSendUnknown("the service closed the connection without a reply")
        try:
            reply = json.loads(line)
        except ValueError as exc:  # includes UnicodeDecodeError
            raise MuseSendUnknown(f"the reply is not JSON ({len(line)} bytes)") from exc
        if not isinstance(reply, dict):
            raise MuseSendUnknown("the reply is not a JSON object")
        return reply


class Subscription:
    """One ``subscribe_chat`` stream: an async context manager and an async iterator.

    ::

        async with client.subscribe(session_id) as events:  # returns once "ready" came
            async for event in events:                     # each chat_event's ``event``
                ...

    Entering raises :class:`MuseSubscriptionError` when the service answers with
    an error, closes the connection, or sends nothing within ``ready_timeout_s``.
    Iteration ends by raising :class:`MuseSubscriptionError` when the service
    ends the stream (an error record, or EOF), e.g. because it reconnected to
    Muse; subscribe again then. Leaving the context closes the connection, and an
    iteration still waiting then just stops. Opening may replay earlier events,
    so the caller must drop duplicates by ID.
    """

    def __init__(self, client: MuseClient, session_id: str | None) -> None:
        self._client = client
        self.session_id = session_id
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ended: MuseSubscriptionError | None = None
        self._closed = False

    async def __aenter__(self) -> Subscription:
        _check_session_id(self.session_id, MuseSubscriptionError)
        request: dict[str, Any] = {"op": "subscribe_chat"}
        if self.session_id is not None:
            request["session_id"] = self.session_id
        try:
            self._reader, self._writer = await self._client._connect()
        except (OSError, TimeoutError) as exc:
            raise self._fail(f"could not connect to the musegadget service: {exc!r}") from exc
        try:
            self._writer.write(json.dumps(request).encode() + b"\n")
            await self._writer.drain()
            await asyncio.wait_for(self._until_ready(), self._client.ready_timeout_s)
        except BaseException as exc:
            await self.aclose()
            if isinstance(exc, TimeoutError):
                raise self._fail(f"no ready within {self._client.ready_timeout_s:g} s") from exc
            if isinstance(exc, OSError):
                raise self._fail(f"the subscription request failed: {exc!r}") from exc
            raise
        log.info("subscribed to muse chat", extra={"session_id": self.session_id})
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the connection; an iteration waiting on it stops."""
        self._closed = True
        if self._writer is not None:
            await _close(self._writer)

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> dict[str, Any]:
        if self._reader is None:
            raise RuntimeError("enter the subscription with 'async with' before iterating")
        while True:
            record = await self._next_record()
            if record.get("type") == "chat_event" and isinstance(record.get("event"), dict):
                return record["event"]
            if record.get("type") == "error":
                raise self._end(str(record.get("error") or "the subscription failed"))
            # ready again, or a record type this client does not know: skip it

    async def _until_ready(self) -> None:
        record = await self._next_record()
        if record.get("type") == "error":
            error = record.get("error")
            raise self._fail(
                str(error or "the subscription failed"), refused=error == SUBSCRIPTION_REFUSED
            )
        if record.get("type") != "ready":
            raise self._fail(f"expected ready, got {str(record.get('type'))[:40]!r}")

    async def _next_record(self) -> dict[str, Any]:
        """The next JSON object on the stream; malformed lines are dropped."""
        assert self._reader is not None
        while True:
            if self._ended is not None:
                raise self._ended
            try:
                line = await self._reader.readline()
            except (OSError, ValueError) as exc:
                if self._closed:
                    raise StopAsyncIteration from None
                raise self._end(f"reading the subscription failed: {exc!r}") from exc
            if self._closed:
                raise StopAsyncIteration
            if not line:
                raise self._end("the service closed the subscription")
            try:
                record = json.loads(line)
            except ValueError:
                log.warning(
                    "dropping a malformed record from muse",
                    extra={"session_id": self.session_id, "length": len(line)},
                )
                continue
            if isinstance(record, dict):
                return record

    def _fail(self, reason: str, *, refused: bool = False) -> MuseSubscriptionError:
        log.warning(
            "muse subscription did not open",
            extra={"session_id": self.session_id, "reason": reason},
        )
        return MuseSubscriptionError(reason, refused=refused)

    def _end(self, reason: str) -> MuseSubscriptionError:
        self._ended = MuseSubscriptionError(reason)
        log.warning(
            "muse subscription ended", extra={"session_id": self.session_id, "reason": reason}
        )
        return self._ended


async def _close(writer: asyncio.StreamWriter) -> None:
    """Close gracefully, but abort if that takes longer than ``_CLOSE_TIMEOUT_S``."""
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), _CLOSE_TIMEOUT_S)
    except OSError:  # includes TimeoutError
        _abort(writer)
    except BaseException:
        _abort(writer)
        raise


def _abort(writer: asyncio.StreamWriter) -> None:
    """Drop the connection at once, discarding anything not yet written."""
    writer.transport.abort()


def _classify(reply: dict[str, Any]) -> SendAck:
    """Turn the service's reply into an ack, or raise the error class it calls for."""
    if reply.get("sent") == "unknown":
        raise MuseSendUnknown(str(reply.get("error") or "the service does not know if it went"))
    if reply.get("ok") is True:
        return _ack(reply)
    error = reply.get("error")
    status = reply.get("status")
    if reply.get("ok") is False and isinstance(status, int) and not isinstance(status, bool):
        if status in (502, 504):  # a gateway's answer: Muse behind it may have taken it
            raise MuseSendUnknown(f"Muse answered HTTP {status}")
        if 500 <= status <= 599 or status == 429:  # 429: Muse asks us to come back later
            raise MuseNotSent(f"Muse answered HTTP {status}")
        if 400 <= status <= 499:
            raise MuseRejected("Muse refused the message", status)
    if reply.get("ok") is False and isinstance(error, str):
        if any(marker in error for marker in _NOT_SENT_MARKERS):
            raise MuseNotSent(error)
        if error.startswith(_VALIDATION_PREFIXES):
            raise MuseRejected(error)
    raise MuseSendUnknown(f"unrecognised reply: {error or status or 'no error given'}")


def _check_session_id(session_id: str | None, error: type[MuseError]) -> None:
    if session_id is not None and not (
        isinstance(session_id, str) and _SESSION_ID_RE.fullmatch(session_id)
    ):
        raise error("session_id must be 1 to 64 letters, digits and dashes")


def _ack(reply: dict[str, Any]) -> SendAck:
    response = reply.get("response")
    found = response.get("result", response) if isinstance(response, dict) else None
    if not isinstance(found, dict):
        return SendAck(None, None, reply)
    message_id = next(
        (
            found[key]
            for key in ("message_id", "reply_to_message_id")
            if isinstance(found.get(key), str) and found[key]
        ),
        None,
    )
    session_id = found.get("session_id")
    return SendAck(message_id, session_id if isinstance(session_id, str) else None, reply)
