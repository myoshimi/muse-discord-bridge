"""Renaming threads to the name Muse gave their side chat (#76): ThreadTitleSync alone.

The clock and ``sleep`` are a ManualClock, so the minimum interval between renames is
crossed without waiting. Discord is the FakeDiscordPort, the store a real in-memory Store.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from muse_discord_bridge.bridge import DiscordError
from muse_discord_bridge.store import Store, text_sha256
from muse_discord_bridge.thread_title import ThreadTitleSync
from tests.fakes.fake_port import FakeDiscordPort
from tests.fakes.manual_clock import ManualClock, settle

THREAD_ID = 1000
OTHER_THREAD_ID = 2000
INTERVAL_S = 600.0
TITLE = "旅行の計画"


@pytest.fixture
def store() -> Iterator[Store]:
    with Store(":memory:") as s:
        yield s


@pytest.fixture
def port() -> FakeDiscordPort:
    return FakeDiscordPort()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


class Threads:
    """What the bridge knows of each thread: its title as last seen, or None when it must
    not be renamed (archived, deleted, unknown)."""

    def __init__(self) -> None:
        self.titles: dict[int, str | None] = {THREAD_ID: "最初の質問", OTHER_THREAD_ID: "別の質問"}

    def __call__(self, thread_id: int) -> str | None:
        return self.titles.get(thread_id)


@pytest.fixture
def threads() -> Threads:
    return Threads()


@pytest.fixture
async def sync(port, store, clock, threads) -> AsyncIterator[ThreadTitleSync]:
    s = make_sync(port, store, clock, threads)
    yield s
    await s.close()


def make_sync(port: Any, store: Store, clock: ManualClock, threads: Threads, **kwargs: Any):
    kwargs.setdefault("interval_s", INTERVAL_S)
    kwargs.setdefault("timeout_s", 0.05)
    return ThreadTitleSync(
        port, store, thread_title=threads, clock=clock, sleep=clock.sleep, **kwargs
    )


async def test_a_new_title_renames_the_thread_at_once_and_is_recorded(sync, port, store):
    sync.offer(THREAD_ID, TITLE)

    assert await port.wait_renames(1) == [(THREAD_ID, TITLE)]
    await settle()
    assert store.applied_thread_title_sha256(THREAD_ID) == text_sha256(TITLE)


async def test_the_same_title_again_does_not_rename_again(sync, port, clock):
    sync.offer(THREAD_ID, TITLE)
    await port.wait_renames(1)
    for _ in range(5):  # every message updates the side chat, title unchanged
        sync.offer(THREAD_ID, TITLE)
        await clock.advance(INTERVAL_S)

    assert port.rename_attempts == 1


async def test_a_restart_does_not_rename_to_the_title_applied_before(port, store, clock, threads):
    first = make_sync(port, store, clock, threads)
    first.offer(THREAD_ID, TITLE)
    await port.wait_renames(1)
    await settle()
    await first.close()

    second = make_sync(port, store, clock, threads)
    second.offer(THREAD_ID, TITLE)
    await settle()
    await second.close()

    assert port.rename_attempts == 1


async def test_renames_of_a_thread_are_spaced_and_only_the_newest_title_is_applied(
    sync, port, clock
):
    sync.offer(THREAD_ID, "一つ目")
    await port.wait_renames(1)
    sync.offer(THREAD_ID, "二つ目")
    sync.offer(THREAD_ID, "三つ目")
    await clock.advance(INTERVAL_S - 1)
    assert port.renames == [(THREAD_ID, "一つ目")]  # not before the interval is over

    sync.offer(THREAD_ID, "四つ目")
    await clock.advance(1)

    assert port.renames == [(THREAD_ID, "一つ目"), (THREAD_ID, "四つ目")]
    await clock.advance(INTERVAL_S)
    assert port.rename_attempts == 2


async def test_threads_are_spaced_apart_from_each_other_not_together(sync, port):
    sync.offer(THREAD_ID, "一つ目")
    sync.offer(OTHER_THREAD_ID, "二つ目")

    renames = await port.wait_renames(2)
    assert sorted(renames) == [(THREAD_ID, "一つ目"), (OTHER_THREAD_ID, "二つ目")]


async def test_a_title_changed_back_before_its_turn_renames_nothing(sync, port, clock):
    sync.offer(THREAD_ID, TITLE)
    await port.wait_renames(1)
    sync.offer(THREAD_ID, "別の名前")
    sync.offer(THREAD_ID, TITLE)
    await clock.advance(INTERVAL_S)

    assert port.rename_attempts == 1


async def test_a_first_title_that_is_already_the_threads_is_only_recorded(
    sync, port, store, threads
):
    threads.titles[THREAD_ID] = TITLE
    sync.offer(THREAD_ID, TITLE)
    await settle()

    assert port.rename_attempts == 0
    assert store.applied_thread_title_sha256(THREAD_ID) == text_sha256(TITLE)


async def test_a_closed_thread_is_not_renamed_until_a_later_offer_finds_it_open(
    sync, port, store, threads, clock
):
    threads.titles[THREAD_ID] = None  # archived, or deleted
    sync.offer(THREAD_ID, TITLE)
    await clock.advance(INTERVAL_S)
    assert port.rename_attempts == 0
    assert store.applied_thread_title_sha256(THREAD_ID) is None

    threads.titles[THREAD_ID] = "最初の質問"  # unarchived; the next message updates the chat
    sync.offer(THREAD_ID, TITLE)

    assert await port.wait_renames(1) == [(THREAD_ID, TITLE)]


async def test_a_passing_failure_warns_once_and_is_tried_again_after_the_interval(
    sync, port, store, clock, caplog
):
    port.script_rename(DiscordError("discord answered HTTP 503", permanent=False))
    with caplog.at_level(logging.INFO):
        sync.offer(THREAD_ID, TITLE)
        await port.wait_rename_attempts(1)
        await settle()
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert warnings[0].thread_id == THREAD_ID
        assert store.applied_thread_title_sha256(THREAD_ID) is None

        await clock.advance(INTERVAL_S)

    assert await port.wait_renames(1) == [(THREAD_ID, TITLE)]
    assert all(TITLE not in r.getMessage() and TITLE not in str(r.__dict__) for r in caplog.records)


async def test_passing_failures_are_given_up_after_the_last_attempt(sync, port, clock, caplog):
    port.script_rename(*(DiscordError("503", permanent=False) for _ in range(3)))
    with caplog.at_level(logging.WARNING):
        sync.offer(THREAD_ID, TITLE)
        for _ in range(4):
            await clock.advance(INTERVAL_S)

    assert port.rename_attempts == 3
    assert port.renames == []
    assert len(caplog.records) == 3

    sync.offer(THREAD_ID, TITLE)  # the next update of the side chat tries again
    assert await port.wait_renames(1) == [(THREAD_ID, TITLE)]


async def test_a_refused_rename_is_not_tried_again_until_the_next_offer(sync, port, clock, caplog):
    port.script_rename(DiscordError("discord answered HTTP 403 (Forbidden)", permanent=True))
    with caplog.at_level(logging.WARNING):
        sync.offer(THREAD_ID, TITLE)
        await port.wait_rename_attempts(1)
        await clock.advance(INTERVAL_S * 3)
    assert port.rename_attempts == 1
    assert len(caplog.records) == 1

    sync.offer(THREAD_ID, TITLE)
    await clock.advance(INTERVAL_S)

    assert await port.wait_renames(1) == [(THREAD_ID, TITLE)]


async def test_a_rename_held_back_too_long_is_given_up_and_tried_again_later(
    port, store, clock, threads, caplog
):
    # discord.py waits out a 429 itself, for minutes on a channel rename.
    calls: list[str] = []

    async def stuck(thread_id: int, name: str) -> None:
        calls.append(name)
        if len(calls) == 1:
            await asyncio.Event().wait()
        port.renames.append((thread_id, name))

    port.rename_thread = stuck
    sync = make_sync(port, store, clock, threads, timeout_s=0.02)
    try:
        with caplog.at_level(logging.WARNING):
            sync.offer(THREAD_ID, TITLE)
            async with asyncio.timeout(2):
                while not caplog.records:  # noqa: ASYNC110 - the timeout is real time
                    await asyncio.sleep(0.005)
        assert "rate limit" in caplog.records[0].getMessage()

        sync.offer(THREAD_ID, "別の名前")  # not wedged: the newer title waits its turn
        await clock.advance(INTERVAL_S)
        assert port.renames == [(THREAD_ID, "別の名前")]
    finally:
        await sync.close()


async def test_an_unexpected_error_is_logged_and_does_not_stop_later_renames(
    sync, port, clock, caplog
):
    port.script_rename(RuntimeError("a bug"))
    with caplog.at_level(logging.WARNING):
        sync.offer(THREAD_ID, TITLE)
        await port.wait_rename_attempts(1)
        await settle()
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1

    sync.offer(OTHER_THREAD_ID, TITLE)
    assert await port.wait_renames(1) == [(OTHER_THREAD_ID, TITLE)]


async def test_close_cancels_waiting_renames_and_ignores_later_offers(sync, port, clock):
    sync.offer(THREAD_ID, "一つ目")
    await port.wait_renames(1)
    sync.offer(THREAD_ID, "二つ目")  # waits for the interval
    await settle()

    await sync.close()
    sync.offer(OTHER_THREAD_ID, "三つ目")
    await clock.advance(INTERVAL_S)

    assert port.renames == [(THREAD_ID, "一つ目")]


async def test_expired_intervals_are_forgotten_without_losing_the_last_title(sync, clock, port):
    sync.offer(THREAD_ID, TITLE)
    await port.wait_renames(1)
    await clock.advance(INTERVAL_S - 1)
    sync.prune()
    assert THREAD_ID in sync._not_before
    await clock.advance(1)
    sync.prune()
    assert not sync._not_before
    sync.offer(THREAD_ID, TITLE)
    await settle()
    assert port.rename_attempts == 1


async def test_close_waits_for_a_rename_already_sent_and_discards_the_next_one(sync, port, store):
    started = asyncio.Event()
    release = asyncio.Event()

    async def editing(thread_id, name):
        started.set()
        await release.wait()
        port.renames.append((thread_id, name))

    port.rename_thread = editing
    sync.offer(THREAD_ID, TITLE)
    await asyncio.wait_for(started.wait(), 1)
    sync.offer(THREAD_ID, "次の名前")
    closing = asyncio.create_task(sync.close())
    await settle()
    assert not closing.done()
    release.set()
    await asyncio.wait_for(closing, 1)
    assert port.renames == [(THREAD_ID, TITLE)]
    assert store.applied_thread_title_sha256(THREAD_ID) == text_sha256(TITLE)


async def test_a_timeout_during_shutdown_does_not_promise_a_retry(sync, port, caplog):
    started = asyncio.Event()
    release = asyncio.Event()

    async def timeout(thread_id, name):
        started.set()
        await release.wait()
        raise TimeoutError

    port.rename_thread = timeout
    sync.offer(THREAD_ID, TITLE)
    await asyncio.wait_for(started.wait(), 1)
    workers = sync.begin_close()
    release.set()
    await asyncio.gather(*workers)
    assert "not retried during shutdown" in caplog.text
    assert not sync._pending
