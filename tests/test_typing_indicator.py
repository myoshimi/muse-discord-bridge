"""Showing "typing…" while Muse works: reading the status events, and the re-trigger loop."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from muse_discord_bridge.bridge import DiscordError
from muse_discord_bridge.typing_indicator import BUSY, IDLE, TypingIndicator, muse_activity
from tests.fakes.fake_port import FakeDiscordPort
from tests.fakes.manual_clock import ManualClock, settle

SESSION = "side-chat-1"
OTHER_SESSION = "side-chat-2"
THREAD_ID = 1000
OTHER_THREAD_ID = 2000


def status(name: str, session_id: str | None = SESSION, **payload: Any) -> dict[str, Any]:
    event: dict[str, Any] = {"type": "event", "event": name, "payload": dict(payload)}
    if session_id is not None:
        event["session_id"] = session_id
        event["payload"]["session_id"] = session_id
    return event


# --- reading the events ---------------------------------------------------------------------


@pytest.mark.parametrize("code", ["working", "thinking", "researching", "responding", "new-code"])
def test_an_agent_status_with_a_busy_activity_means_muse_is_working(code):
    assert muse_activity(status("agent.status", activity_code=code), SESSION) == BUSY


@pytest.mark.parametrize("code", ["idle", "online", "", "completed", "failed"])
def test_an_agent_status_that_is_idle_or_terminal_means_muse_stopped(code):
    assert muse_activity(status("agent.status", activity_code=code), SESSION) == IDLE


@pytest.mark.parametrize("value", ["running", "queued", "in_progress"])
def test_a_task_status_still_running_means_muse_is_working(value):
    assert muse_activity(status("task.status", status=value), SESSION) == BUSY


@pytest.mark.parametrize(
    "value", ["completed", "failed", "errored", "cancelled", "canceled", "idle"]
)
def test_a_terminal_task_status_means_muse_stopped(value):
    assert muse_activity(status("task.status", status=value), SESSION) == IDLE


@pytest.mark.parametrize("name", ["delta.message_start", "delta.text_append"])
def test_a_reply_being_streamed_means_muse_is_working(name):
    assert muse_activity(status(name, message_id="m-1", role="assistant"), SESSION) == BUSY


@pytest.mark.parametrize(
    "event",
    [
        status("message.user", message_id="u-1", role="user"),
        status("delta.message_start", message_id="u-1", role="user"),
        status("message.assistant", message_id="m-1", display_text="x"),
        status("agent.status"),  # neither an activity code nor a status
        status("task.status", status=3),
        status("agent.status", "other-chat", activity_code="working"),
        status("agent.status", None, activity_code="working") | {"session_id": ["bad"]},
        {"type": "chat_event", "event": "agent.status", "payload": {"activity_code": "working"}},
        {"type": "event", "event": "agent.status", "payload": "working"},
        "not a dict",
    ],
)
def test_other_events_say_nothing_about_muse_working(event):
    assert muse_activity(event, SESSION) is None


def test_a_status_that_names_no_chat_counts_as_this_one():
    assert muse_activity(status("agent.status", None, activity_code="working"), SESSION) == BUSY


# --- triggering the indicator -------------------------------------------------------------

WORKING = status("agent.status", activity_code="working")
DONE = status("task.status", status="completed")


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def port() -> FakeDiscordPort:
    return FakeDiscordPort()


@pytest.fixture
async def indicator(port, clock):
    typing = TypingIndicator(
        port, refresh_s=8.0, idle_after_s=120.0, clock=clock, sleep=clock.sleep
    )
    # Both side chats were just sent a post, so Muse working on them is expected.
    typing.expect(SESSION)
    typing.expect(OTHER_SESSION)
    yield typing
    await typing.close()


async def test_muse_starting_to_work_shows_typing_in_its_thread(port, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)

    assert await port.wait_typings(1) == [THREAD_ID]


async def test_typing_is_triggered_again_before_discord_lets_it_lapse(port, clock, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()

    await clock.advance(7.9)
    assert port.typings == [THREAD_ID]
    await clock.advance(0.1)
    assert port.typings == [THREAD_ID, THREAD_ID]
    await clock.advance(8.0)
    assert len(port.typings) == 3


async def test_more_busy_events_do_not_trigger_typing_more_often(port, clock, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()
    for name in ("delta.message_start", "delta.text_append", "delta.text_append"):
        indicator.observe(THREAD_ID, SESSION, status(name, message_id="m-1"))
        await clock.advance(1.0)

    assert port.typings == [THREAD_ID]


async def test_a_terminal_status_stops_typing(port, clock, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()

    indicator.observe(THREAD_ID, SESSION, DONE)
    await clock.advance(60.0)

    assert port.typings == [THREAD_ID]


async def test_stop_ends_typing_and_a_later_busy_event_starts_it_again(port, clock, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()

    indicator.stop(SESSION)
    await clock.advance(60.0)
    assert port.typings == [THREAD_ID]

    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()
    assert port.typings == [THREAD_ID, THREAD_ID]


async def test_typing_stops_when_muse_goes_quiet_without_an_end(port, clock, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()

    for _ in range(20):
        await clock.advance(8.0)

    # Triggered at 0, 8, ..., 112 s; nothing at or after the 120 s cap.
    assert len(port.typings) == 15
    assert clock.sleeping == 0


async def test_new_activity_pushes_the_quiet_cap_back(port, clock, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()
    await clock.advance(100.0)
    indicator.observe(THREAD_ID, SESSION, status("delta.text_append", message_id="m-1"))

    await clock.advance(100.0)

    assert clock.sleeping == 1  # still working: 100 s since the last activity
    await clock.advance(20.0)
    assert clock.sleeping == 0


async def test_each_side_chat_types_in_its_own_thread(port, clock, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)
    indicator.observe(
        OTHER_THREAD_ID,
        OTHER_SESSION,
        status("agent.status", OTHER_SESSION, activity_code="thinking"),
    )
    await settle()
    indicator.observe(THREAD_ID, SESSION, DONE)

    await clock.advance(8.0)

    assert port.typings == [THREAD_ID, OTHER_THREAD_ID, OTHER_THREAD_ID]


async def test_a_failed_trigger_is_logged_at_debug_and_tried_at_the_next_refresh(
    port, clock, indicator, caplog
):
    caplog.set_level(logging.DEBUG, logger="muse_discord_bridge")
    port.script_typing(
        DiscordError("discord answered HTTP 503", permanent=False), RuntimeError("x")
    )
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()

    await clock.advance(8.0)
    await clock.advance(8.0)

    assert port.typings == [THREAD_ID] * 3
    failures = [r for r in caplog.records if r.getMessage() == "could not show typing"]
    assert [r.levelno for r in failures] == [logging.DEBUG, logging.DEBUG]
    assert failures[0].thread_id == THREAD_ID and failures[0].session_id == SESSION
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_permanent_failure_stops_typing_until_muse_starts_again(port, clock, indicator):
    port.script_typing(DiscordError("discord answered HTTP 403", permanent=True))
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()

    await clock.advance(60.0)
    # More statuses of the same piece of work do not ask Discord again.
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()
    assert port.typings == [THREAD_ID]

    indicator.observe(THREAD_ID, SESSION, DONE)
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await settle()
    assert port.typings == [THREAD_ID, THREAD_ID]


async def test_a_trigger_stuck_in_discord_is_cancelled_by_stop(port, clock, indicator):
    started = asyncio.Event()

    async def stuck(thread_id: int) -> None:
        started.set()
        await asyncio.Event().wait()

    port.typing = stuck  # type: ignore[method-assign]
    indicator.observe(THREAD_ID, SESSION, WORKING)
    async with asyncio.timeout(2.0):
        await started.wait()

    indicator.stop(SESSION)
    await settle()

    assert not indicator.active


async def test_close_stops_every_thread_and_later_events_are_ignored(port, clock, indicator):
    indicator.observe(THREAD_ID, SESSION, WORKING)
    indicator.observe(
        OTHER_THREAD_ID,
        OTHER_SESSION,
        status("agent.status", OTHER_SESSION, activity_code="working"),
    )
    await settle()

    await indicator.close()
    indicator.observe(THREAD_ID, SESSION, WORKING)
    await clock.advance(60.0)

    assert sorted(port.typings) == [THREAD_ID, OTHER_THREAD_ID]
    assert not indicator.active
    assert clock.sleeping == 0


# --- only for work the bridge gave Muse ----------------------------------------------------

QUIET_SESSION = "side-chat-3"
QUIET_WORKING = status("agent.status", QUIET_SESSION, activity_code="working")


async def test_a_side_chat_nothing_was_sent_to_does_not_start_typing(port, indicator):
    # Such as an old status replayed when a subscription opens at startup.
    indicator.observe(THREAD_ID, QUIET_SESSION, QUIET_WORKING)
    await settle()

    assert port.typings == []
    assert not indicator.active


async def test_typing_starts_only_within_five_minutes_of_a_send(port, clock, indicator):
    indicator.expect(QUIET_SESSION)
    await clock.advance(300.5)

    indicator.observe(THREAD_ID, QUIET_SESSION, QUIET_WORKING)
    await settle()
    assert port.typings == []

    indicator.expect(QUIET_SESSION)
    indicator.observe(THREAD_ID, QUIET_SESSION, QUIET_WORKING)
    await settle()
    assert port.typings == [THREAD_ID]


async def test_a_final_reply_stops_typing_and_lets_muse_start_again_for_a_while(
    port, clock, indicator
):
    indicator.expect(QUIET_SESSION)
    indicator.observe(THREAD_ID, QUIET_SESSION, QUIET_WORKING)
    await settle()
    await clock.advance(290.0)
    indicator.observe(THREAD_ID, QUIET_SESSION, status("delta.text_append", QUIET_SESSION))

    indicator.replied(QUIET_SESSION)
    assert not indicator.active
    await clock.advance(200.0)  # 490 s after the send, 200 s after the reply
    typed = len(port.typings)
    indicator.observe(THREAD_ID, QUIET_SESSION, QUIET_WORKING)
    await settle()

    assert len(port.typings) == typed + 1


async def test_typing_already_shown_outlives_the_start_window(port, clock, indicator):
    indicator.expect(QUIET_SESSION)
    indicator.observe(THREAD_ID, QUIET_SESSION, QUIET_WORKING)
    await settle()

    for _ in range(4):
        await clock.advance(100.0)
        indicator.observe(THREAD_ID, QUIET_SESSION, QUIET_WORKING)

    assert indicator.active == {QUIET_SESSION}
