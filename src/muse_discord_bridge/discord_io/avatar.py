"""The bot's avatar image (#65): read from a file or downloaded, then checked.

``BRIDGE_BOT_AVATAR`` names a file or an https:// URL. The musegadget service gives only
the Muse's name, not its picture, so the user supplies the image. Discord takes a PNG,
JPEG, GIF or WebP; the type is told by the bytes' magic number, not the name. Images over
:data:`MAX_AVATAR_BYTES` are refused before Discord sees them.

:class:`AvatarError` messages are safe to log: they never hold the URL (its query may be a
signature that grants access) or the file's contents.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import aiohttp

from muse_discord_bridge.config import is_avatar_url
from muse_discord_bridge.discord_io.images import image_type

# What Discord accepts for an avatar upload.
MAX_AVATAR_BYTES = 10 * 1024 * 1024
DOWNLOAD_TIMEOUT_S = 30.0
_CHUNK = 64 * 1024


class AvatarError(Exception):
    """The image cannot be used. The message says why, without the URL."""


async def load_avatar(
    source: str, *, max_bytes: int = MAX_AVATAR_BYTES, timeout_s: float = DOWNLOAD_TIMEOUT_S
) -> bytes:
    """The image ``source`` names, checked to be one Discord takes as an avatar.

    Raises :class:`AvatarError` when it cannot be read or is not such an image.
    """
    if is_avatar_url(source):
        if not source.lower().startswith("https://"):
            raise AvatarError("the avatar URL must be https://")
        data = await download_image(source, max_bytes=max_bytes, timeout_s=timeout_s)
    else:
        data = await asyncio.to_thread(read_image_file, Path(source), max_bytes)
    if image_type(data) is None:
        raise AvatarError("the avatar is not a PNG, JPEG, GIF or WebP image")
    return data


def read_image_file(path: Path, max_bytes: int) -> bytes:
    """The file's bytes, at most ``max_bytes`` of them."""
    try:
        with path.open("rb") as file:
            data = file.read(max_bytes + 1)
    except OSError as exc:
        raise AvatarError(f"could not read the avatar file ({type(exc).__name__})") from None
    return _within(data, max_bytes)


async def download_image(
    url: str, *, max_bytes: int, timeout_s: float = DOWNLOAD_TIMEOUT_S
) -> bytes:
    """The body at ``url``, at most ``max_bytes`` of it.

    A short-lived aiohttp session of its own: discord.py's is private to it. With
    ``trust_env=True`` it uses the proxies set in the environment (``HTTPS_PROXY``), and it
    also reads ``~/.netrc`` (or ``NETRC``) and sends the login found there for the host.

    Redirects are not followed: aiohttp would follow one from ``https://`` to ``http://``
    and read the image in the clear. A redirect is an :class:`AvatarError`; the URL it
    leads to is what to set instead.
    """
    try:
        async with (
            asyncio.timeout(timeout_s),
            aiohttp.ClientSession(trust_env=True) as session,
            session.get(url, allow_redirects=False) as response,
        ):
            if 300 <= response.status < 400:
                # Where it leads is not told: its query may be a signature too.
                raise AvatarError(
                    f"the avatar URL redirects (HTTP {response.status}); use the URL it leads to"
                )
            if response.status != 200:
                raise AvatarError(f"the image server answered HTTP {response.status}")
            if response.content_length is not None and response.content_length > max_bytes:
                raise AvatarError(_too_large(max_bytes))
            data = bytearray()
            async for chunk in response.content.iter_chunked(_CHUNK):
                data += chunk
                if len(data) > max_bytes:
                    raise AvatarError(_too_large(max_bytes))
    except TimeoutError:
        raise AvatarError(f"downloading the avatar timed out after {timeout_s:g} s") from None
    except (aiohttp.ClientError, OSError, ValueError) as exc:
        # aiohttp's error text carries the URL; keep only the kind of error.
        raise AvatarError(f"could not download the avatar ({type(exc).__name__})") from None
    return bytes(data)


def _within(data: bytes, max_bytes: int) -> bytes:
    if len(data) > max_bytes:
        raise AvatarError(_too_large(max_bytes))
    return data


def _too_large(max_bytes: int) -> str:
    return f"the avatar is larger than {max_bytes} bytes"
