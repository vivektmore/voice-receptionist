"""A recording store in memory, standing in for Blob Storage."""

import threading
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field

import anyio

from receptionist.recordings import StoredRecording


@dataclass
class FakeRecordingStore:
    """`gate`, when set, holds every copy until it is set; `copying` is set as a copy starts
    (a thread event, so a test's own thread can wait on it)."""

    files: dict[str, bytes] = field(default_factory=dict)
    fail_with: Exception | None = None
    gate: anyio.Event | None = None
    copying: threading.Event = field(default_factory=threading.Event)
    closed: bool = False

    async def put(self, key: str, chunks: AsyncIterable[bytes]) -> None:
        self.copying.set()
        data = b"".join([chunk async for chunk in chunks])
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_with is not None:
            raise self.fail_with
        self.files[key] = data

    async def open(self, key: str) -> StoredRecording | None:
        if key not in self.files:
            return None
        data = self.files[key]
        return StoredRecording(size=len(data), chunks=self._chunks(data))

    @staticmethod
    async def _chunks(data: bytes) -> AsyncIterator[bytes]:
        for start in range(0, len(data), 4):
            yield data[start : start + 4]

    async def aclose(self) -> None:
        self.closed = True
