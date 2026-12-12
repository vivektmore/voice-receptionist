"""A recording store in memory, standing in for Blob Storage."""

from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field


@dataclass
class FakeRecordingStore:
    files: dict[str, bytes] = field(default_factory=dict)
    fail_with: Exception | None = None
    closed: bool = False

    async def put(self, key: str, chunks: AsyncIterable[bytes]) -> None:
        data = b"".join([chunk async for chunk in chunks])
        if self.fail_with is not None:
            raise self.fail_with
        self.files[key] = data

    async def open(self, key: str) -> AsyncIterator[bytes] | None:
        if key not in self.files:
            return None
        return self._chunks(self.files[key])

    @staticmethod
    async def _chunks(data: bytes) -> AsyncIterator[bytes]:
        for start in range(0, len(data), 4):
            yield data[start : start + 4]

    async def aclose(self) -> None:
        self.closed = True
