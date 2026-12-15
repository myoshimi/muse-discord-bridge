from __future__ import annotations

import asyncio
import base64
import logging
import os
import socket
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from muse_discord_bridge.muse.client import (
    ImagePayload,
    MuseClient,
    MuseError,
    MuseNotSent,
    MuseRejected,
    MuseSendUnknown,
    SendAck,
)
from tests.fakes.fake_musegadget import FakeMusegadget, Hangup, NoReply, Raw, Reply, ack, fail


@pytest.fixture
async def fake() -> AsyncIterator[FakeMusegadget]:
    async with FakeMusegadget() as server:
        yield server


@pytest.fixture
def client(fake: FakeMusegadget) -> MuseClient:
    return MuseClient(fake.path, ack_timeout_s=0.2, connect_timeout_s=0.2)


@pytest.fixture
def short_dir() -> Iterator[Path]:
    # AF_UNIX paths are limited to ~107 bytes; pytest's tmp_path can be longer.
    path = Path(tempfile.mkdtemp(prefix="mc-", dir="/tmp"))
    yield path
    for child in path.iterdir():
        child.unlink()
    path.rmdir()


# --- send: success and acknowledgement parsing ---------------------------------------------


async def test_send_posts_one_json_line_and_returns_the_ack(fake, client):
    result = await client.send("hello Muse", "chat-1")

    assert fake.sent == [{"message": "hello Muse", "session_id": "chat-1"}]
    assert result.message_id == "fake-msg-1"
    assert result.session_id == "chat-1"
    assert isinstance(result, SendAck)


async def test_send_without_session_id_goes_to_the_main_chat(fake, client):
    await client.send("hi")

    assert fake.sent == [{"message": "hi"}]


async def test_ack_nested_under_result_is_read(fake, client):
    fake.script_send(ack("m-9", "chat-1", nested=True))

    result = await client.send("hi", "chat-1")

    assert (result.message_id, result.session_id) == ("m-9", "chat-1")


async def test_ack_reply_to_message_id_is_used_when_message_id_is_missing(fake, client):
    fake.script_send(Reply({"ok": True, "response": {"reply_to_message_id": "m-3"}}))

    result = await client.send("hi", "chat-1")

    assert result.message_id == "m-3"
    assert result.session_id is None


@pytest.mark.parametrize(
    "response",
    [{}, None, "accepted", {"message_id": 42}, {"message_id": ""}, {"result": "x"}],
)
async def test_ok_without_a_usable_message_id_still_counts_as_delivered(fake, client, response):
    body = {"ok": True, "response": response}
    fake.script_send(Reply(body))

    result = await client.send("hi", "chat-1")

    assert result.message_id is None
    assert result.raw == body


# --- send: checked before connecting ------------------------------------------------------


@pytest.mark.parametrize("message", ["", "   ", "\n\t"])
async def test_blank_message_is_rejected_without_connecting(fake, client, message):
    with pytest.raises(MuseRejected):
        await client.send(message, "chat-1")

    assert fake.connections == 0


@pytest.mark.parametrize("session_id", ["", "has space", "under_score", "x" * 65, "日本語"])
async def test_bad_session_id_is_rejected_without_connecting(fake, client, session_id):
    with pytest.raises(MuseRejected):
        await client.send("hi", session_id)

    assert fake.connections == 0


async def test_session_id_of_64_letters_digits_and_dashes_is_accepted(fake, client):
    session_id = "aZ0-" * 16

    await client.send("hi", session_id)

    assert fake.sent[0]["session_id"] == session_id


# --- send: could not connect -> not sent --------------------------------------------------


async def test_missing_socket_is_not_sent(short_dir):
    client = MuseClient(short_dir / "absent.sock", connect_timeout_s=0.2)

    with pytest.raises(MuseNotSent):
        await client.send("hi", "chat-1")


async def test_socket_nobody_listens_on_is_not_sent(short_dir):
    path = short_dir / "dead.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))  # bound but not listening: connect is refused
    try:
        with pytest.raises(MuseNotSent):
            await MuseClient(path, connect_timeout_s=0.2).send("hi")
    finally:
        sock.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
async def test_socket_without_permission_is_not_sent(fake):
    fake.path.chmod(0o000)

    with pytest.raises(MuseNotSent):
        await MuseClient(fake.path, connect_timeout_s=0.2).send("hi")

    assert fake.connections == 0


async def test_exceptions_share_one_base_class():
    for exc in (MuseNotSent, MuseRejected, MuseSendUnknown):
        assert issubclass(exc, MuseError)


# --- send: the service's failure replies --------------------------------------------------

NOT_SENT_ERRORS = [
    "not connected to the Muse",
    "ConnectionError: the pairing changed before the message went; it was not sent",
    "another request on this chat was still waiting for its answer; this message was not sent",
    "could not follow Muse's replies (it did not open in time); the message was not sent",
    "ConnectionError: Muse session is not connected",
]


@pytest.mark.parametrize("error", NOT_SENT_ERRORS)
async def test_error_saying_it_was_not_sent_is_not_sent(fake, client, error):
    fake.script_send(fail(error))

    with pytest.raises(MuseNotSent):
        await client.send("hi", "chat-1")


@pytest.mark.parametrize("status", [500, 502, 503, 599, 429])
async def test_server_error_or_rate_limit_status_is_not_sent(fake, client, status):
    fake.script_send(fail(status=status, response=None))

    with pytest.raises(MuseNotSent):
        await client.send("hi", "chat-1")


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422])
async def test_client_error_status_is_rejected_with_the_status(fake, client, status):
    fake.script_send(fail(status=status, response={"detail": "no"}))

    with pytest.raises(MuseRejected) as caught:
        await client.send("hi", "chat-1")

    assert caught.value.status == status


VALIDATION_ERRORS = [
    'expected {"message": "..."}',
    "session_id must be letters, digits and dashes",
    "image must be {mime_type, data_base64, filename}",
    "image data_base64 is not valid base64",
    "images must be JPEG, PNG, GIF or WebP",
    "the image is empty",
    "the image is 3,000,000 bytes; images must be 2 MiB or less",
    "the request is over 4 MiB",
]


@pytest.mark.parametrize("error", VALIDATION_ERRORS)
async def test_validation_error_is_rejected(fake, client, error):
    fake.script_send(fail(error))

    with pytest.raises(MuseRejected) as caught:
        await client.send("hi", "chat-1")

    assert caught.value.status is None


@pytest.mark.parametrize(
    "body",
    [
        # send_and_wait's timeout says "unknown" outright, whatever the error text
        {"ok": False, "sent": "unknown", "error": "the message was not sent"},
        {"ok": False, "error": "TimeoutError: "},
        {"ok": False, "error": "RuntimeError: something new"},
        {"ok": False},
        {"ok": False, "status": 302},
        {"ok": False, "status": "500"},
        {"ok": False, "status": True},
        {"response": {"message_id": "m-1"}},
        {"ok": "yes", "response": {"message_id": "m-1"}},
    ],
)
async def test_unrecognised_failure_is_unknown(fake, client, body):
    fake.script_send(Reply(body))

    with pytest.raises(MuseSendUnknown):
        await client.send("hi", "chat-1")


# --- send: no usable reply after the request went -> unknown ------------------------------


async def test_no_reply_within_the_ack_timeout_is_unknown(fake):
    fake.script_send(NoReply())
    client = MuseClient(fake.path, ack_timeout_s=0.05)

    with pytest.raises(MuseSendUnknown):
        await client.send("hi", "chat-1")

    assert len(fake.sent) == 1


async def test_connection_closed_without_a_reply_is_unknown(fake, client):
    fake.script_send(Hangup())

    with pytest.raises(MuseSendUnknown):
        await client.send("hi", "chat-1")


@pytest.mark.parametrize("data", [b"not json\n", b"[1, 2]\n", b'{"ok": true', b"\xff\xfe\n"])
async def test_malformed_reply_is_unknown(fake, client, data):
    fake.script_send(Raw(data))

    with pytest.raises(MuseSendUnknown):
        await client.send("hi", "chat-1")


# --- send: images -------------------------------------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4


async def test_image_is_sent_base64_encoded_with_its_type_and_name(fake, client):
    image = ImagePayload("image/png", PNG, "cat.png")

    result = await client.send("look", "chat-1", image=image)

    [request] = fake.sent
    assert request["message"] == "look"
    assert request["image"] == {
        "mime_type": "image/png",
        "data_base64": base64.b64encode(PNG).decode("ascii"),
        "filename": "cat.png",
    }
    assert result.message_id == "fake-msg-1"


async def test_image_without_a_name_sends_an_empty_filename(fake, client):
    await client.send("look", image=ImagePayload("image/jpeg", b"\xff\xd8\xff"))

    assert fake.sent[0]["image"]["filename"] == ""


async def test_image_the_service_refuses_is_rejected(fake, client):
    with pytest.raises(MuseRejected, match="JPEG, PNG"):
        await client.send("look", image=ImagePayload("image/bmp", b"BM"))


async def test_request_over_the_service_limit_is_rejected(fake, client):
    big = ImagePayload("image/png", bytes(3 * 1024 * 1024 + 1))  # base64: over 4 MiB

    with pytest.raises(MuseRejected, match="over 4 MiB"):
        await client.send("look", image=big)


async def test_connection_lost_before_the_request_is_written_is_not_sent(fake, client, monkeypatch):
    # Kernel socket buffers can hold megabytes, so a closing peer rarely fails a
    # write in a test; drop the client's own connection right after connecting.
    real_open = asyncio.open_unix_connection

    async def open_then_lose(*args, **kwargs):
        reader, writer = await real_open(*args, **kwargs)
        writer.transport.abort()
        return reader, writer

    monkeypatch.setattr(asyncio, "open_unix_connection", open_then_lose)

    with pytest.raises(MuseNotSent):
        await client.send("look", "chat-1")

    assert fake.sent == []


async def test_server_closing_unread_is_unknown(fake, client):
    # The client cannot tell this from a service that read the request and died.
    fake.reset_next_connection()

    with pytest.raises(MuseSendUnknown):
        await client.send("hi", "chat-1")


# --- send: logging ------------------------------------------------------------------------


async def test_message_body_is_not_logged_at_info_or_above(fake, client, caplog):
    secret = "the body of a private message"
    caplog.set_level(logging.DEBUG, logger="muse_discord_bridge")
    await client.send(secret, "chat-1")
    fake.script_send(fail("not connected to the Muse"))
    with pytest.raises(MuseNotSent):
        await client.send(secret, "chat-1")

    loud = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert loud, "sends should be logged"
    for record in loud:
        assert secret not in record.getMessage()
        assert all(secret not in str(value) for value in vars(record).values())
    sent = next(r for r in loud if getattr(r, "muse_message_id", None) == "fake-msg-1")
    assert sent.session_id == "chat-1"
    assert sent.length == len(secret)
