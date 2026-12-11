"""A scripted stand-in for the Voice Live session, for tests that must not touch the network."""

from collections.abc import AsyncIterator, Iterable
from typing import Any

from receptionist.voice_session import VoiceEvent


class FakeVoiceSession:
    """Replays a fixed list of events and records everything sent to it."""

    def __init__(self, script: Iterable[VoiceEvent]) -> None:
        self.script: list[VoiceEvent] = list(script)
        self.audio_sent: list[bytes] = []
        self.function_results: list[tuple[str, dict[str, Any]]] = []
        self.said: list[str] = []
        self.closed = False

    async def send_audio(self, pcm16: bytes) -> None:
        self.audio_sent.append(pcm16)

    async def events(self) -> AsyncIterator[VoiceEvent]:
        for event in self.script:
            if self.closed:
                return
            yield event

    async def send_function_result(self, call_id: str, output: dict[str, Any]) -> None:
        self.function_results.append((call_id, output))

    async def say(self, text: str) -> None:
        self.said.append(text)

    async def close(self) -> None:
        self.closed = True
