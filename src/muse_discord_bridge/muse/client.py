"""Client for the musegadget service's local Unix socket (design doc 3.2).

One request per connection; a request is one JSON line.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# A chat event can be up to 256 KiB; leave room for the record around it.
STREAM_LIMIT = 1024 * 1024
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
        ack_timeout_s: float = 30.0,
        connect_timeout_s: float = 5.0,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.ack_timeout_s = ack_timeout_s
        self.connect_timeout_s = connect_timeout_s

    async def send(
        self, message: str, session_id: str | None = None, *, image: ImagePayload | None = None
    ) -> SendAck:
        """Post ``message`` (and ``image``) to the side chat ``session_id``, or the main chat.

        Raises :class:`MuseNotSent` (safe to retry), :class:`MuseRejected` (don't
        retry) or :class:`MuseSendUnknown` (may have been delivered; don't resend).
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
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path), limit=STREAM_LIMIT),
                self.connect_timeout_s,
            )
        except (OSError, TimeoutError) as exc:
            raise MuseNotSent(f"could not connect to the musegadget service: {exc!r}") from exc
        try:
            try:
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
            except OSError as exc:
                raise MuseNotSent(f"the request could not be written: {exc!r}") from exc
            reply = await self._read_reply(reader)
        finally:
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


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()


def _classify(reply: dict[str, Any]) -> SendAck:
    """Turn the service's reply into an ack, or raise the error class it calls for."""
    if reply.get("sent") == "unknown":
        raise MuseSendUnknown(str(reply.get("error") or "the service does not know if it went"))
    if reply.get("ok") is True:
        return _ack(reply)
    error = reply.get("error")
    status = reply.get("status")
    if reply.get("ok") is False and isinstance(status, int) and not isinstance(status, bool):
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
