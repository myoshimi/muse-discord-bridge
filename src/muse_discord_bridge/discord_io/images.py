"""The image sent to Muse with a post: chosen from its attachments, downloaded, checked.

The musegadget service takes one JPEG, PNG, GIF or WebP of up to 2 MiB per message
(design 3.2). The first attachment that fits is sent; every attachment stays listed in the
text all the same. Anything that goes wrong here leaves the post text-only, with a warning.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from pathlib import PurePosixPath

from muse_discord_bridge.discord_io.models import Attachment, ForumMessage
from muse_discord_bridge.muse.client import ImagePayload

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 2 * 1024 * 1024
# Discord's CDN is quick; a stalled download must not hold the thread's queue for long.
DOWNLOAD_TIMEOUT_S = 30.0

_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}
_EXTENSIONS = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
# Content types that say nothing about the file: the extension decides instead.
_UNTYPED = frozenset({"", "application/octet-stream"})


def choose_image(attachments: Iterable[Attachment]) -> tuple[Attachment, str] | None:
    """The first attachment Muse can take as an image, with its MIME type; None if none.

    The type comes from ``content_type``, or from the file name's extension when Discord
    gave no useful type. Attachments over :data:`MAX_IMAGE_BYTES` are passed over.
    """
    for attachment in attachments:
        mime_type = _declared_type(attachment)
        if mime_type is not None and 0 < attachment.size <= MAX_IMAGE_BYTES:
            return attachment, mime_type
    return None


def _declared_type(attachment: Attachment) -> str | None:
    declared = (attachment.content_type or "").split(";")[0].strip().lower()
    if declared in _UNTYPED:
        return _EXTENSIONS.get(PurePosixPath(attachment.filename).suffix.lower())
    declared = _ALIASES.get(declared, declared)
    return declared if declared in _TYPES else None


def image_type(data: bytes) -> str | None:
    """The image type the bytes' magic number says, if it is one Muse takes."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def load_image(
    msg: ForumMessage,
    read: Callable[[str], Awaitable[bytes]],
    *,
    timeout_s: float = DOWNLOAD_TIMEOUT_S,
) -> ImagePayload | None:
    """Download the image to send with ``msg``; None if it has none or it cannot be sent.

    ``read`` downloads an attachment's URL (``DiscordPort.read_attachment``). Discord's
    attachment URLs expire, so call this right before sending. A failed or stalled
    download, or bytes that are not the declared type, give None and a WARNING (without
    the URL: it carries a signature that grants access to the file).
    """
    chosen = choose_image(msg.attachments)
    if chosen is None:
        return None
    attachment, mime_type = chosen
    fields = {"thread_id": msg.thread_id, "message_id": msg.message_id, "mime_type": mime_type}
    try:
        async with asyncio.timeout(timeout_s):
            data = await read(attachment.url)
    except Exception as exc:  # includes TimeoutError; cancellation goes through
        log.warning(
            "could not download the image; sending the post without it",
            extra={**fields, "error": type(exc).__name__},
        )
        return None
    if len(data) > MAX_IMAGE_BYTES or image_type(data) != mime_type:
        log.warning(
            "the image is not what it says it is; sending the post without it",
            extra={**fields, "image_bytes": len(data), "detected": image_type(data)},
        )
        return None
    return ImagePayload(mime_type=mime_type, data=data, filename=attachment.filename)
