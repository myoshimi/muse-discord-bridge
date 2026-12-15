"""Choosing, downloading and checking the image sent to Muse with a post."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import pytest

from muse_discord_bridge.bridge import DiscordError
from muse_discord_bridge.discord_io.images import (
    MAX_CANDIDATES,
    MAX_IMAGE_BYTES,
    image_candidates,
    image_type,
    load_image,
)
from muse_discord_bridge.discord_io.models import Attachment, ForumMessage
from muse_discord_bridge.muse.client import ImagePayload

# Tiny synthetic files: just enough bytes for each format's signature.
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 8
GIF = b"GIF89a" + b"\x00" * 8
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 4


def attachment(
    filename: str = "photo.png",
    content_type: str | None = "image/png",
    size: int = 16,
    url: str | None = None,
) -> Attachment:
    return Attachment(
        filename=filename,
        url=url or f"https://cdn.example.com/attachments/{filename}",
        content_type=content_type,
        size=size,
    )


def forum_message(*attachments: Attachment) -> ForumMessage:
    return ForumMessage(
        guild_id=10,
        forum_channel_id=100,
        thread_id=1000,
        thread_title="質問スレッド",
        message_id=5001,
        author_id=500,
        author_name="Alice",
        content="こんにちは",
        attachments=attachments,
        is_starter=False,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )


class Reader:
    """Serves bytes by URL, like DiscordPort.read_attachment."""

    def __init__(self, files: dict[str, bytes | BaseException]) -> None:
        self.files = files
        self.read: list[str] = []

    async def __call__(self, url: str) -> bytes:
        self.read.append(url)
        found = self.files[url]
        if isinstance(found, BaseException):
            raise found
        return found


# --- image_candidates ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        ("image/jpeg", "image/jpeg"),
        ("image/png", "image/png"),
        ("image/gif", "image/gif"),
        ("image/webp", "image/webp"),
        ("IMAGE/PNG; charset=binary", "image/png"),
        ("image/jpg", "image/jpeg"),
    ],
)
def test_an_image_is_chosen_by_its_content_type(content_type, expected):
    picked = attachment(filename="noext", content_type=content_type)

    assert image_candidates([picked]) == [(picked, expected)]


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("a.jpg", "image/jpeg"),
        ("a.JPEG", "image/jpeg"),
        ("a.png", "image/png"),
        ("a.gif", "image/gif"),
        ("a.webp", "image/webp"),
    ],
)
@pytest.mark.parametrize("content_type", [None, "application/octet-stream"])
def test_without_a_useful_content_type_the_extension_decides(filename, expected, content_type):
    picked = attachment(filename=filename, content_type=content_type)

    assert image_candidates([picked]) == [(picked, expected)]


def test_the_suitable_attachments_are_candidates_in_order():
    pdf = attachment("doc.pdf", "application/pdf")
    svg = attachment("logo.svg", "image/svg+xml")
    big = attachment("big.png", "image/png", size=MAX_IMAGE_BYTES + 1)
    empty = attachment("empty.gif", "image/gif", size=0)
    first = attachment("first.jpg", "image/jpeg", size=MAX_IMAGE_BYTES)
    second = attachment("second.png", "image/png")

    assert image_candidates([pdf, svg, big, empty, first, second]) == [
        (first, "image/jpeg"),
        (second, "image/png"),
    ]


def test_at_most_three_candidates_are_tried():
    pngs = [attachment(f"{n}.png") for n in range(5)]

    assert MAX_CANDIDATES == 3
    assert [a for a, _ in image_candidates(pngs)] == pngs[:3]


def test_a_declared_type_that_is_not_an_image_is_not_overridden_by_the_extension():
    assert image_candidates([attachment("clip.png", "video/mp4")]) == []


def test_no_attachments_means_no_image():
    assert image_candidates([]) == []


# --- image_type -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (GIF, "image/gif"),
        (b"GIF87a" + b"\x00" * 8, "image/gif"),
        (WEBP, "image/webp"),
        (b"RIFF\x10\x00\x00\x00WAVEfmt ", None),
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", None),
        (b"", None),
    ],
)
def test_the_type_is_read_from_the_magic_number(data, expected):
    assert image_type(data) == expected


# --- load_image -----------------------------------------------------------------------------


async def test_the_chosen_image_is_downloaded_into_a_payload():
    pdf = attachment("doc.pdf", "application/pdf", url="https://cdn.example.com/doc")
    png = attachment("photo.png", "image/png", url="https://cdn.example.com/photo")
    read = Reader({png.url: PNG})

    image = await load_image(forum_message(pdf, png), read)

    assert image == ImagePayload(mime_type="image/png", data=PNG, filename="photo.png")
    assert read.read == [png.url]


async def test_a_post_without_an_image_downloads_nothing():
    read = Reader({})

    assert await load_image(forum_message(attachment("doc.pdf", "application/pdf")), read) is None
    assert read.read == []


@pytest.mark.parametrize(
    "error",
    [
        DiscordError("discord answered HTTP 404 (NotFound)", permanent=True),
        DiscordError("discord could not be reached", permanent=False),
        RuntimeError("unexpected"),
    ],
)
async def test_a_failed_download_gives_no_image_and_a_warning(caplog, error):
    png = attachment()
    read = Reader({png.url: error})

    with caplog.at_level(logging.WARNING):
        assert await load_image(forum_message(png), read) is None

    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert (record.thread_id, record.message_id) == (1000, 5001)
    assert record.error == type(error).__name__
    # The CDN URL carries a signature that grants access: keep it out of the logs.
    assert "cdn.example.com" not in caplog.text


async def test_a_download_that_hangs_is_given_up():
    png = attachment()

    async def hang(url: str) -> bytes:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with asyncio.timeout(2):
        assert await load_image(forum_message(png), hang, timeout_s=0.01) is None


@pytest.mark.parametrize(
    "data",
    [
        b"not an image at all",
        b"",
        PNG + b"\x00" * MAX_IMAGE_BYTES,  # bigger than the attachment said
    ],
)
async def test_bytes_that_are_not_an_image_muse_takes_are_not_sent(caplog, data):
    png = attachment()
    read = Reader({png.url: data})

    with caplog.at_level(logging.WARNING):
        assert await load_image(forum_message(png), read) is None

    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.mime_type == "image/png"
    assert record.image_bytes == len(data)


async def test_an_image_mislabelled_as_another_supported_type_is_sent_as_what_it_is():
    # Sent as labelled, the service could refuse the whole message.
    labelled_png = attachment("photo.png", "image/png")
    read = Reader({labelled_png.url: JPEG})

    image = await load_image(forum_message(labelled_png), read)

    assert image == ImagePayload(mime_type="image/jpeg", data=JPEG, filename="photo.png")


async def test_when_a_candidate_fails_the_next_one_is_tried(caplog):
    broken = attachment("broken.png", url="https://cdn.example.com/broken")
    fake = attachment("fake.png", url="https://cdn.example.com/fake")
    good = attachment("good.gif", "image/gif", url="https://cdn.example.com/good")
    read = Reader(
        {
            broken.url: DiscordError("discord answered HTTP 404 (NotFound)", permanent=True),
            fake.url: b"not an image",
            good.url: GIF,
        }
    )

    with caplog.at_level(logging.WARNING):
        image = await load_image(forum_message(broken, fake, good), read)

    assert image == ImagePayload(mime_type="image/gif", data=GIF, filename="good.gif")
    assert read.read == [broken.url, fake.url, good.url]
    assert len(caplog.records) == 2


async def test_no_more_than_three_candidates_are_downloaded():
    pngs = [attachment(f"{n}.png", url=f"https://cdn.example.com/{n}") for n in range(5)]
    read = Reader({a.url: b"not an image" for a in pngs})

    assert await load_image(forum_message(*pngs), read) is None
    assert read.read == [a.url for a in pngs[:3]]


async def test_cancelling_a_download_propagates():
    png = attachment()
    started = asyncio.Event()

    async def slow(url: str) -> bytes:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    task = asyncio.create_task(load_image(forum_message(png), slow))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


def test_the_limit_is_the_services_2_mib():
    assert MAX_IMAGE_BYTES == 2 * 1024 * 1024
