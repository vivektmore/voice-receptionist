"""A scripted stand-in for the Voice Live session, for tests that must not touch the network.

It also models the one rule of the service that the call depends on: one response runs at a
time, and a request for another while one runs is rejected. A test can read `conflicts`:
- a scripted `ResponseStarted` starts a response (the service's own, from turn detection);
- the first `FunctionCall` of a run of calls, an `AgentTranscript` or a `ResponseDone` ends
  the running response (all come at its end), and a `SpeechStarted` cancels it (barge-in);
- `send_function_result(..., respond=True)` starts a model response once every call of the
  last run is answered, as the adapter does; `say()` cancels a running response first.
"""

from collections.abc import AsyncIterator, Iterable
from typing import Any

from receptionist.voice_session import (
    AgentTranscript,
    FunctionCall,
    ResponseDone,
    ResponseStarted,
    SpeechStarted,
    VoiceEvent,
)

MODEL_RESPONSE = "(model response)"


class FakeVoiceSession:
    """Replays a fixed list of events and records everything sent to it."""

    def __init__(self, script: Iterable[VoiceEvent]) -> None:
        self.script: list[VoiceEvent] = list(script)
        self.audio_sent: list[bytes] = []
        self.function_results: list[tuple[str, dict[str, Any]]] = []
        self.responded: list[bool] = []  # the `respond` flag of each result, in order
        self.said: list[str] = []
        # Each response we asked for: MODEL_RESPONSE or the text said.
        self.responses: list[str] = []
        self.conflicts: list[str] = []  # responses asked for while another was running
        self.cancels = 0
        self.response_active = False
        self.closed = False
        self._pending: set[str] = set()
        self._seen_calls: set[str] = set()

    async def send_audio(self, pcm16: bytes) -> None:
        self.audio_sent.append(pcm16)

    async def events(self) -> AsyncIterator[VoiceEvent]:
        for index, event in enumerate(self.script):
            if self.closed:
                return
            self.deliver(index)
            yield event

    def deliver(self, index: int) -> None:
        """Note what the script's event `index` means for the running response; subclasses
        that replay the script their own way call this just before yielding the event."""
        match self.script[index]:
            case FunctionCall(call_id=call_id) if call_id not in self._seen_calls:
                for later in self.script[index:]:
                    if not isinstance(later, FunctionCall):
                        break
                    self._seen_calls.add(later.call_id)
                    self._pending.add(later.call_id)
                self.response_active = False
            case ResponseStarted():
                self.response_active = True
            case AgentTranscript() | ResponseDone() | SpeechStarted():
                self.response_active = False
            case _:
                pass

    async def send_function_result(
        self, call_id: str, output: dict[str, Any], *, respond: bool = True
    ) -> None:
        self.function_results.append((call_id, output))
        self.responded.append(respond)
        self._pending.discard(call_id)
        if respond and not self._pending:
            self._start(MODEL_RESPONSE)

    async def say(self, text: str) -> None:
        if self.response_active:
            self.cancels += 1
            self.response_active = False
        self.said.append(text)
        self._start(text)

    async def close(self) -> None:
        self.closed = True

    def _start(self, response: str) -> None:
        if self.response_active:
            self.conflicts.append(response)
        self.response_active = True
        self.responses.append(response)
