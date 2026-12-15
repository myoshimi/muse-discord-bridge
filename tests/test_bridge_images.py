"""The bridge sends a post's image along with its text (issue #14)."""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from muse_discord_bridge.bridge import Bridge, DiscordError
from muse_discord_bridge.discord_io.formatting import format_for_muse
from muse_discord_bridge.discord_io.images import MAX_IMAGE_BYTES
from muse_discord_bridge.discord_io.models import Attachment
from muse_discord_bridge.store import Store
from tests.fakes.fake_musegadget import FakeMusegadget, Reply, ack, fail
from tests.fakes.fake_port import FakeDiscordPort
from tests.test_bridge import (
    FAST,
    THREAD_ID,
    WAIT_FOR_REPLIES,
    forum_message,
    make_bridge,
    reply_event,
    seed_thread,
    session_of,
    wait_until,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8  # a tiny synthetic file: just the signature
PNG_URL = "https://cdn.example.com/attachments/photo.png"
PDF_URL = "https://cdn.example.com/attachments/doc.pdf"


def png(url: str = PNG_URL, size: int = len(PNG)) -> Attachment:
    return Attachment(filename="photo.png", url=url, content_type="image/png", size=size)


def pdf() -> Attachment:
    return Attachment(filename="doc.pdf", url=PDF_URL, content_type="application/pdf", size=10)


@pytest.fixture
async def fake() -> AsyncIterator[FakeMusegadget]:
    async with FakeMusegadget() as server:
        yield server


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "bridge.sqlite3") as s:
        yield s


@pytest.fixture
def port() -> FakeDiscordPort:
    return FakeDiscordPort()


@pytest.fixture
async def bridge(fake, store, port) -> AsyncIterator[Bridge]:
    b = make_bridge(fake, store, port)
    await b.start()
    yield b
    await b.stop()


def sent_image(data: bytes, filename: str = "photo.png") -> dict[str, str]:
    return {
        "mime_type": "image/png",
        "data_base64": base64.b64encode(data).decode("ascii"),
        "filename": filename,
    }


async def test_an_image_attachment_is_sent_as_an_image_with_every_attachment_listed(
    fake, store, port, bridge
):
    msg = replace(forum_message(), attachments=(pdf(), png()))
    port.attachments[PNG_URL] = PNG

    bridge.handle_message(msg)

    [request] = await fake.wait_sent(1)
    assert request == {
        "message": format_for_muse(msg),
        "session_id": session_of(store),
        "image": sent_image(PNG),
    }
    assert PDF_URL in request["message"] and PNG_URL in request["message"]
    assert port.attachment_reads == [PNG_URL]
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")


async def test_a_post_without_an_image_sends_text_only(fake, store, port, bridge):
    msg = replace(forum_message(), attachments=(pdf(),))

    bridge.handle_message(msg)

    [request] = await fake.wait_sent(1)
    assert "image" not in request
    assert port.attachment_reads == []


async def test_an_image_that_cannot_be_downloaded_leaves_the_post_text_only(
    fake, store, port, bridge, caplog
):
    msg = replace(forum_message(), attachments=(png(),))
    port.attachments[PNG_URL] = DiscordError("discord answered HTTP 404 (NotFound)", permanent=True)

    with caplog.at_level(logging.WARNING):
        bridge.handle_message(msg)
        [request] = await fake.wait_sent(1)
        await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")

    assert request == {"message": format_for_muse(msg), "session_id": session_of(store)}
    assert port.reactions == []
    assert any(
        r.levelno == logging.WARNING and getattr(r, "message_id", None) == msg.message_id
        for r in caplog.records
    )


async def test_a_retried_send_carries_the_image_without_downloading_it_again(
    fake, store, port, bridge
):
    fake.script_send(fail("not connected to the Muse"))
    msg = replace(forum_message(), attachments=(png(),))
    port.attachments[PNG_URL] = PNG

    bridge.handle_message(msg)

    sent = await fake.wait_sent(2)
    assert [r["image"] for r in sent] == [sent_image(PNG)] * 2
    assert port.attachment_reads == [PNG_URL]
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")


async def test_after_a_restart_the_image_is_read_from_the_post_read_again(fake, store, port):
    # The URL stored by the last run has expired; reading the post again gives a fresh one.
    session = seed_thread(store)
    fresh = "https://cdn.example.com/attachments/photo.png?fresh"
    msg = replace(forum_message(), attachments=(png(url=fresh),))
    store.accept_inbound(msg.message_id, THREAD_ID)
    port.messages[msg.message_id] = msg
    port.attachments[fresh] = PNG
    bridge = make_bridge(fake, store, port)

    await bridge.start()
    try:
        [request] = await fake.wait_sent(1)
        assert request["session_id"] == session
        assert request["image"] == sent_image(PNG)
        assert port.attachment_reads == [fresh]
    finally:
        await bridge.stop()


async def test_an_image_at_the_size_limit_goes_through_the_socket(fake, store, port, bridge):
    # ~2.7 MiB of base64 in one request line, with the client's default write timeout.
    data = PNG + bytes(MAX_IMAGE_BYTES - len(PNG))
    msg = replace(forum_message(), attachments=(png(size=len(data)),))
    port.attachments[PNG_URL] = data

    bridge.handle_message(msg)

    [request] = await fake.wait_sent(1, within_s=5)
    assert request["image"] == sent_image(data)
    await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent", within_s=5)


async def test_a_stop_during_the_download_leaves_the_post_pending(fake, store, port):
    downloading = asyncio.Event()

    async def hang(url: str) -> bytes:
        downloading.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    port.read_attachment = hang
    bridge = make_bridge(fake, store, port, timing=replace(FAST, shutdown_grace_s=0.01))
    await bridge.start()
    msg = replace(forum_message(), attachments=(png(),))
    bridge.handle_message(msg)
    await asyncio.wait_for(downloading.wait(), 2)

    await bridge.stop()

    # Nothing went to Muse: the next start sends it, not "unknown" with a warning.
    assert store.get_inbound(msg.message_id).state == "pending"
    assert fake.sent == []


async def test_a_send_refused_with_its_image_goes_again_as_text_only(
    fake, store, port, bridge, caplog
):
    # Refused means not sent, so the text-only send cannot post the message twice.
    fake.script_send(fail(status=400))
    msg = replace(forum_message(), attachments=(png(),))
    port.attachments[PNG_URL] = PNG

    with caplog.at_level(logging.WARNING):
        bridge.handle_message(msg)
        sent = await fake.wait_sent(2)
        await wait_until(lambda: store.get_inbound(msg.message_id).state == "sent")

    assert sent[0]["image"] == sent_image(PNG)
    assert sent[1] == {"message": format_for_muse(msg), "session_id": session_of(store)}
    assert port.reactions == []
    assert "cdn.example.com" not in caplog.text


async def test_a_text_only_send_refused_after_the_image_was_refused_fails(
    fake, store, port, bridge
):
    fake.script_send(fail(status=400), fail(status=400))
    msg = replace(forum_message(), attachments=(png(),))
    port.attachments[PNG_URL] = PNG

    bridge.handle_message(msg)

    await port.wait_reactions(1)
    assert store.get_inbound(msg.message_id).state == "failed"
    assert len(fake.sent) == 2


async def test_a_download_that_ends_after_a_stop_began_sends_nothing(fake, store, port):
    downloading, release = asyncio.Event(), asyncio.Event()

    async def slow(url: str) -> bytes:
        downloading.set()
        await release.wait()
        return PNG

    port.read_attachment = slow
    bridge = make_bridge(fake, store, port)
    await bridge.start()
    msg = replace(forum_message(), attachments=(png(),))
    bridge.handle_message(msg)
    await asyncio.wait_for(downloading.wait(), 2)

    stopping = asyncio.create_task(bridge.stop())
    await asyncio.sleep(0.01)  # the stop has begun and waits for the worker
    release.set()
    await stopping

    # A send started now could be cut off by the grace period and become "unknown".
    assert store.get_inbound(msg.message_id).state == "pending"
    assert fake.sent == []


async def test_a_queued_image_is_not_downloaded_while_stop_waits_for_replies(fake, store, port):
    port.attachments[PNG_URL] = PNG
    bridge = make_bridge(fake, store, port, timing=WAIT_FOR_REPLIES)
    await bridge.start()
    fake.script_send(Reply(ack("m-1").body, delay=0.1))
    bridge.handle_message(forum_message())
    queued = replace(forum_message(), attachments=(png(),))
    bridge.handle_message(queued)
    await fake.wait_sent(1)

    stopping = asyncio.create_task(bridge.stop())
    sub = await fake.wait_subscribed(session_of(store))
    await asyncio.sleep(0.05)
    assert port.attachment_reads == []  # nothing is downloaded for a send that cannot start
    await sub.push(reply_event(session_of(store), "a-1", "返答"))

    await asyncio.wait_for(stopping, 1.0)
    assert store.get_inbound(queued.message_id).state == "pending"
