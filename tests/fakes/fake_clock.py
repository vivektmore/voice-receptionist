"""A clock that only moves when a test moves it, so time limits are tested without sleeping."""

from datetime import UTC, datetime, timedelta

import anyio
import anyio.lowlevel

START = datetime(2027, 1, 4, 14, 0, tzinfo=UTC)


class FakeClock:
    """`now()`, `monotonic()` and `sleep()` that follow `advance()` instead of real time."""

    def __init__(self, start: datetime = START) -> None:
        self._start = start
        self._elapsed = 0.0
        self._moved = anyio.Event()

    def now(self) -> datetime:
        return self._start + timedelta(seconds=self._elapsed)

    def monotonic(self) -> float:
        return self._elapsed

    async def sleep(self, seconds: float) -> None:
        wake_at = self._elapsed + seconds
        await anyio.lowlevel.checkpoint()
        while self._elapsed < wake_at:
            await self._moved.wait()

    def jump(self, seconds: float) -> None:
        """Move time on at once, waking nobody: time that passes inside a single step."""
        self._elapsed += seconds

    async def advance(self, seconds: float) -> None:
        """Let every task settle, move time on, and let every task that can run now run until
        it blocks again."""
        await anyio.wait_all_tasks_blocked()
        self._elapsed += seconds
        moved, self._moved = self._moved, anyio.Event()
        moved.set()
        await anyio.wait_all_tasks_blocked()
