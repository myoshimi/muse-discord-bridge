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
    MuseSubscriptionError,
    SendAck,
)
from tests.fakes.fake_musegadget import (
    FakeMusegadget,
    Hangup,
    NoReply,
    Raw,
    Reply,
    SubscribeScript,
    ack,
    fail,
)


@pytest.fixture
async def fake() -> AsyncIterator[FakeMusegadget]:
    # Most tests subscribe to chats they never sent to; the realistic default is tested below.
    async with FakeMusegadget(require_existing_chat=False) as server:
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


@pytest.mark.parametrize("status", [500, 503, 599, 429])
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
        # a gateway error: the request may have been processed behind it
        {"ok": False, "status": 502},
        {"ok": False, "status": 504},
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


def shrink_send_buffer(monkeypatch, size: int = 64 * 1024) -> None:
    """Give the client's socket a small send buffer, so a stalled reader blocks its writes."""
    real_open = asyncio.open_unix_connection

    async def open_small(*args, **kwargs):
        reader, writer = await real_open(*args, **kwargs)
        writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, size)
        return reader, writer

    monkeypatch.setattr(asyncio, "open_unix_connection", open_small)


BIG_IMAGE = ImagePayload("image/png", bytes(2 * 1024 * 1024))  # ~2.7 MiB as base64


async def test_write_the_service_never_reads_times_out_as_not_sent(fake, monkeypatch):
    shrink_send_buffer(monkeypatch)
    fake.stall_next_connection()  # accepts, never reads
    client = MuseClient(fake.path, write_timeout_s=0.05, ack_timeout_s=5)

    with pytest.raises(MuseNotSent):
        await asyncio.wait_for(client.send("look", "chat-1", image=BIG_IMAGE), 2)


@pytest.mark.parametrize(
    ("unsent", "expected"),
    [(64 * 1024, MuseNotSent), (2, MuseNotSent), (1, MuseSendUnknown), (0, MuseSendUnknown)],
)
async def test_write_timeout_is_unknown_once_the_closing_brace_has_left(
    fake, monkeypatch, unsent, expected
):
    # The service's readline returns a partial line at EOF, so once the "}" has
    # left, aborting may still hand it the whole JSON request. Pin the race: the
    # write never finishes and ``unsent`` bytes are left in the client's buffer.
    real_open = asyncio.open_unix_connection

    async def open_stalled(*args, **kwargs):
        reader, writer = await real_open(*args, **kwargs)

        async def never_drains() -> None:
            await asyncio.Event().wait()

        writer.drain = never_drains
        writer.transport.get_write_buffer_size = lambda: unsent
        return reader, writer

    monkeypatch.setattr(asyncio, "open_unix_connection", open_stalled)
    fake.stall_next_connection()
    client = MuseClient(fake.path, write_timeout_s=0.05, ack_timeout_s=5)

    with pytest.raises(expected):
        await asyncio.wait_for(client.send("hi", "chat-1"), 2)


async def test_cancelling_a_stalled_send_returns_promptly(fake, monkeypatch):
    shrink_send_buffer(monkeypatch)
    fake.stall_next_connection()
    client = MuseClient(fake.path, write_timeout_s=60, ack_timeout_s=60)
    sending = asyncio.ensure_future(client.send("look", "chat-1", image=BIG_IMAGE))
    await asyncio.sleep(0.05)

    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(sending, 1)


async def test_cancelling_while_waiting_for_the_ack_returns_promptly(fake):
    fake.script_send(NoReply())
    client = MuseClient(fake.path, ack_timeout_s=60)
    sending = asyncio.ensure_future(client.send("hi", "chat-1"))
    await fake.wait_sent()

    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(sending, 1)


async def test_default_ack_timeout_outlasts_the_services_own_request_timeout():
    assert MuseClient("/nonexistent").ack_timeout_s > 60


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


# --- subscribe ----------------------------------------------------------------------------


def event(n: int, session_id: str = "chat-1", **extra) -> dict:
    return {
        "type": "event",
        "event": "message.assistant",
        "seq": n,
        "session_id": session_id,
        "payload": {"message_id": f"m-{n}", "display_text": f"reply {n}", **extra},
    }


async def test_subscribe_sends_the_request_and_yields_pushed_events(fake, client):
    async with client.subscribe("chat-1") as events:
        assert fake.requests[-1] == {"op": "subscribe_chat", "session_id": "chat-1"}
        await fake.wait_subscribed("chat-1")
        assert await fake.push_event("chat-1", event(1)) == 1
        await fake.push_event("chat-1", event(2))

        assert await anext(events) == event(1)
        assert await anext(events) == event(2)


async def test_subscribe_without_session_id_follows_the_main_chat(fake, client):
    async with client.subscribe() as events:
        assert fake.requests[-1] == {"op": "subscribe_chat"}
        await fake.wait_subscribed(None)
        await fake.push_event(None, event(1, session_id="main"))

        assert (await anext(events))["seq"] == 1


async def test_enter_returns_only_after_ready(fake, client):
    async with client.subscribe("chat-1"):
        # the fake marks a subscription open right after writing ready
        assert fake.subscriptions("chat-1")


async def test_replayed_events_come_first(fake, client):
    fake.script_subscribe("chat-1", SubscribeScript(replay=(event(1), event(2))))

    async with client.subscribe("chat-1") as events:
        await fake.wait_subscribed("chat-1")
        await fake.push_event("chat-1", event(3))
        seqs = [(await anext(events))["seq"] for _ in range(3)]

    assert seqs == [1, 2, 3]


async def test_records_that_are_not_chat_events_are_skipped(fake, client):
    async with client.subscribe("chat-1") as events:
        sub = await fake.wait_subscribed("chat-1")
        for record in (
            {"type": "ready"},
            {"type": "something_new", "x": 1},
            {"type": "chat_event", "event": "not a dict"},
            [1, 2],
        ):
            await sub._write(record)  # noqa: SLF001 - raw records for this test
        sub._writer.write(b"not json\n")  # noqa: SLF001
        await sub.push(event(7))

        assert (await anext(events))["seq"] == 7


async def test_event_of_the_largest_size_is_read(fake, client):
    big = event(1, display_text="x" * (256 * 1024 - 200))

    async with client.subscribe("chat-1") as events:
        await fake.wait_subscribed("chat-1")
        await fake.push_event("chat-1", big)

        assert await anext(events) == big


# --- subscribe: could not open ------------------------------------------------------------


async def test_error_before_ready_fails_the_enter_with_its_reason(fake, client):
    fake.script_subscribe("chat-1", SubscribeScript(fail="Muse chat subscription failed"))

    with pytest.raises(MuseSubscriptionError) as caught:
        async with client.subscribe("chat-1"):
            pytest.fail("entered a subscription that failed")

    assert caught.value.reason == "Muse chat subscription failed"


async def test_unknown_side_chat_cannot_be_subscribed_until_sent_to():
    async with FakeMusegadget() as fake:  # the default, as with the real service
        client = MuseClient(fake.path, ack_timeout_s=0.2)
        with pytest.raises(MuseSubscriptionError):
            async with client.subscribe("chat-new"):
                pass

        await client.send("first message", "chat-new")
        async with client.subscribe("chat-new"):
            pass


async def test_eof_before_ready_fails_the_enter(fake, client):
    fake.reset_next_connection()

    with pytest.raises(MuseSubscriptionError):
        async with client.subscribe("chat-1"):
            pass


async def test_no_ready_within_the_timeout_fails_the_enter(fake):
    fake.script_subscribe("chat-1", SubscribeScript(never_ready=True))
    client = MuseClient(fake.path, ready_timeout_s=0.05)

    with pytest.raises(MuseSubscriptionError, match="ready"):
        async with client.subscribe("chat-1"):
            pass


async def test_missing_socket_fails_the_enter(short_dir):
    client = MuseClient(short_dir / "absent.sock", connect_timeout_s=0.2)

    with pytest.raises(MuseSubscriptionError):
        async with client.subscribe("chat-1"):
            pass


async def test_bad_session_id_fails_the_enter_without_connecting(fake, client):
    with pytest.raises(MuseSubscriptionError):
        async with client.subscribe("not ok"):
            pass

    assert fake.connections == 0


async def test_subscription_errors_are_muse_errors():
    assert issubclass(MuseSubscriptionError, MuseError)


# --- subscribe: ending --------------------------------------------------------------------


async def test_error_record_ends_iteration_with_its_reason(fake, client):
    async with client.subscribe("chat-1") as events:
        await fake.wait_subscribed("chat-1")
        await fake.push_event("chat-1", event(1))
        await fake.end_subscriptions("chat-1", error="Muse connection ended")

        assert (await anext(events))["seq"] == 1
        with pytest.raises(MuseSubscriptionError) as caught:
            await anext(events)
        assert caught.value.reason == "Muse connection ended"
        with pytest.raises(MuseSubscriptionError):  # stays ended
            await anext(events)


async def test_eof_ends_iteration_with_an_error(fake, client):
    fake.script_subscribe("chat-1", SubscribeScript(replay=(event(1),), then_eof=True))

    async with client.subscribe("chat-1") as events:
        got = []
        with pytest.raises(MuseSubscriptionError):
            async for item in events:
                got.append(item)

    assert [e["seq"] for e in got] == [1]


async def test_scripted_error_after_replay_ends_iteration(fake, client):
    fake.script_subscribe("chat-1", SubscribeScript(replay=(event(1),), then_error="gone"))

    async with client.subscribe("chat-1") as events:
        assert (await anext(events))["seq"] == 1
        with pytest.raises(MuseSubscriptionError, match="gone"):
            await anext(events)


async def test_leaving_the_context_closes_the_connection(fake, client):
    async with client.subscribe("chat-1"):
        sub = await fake.wait_subscribed("chat-1")

    await sub.wait_closed(within_s=0.5)
    assert fake.subscriptions("chat-1") == []


async def test_leaving_the_context_ends_a_waiting_iteration_quietly(fake, client):
    async with client.subscribe("chat-1") as events:
        await fake.wait_subscribed("chat-1")
        waiting = asyncio.ensure_future(anext(events))
        await asyncio.sleep(0.01)
        assert not waiting.done()

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(waiting, 0.5)


async def test_iterating_outside_the_context_is_an_error(client):
    subscription = client.subscribe("chat-1")

    with pytest.raises(RuntimeError):
        await anext(subscription)


async def test_slow_consumer_gets_every_event_in_order(fake, client):
    count, padding = 40, "x" * (100 * 1024)  # ~4 MiB in all: more than the stream buffers

    async with client.subscribe("chat-1") as events:
        await fake.wait_subscribed("chat-1")
        pusher = asyncio.ensure_future(
            asyncio.gather(
                *[fake.push_event("chat-1", event(n, pad=padding)) for n in range(count)]
            )
        )
        seqs = []
        async for item in events:
            seqs.append(item["seq"])
            await asyncio.sleep(0)  # a consumer slower than the pusher
            if len(seqs) == count:
                break
        assert await asyncio.wait_for(pusher, 2) == [1] * count

    assert seqs == list(range(count))


async def test_leaving_while_the_service_is_still_writing_does_not_hang(fake, client):
    padding = "x" * (200 * 1024)

    async with client.subscribe("chat-1"):
        await fake.wait_subscribed("chat-1")
        pusher = asyncio.ensure_future(
            asyncio.gather(*[fake.push_event("chat-1", event(n, pad=padding)) for n in range(200)])
        )
        await asyncio.sleep(0.01)

    await asyncio.wait_for(pusher, 2)  # returns: pushes after the close just fail


# --- muse_name ----------------------------------------------------------------------------


async def test_muse_name_is_returned(fake, client):
    fake.muse_name = "Aiko"

    assert await client.muse_name() == "Aiko"
    assert fake.requests == [{"op": "muse_name"}]


@pytest.mark.parametrize("name", [None, "", "   ", 7])
async def test_muse_name_not_known_yet_is_none(fake, client, name):
    fake.script_muse_name(Reply({"ok": True, "muse_name": name}))

    assert await client.muse_name() is None


@pytest.mark.parametrize(
    "behaviour",
    [fail("not connected to the Muse"), Reply({"ok": "?"}), Raw(b"nope\n"), Hangup(), NoReply()],
)
async def test_muse_name_failure_raises_muse_error(fake, client, behaviour):
    fake.script_muse_name(behaviour)

    with pytest.raises(MuseError):
        await client.muse_name()


async def test_muse_name_without_the_service_raises_muse_error(short_dir):
    with pytest.raises(MuseError):
        await MuseClient(short_dir / "absent.sock").muse_name()


async def test_consumer_too_slow_for_the_service_gets_an_error(fake, client):
    # The service gives up on a subscriber it cannot write to within 10 s.
    fake.subscription_write_timeout_s = 0.05
    fake.socket_send_buffer = 64 * 1024
    padding = "x" * (200 * 1024)

    async with client.subscribe("chat-1") as events:
        await fake.wait_subscribed("chat-1")
        delivered = [await fake.push_event("chat-1", event(n, pad=padding)) for n in range(30)]
        assert delivered[-1] == 0  # the fake dropped the subscriber

        with pytest.raises(MuseSubscriptionError, match="subscription failed"):
            async for _ in events:
                pass


# --- subscribe: refused or not (issue #18) -------------------------------------------------
# Only the service's own refusal of a side chat (its generic error before ready, which is what
# it answers for a side chat that does not exist) is ``refused``. Any outage is not: the
# bridge gives up on a side chat only for refusals.


async def test_the_services_refusal_before_ready_is_refused(fake, client):
    fake.script_subscribe("chat-1", SubscribeScript(fail="Muse chat subscription failed"))

    with pytest.raises(MuseSubscriptionError) as caught:
        async with client.subscribe("chat-1"):
            pass

    assert caught.value.refused is True


async def test_another_error_before_ready_is_not_refused(fake, client):
    fake.script_subscribe("chat-1", SubscribeScript(fail="not connected to the Muse"))

    with pytest.raises(MuseSubscriptionError) as caught:
        async with client.subscribe("chat-1"):
            pass

    assert caught.value.refused is False


async def test_eof_before_ready_is_not_refused(fake, client):
    fake.reset_next_connection()

    with pytest.raises(MuseSubscriptionError) as caught:
        async with client.subscribe("chat-1"):
            pass

    assert caught.value.refused is False


async def test_no_ready_in_time_is_not_refused(fake):
    fake.script_subscribe("chat-1", SubscribeScript(never_ready=True))
    client = MuseClient(fake.path, ready_timeout_s=0.05)

    with pytest.raises(MuseSubscriptionError) as caught:
        async with client.subscribe("chat-1"):
            pass

    assert caught.value.refused is False


async def test_a_missing_service_is_not_refused(short_dir):
    client = MuseClient(short_dir / "absent.sock", connect_timeout_s=0.2)

    with pytest.raises(MuseSubscriptionError) as caught:
        async with client.subscribe("chat-1"):
            pass

    assert caught.value.refused is False


async def test_the_generic_error_after_ready_is_not_refused(fake, client):
    # The service also sends it when it drops a subscriber that does not read.
    async with client.subscribe("chat-1") as events:
        await fake.wait_subscribed("chat-1")
        await fake.end_subscriptions("chat-1", error="Muse chat subscription failed")
        with pytest.raises(MuseSubscriptionError) as caught:
            await anext(events)

    assert caught.value.refused is False
