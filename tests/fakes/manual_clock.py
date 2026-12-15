"""A clock that moves only when the test says so, with a matching ``sleep``.

clock = ManualClock()
indicator = TypingIndicator(port, clock=clock, sleep=clock.sleep)
await clock.advance(8.0)   # wakes every sleep that is due, then lets them run
"""

from __future__ import annotations

import asyncio


class ManualClock:
    def __init__(self) -> None:
        self.now = 0.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def __call__(self) -> float:
        return self.now

    @property
    def sleeping(self) -> int:
        """How many sleeps are waiting."""
        return sum(1 for _, future in self._sleepers if not future.done())

    async def sleep(self, seconds: float) -> None:
        future = asyncio.get_running_loop().create_future()
        entry = (self.now + seconds, future)
        self._sleepers.append(entry)
        try:
            await future
        finally:
            self._sleepers.remove(entry)

    async def advance(self, seconds: float) -> None:
        self.now += seconds
        for deadline, future in list(self._sleepers):
            if deadline <= self.now and not future.done():
                future.set_result(None)
        await settle()


async def settle(rounds: int = 20) -> None:
    """Let ready tasks run until they block again (no real time passes)."""
    for _ in range(rounds):
        await asyncio.sleep(0)
