"""The media WebSocket of one call, bridged to a `CallOrchestrator`.

ACS streams the caller's audio as JSON `AudioData` messages (PCM16, 24 kHz, mono, 20 ms
each). Silent frames are passed on too, as 20 ms of zeros when they carry no audio, so the
voice service's turn detection hears the silence that ends a turn; metadata and every other
message are skipped. Agent audio goes back the same way, and when the caller speaks over the
agent a `StopAudio` message drops what the call line still holds. When the orchestrator is
done, the call is hung up once the agent's last words have had time to play, unless the
caller already left or the front desk has the call.

The page that placed a browser call can follow its transcript live: `TranscriptFeeds` hands
each finished line to the page's feed, keyed by the caller's ACS identity.
"""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from starlette.websockets import WebSocket, WebSocketState

from receptionist.acs import STOP_AUDIO_MESSAGE, caller_audio, outbound_audio_message
from receptionist.call import (
    PCM16_BYTES_PER_SECOND,
    CallOrchestrator,
    CallRecord,
    Clock,
    HandoffSink,
)
from receptionist.voice_session import AgentTranscript, UserTranscript, VoiceEvent, VoiceSession

logger = logging.getLogger(__name__)

# After the agent's last audio should have played, wait this much longer before hanging up:
# the call line buffers a little audio of its own.
HANG_UP_GRACE_SECONDS = 0.25
CALLER_AUDIO_BUFFER = 256  # 20 ms messages: about five seconds
TRANSCRIPT_BUFFER = 100


# --- Live transcript ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TranscriptLine:
    speaker: Literal["caller", "agent"]
    text: str


class TranscriptFeeds:
    """One live feed per open call page, keyed by the caller's ACS identity. Lines for a
    page that is not listening are dropped; nothing is kept once a call ends."""

    def __init__(self) -> None:
        self._feeds: dict[str, MemoryObjectSendStream[TranscriptLine]] = {}

    @asynccontextmanager
    async def subscribe(self, key: str) -> AsyncIterator[MemoryObjectReceiveStream[TranscriptLine]]:
        """Lines for `key` until its call ends. A newer subscriber replaces an older one."""
        send, receive = anyio.create_memory_object_stream[TranscriptLine](TRANSCRIPT_BUFFER)
        previous = self._feeds.pop(key, None)
        if previous is not None:
            previous.close()
        self._feeds[key] = send
        try:
            with receive:
                yield receive
        finally:
            if self._feeds.get(key) is send:
                del self._feeds[key]
            send.close()

    def listening(self, key: str) -> bool:
        return key in self._feeds

    def publish(self, key: str, line: TranscriptLine) -> None:
        send = self._feeds.get(key)
        if send is None:
            return
        try:
            send.send_nowait(line)
        except (anyio.WouldBlock, anyio.BrokenResourceError, anyio.ClosedResourceError):
            logger.debug("A transcript line was dropped: the page is not keeping up")

    def end(self, key: str) -> None:
        send = self._feeds.pop(key, None)
        if send is not None:
            send.close()


class TranscriptTap:
    """A `VoiceSession` that hands each finished transcript line to `publish` on its way
    through, and otherwise passes everything on unchanged."""

    def __init__(self, session: VoiceSession, publish: Callable[[TranscriptLine], None]) -> None:
        self._session = session
        self._publish = publish

    async def send_audio(self, pcm16: bytes) -> None:
        await self._session.send_audio(pcm16)

    async def events(self) -> AsyncIterator[VoiceEvent]:
        async for event in self._session.events():
            match event:
                case UserTranscript(text=text, final=True):
                    self._publish(TranscriptLine("caller", text))
                case AgentTranscript(text=text):
                    self._publish(TranscriptLine("agent", text))
                case _:
                    pass
            yield event

    async def send_function_result(
        self, call_id: str, output: dict[str, Any], *, respond: bool = True
    ) -> None:
        await self._session.send_function_result(call_id, output, respond=respond)

    async def say(self, text: str) -> None:
        await self._session.say(text)

    async def close(self) -> None:
        await self._session.close()


# --- Playback -----------------------------------------------------------------------------


class PlaybackTracker:
    """When the agent audio sent so far ends, playing in real time from when it was sent."""

    def __init__(self) -> None:
        self._until: float | None = None

    def sent(self, byte_count: int, now: float) -> None:
        start = now if self._until is None else max(self._until, now)
        self._until = start + byte_count / PCM16_BYTES_PER_SECOND

    def stopped(self, now: float) -> None:
        self._until = now

    def remaining(self, now: float) -> float:
        return 0.0 if self._until is None else max(0.0, self._until - now)


# --- The bridge ---------------------------------------------------------------------------


class CallLine:
    """The media WebSocket as the orchestrator sees it: caller audio in, agent audio out.
    `caller_left` is set once the socket closed or ACS said the call disconnected."""

    def __init__(self, websocket: WebSocket, clock: Clock, disconnected: anyio.Event) -> None:
        self._websocket = websocket
        self._clock = clock
        self._disconnected = disconnected
        self._sending = anyio.Lock()
        self._socket_closed = False
        self.playback = PlaybackTracker()

    @property
    def caller_left(self) -> bool:
        return self._socket_closed or self._disconnected.is_set()

    async def read_caller(self, send: MemoryObjectSendStream[bytes]) -> None:
        """Forward caller audio until the socket closes or the call disconnects."""
        async with send, anyio.create_task_group() as task_group:
            task_group.start_soon(self._stop_when_disconnected, task_group.cancel_scope)
            while True:
                message = await self._websocket.receive()
                if message["type"] == "websocket.disconnect":
                    self._socket_closed = True
                    break
                text = message.get("text")
                pcm16 = caller_audio(text) if isinstance(text, str) else None
                if pcm16 is not None:
                    await send.send(pcm16)
            task_group.cancel_scope.cancel()

    async def _stop_when_disconnected(self, scope: anyio.CancelScope) -> None:
        await self._disconnected.wait()
        scope.cancel()

    async def play(self, pcm16: bytes) -> None:
        async with self._sending:
            self.playback.sent(len(pcm16), self._clock.monotonic())
            await self._send(outbound_audio_message(pcm16))

    async def stop_audio(self) -> None:
        async with self._sending:
            self.playback.stopped(self._clock.monotonic())
            await self._send(STOP_AUDIO_MESSAGE)

    async def _send(self, message: str) -> None:
        if self._socket_closed:
            return
        try:
            await self._websocket.send_text(message)
        except Exception as exc:
            # The caller hung up mid-sentence: nothing left to play to.
            logger.debug("The media socket took no more audio: %s", type(exc).__name__)
            self._socket_closed = True

    async def wait_for_playback(self) -> None:
        """Let the agent's last words play out."""
        await self._clock.sleep(
            self.playback.remaining(self._clock.monotonic()) + HANG_UP_GRACE_SECONDS
        )

    async def close(self) -> None:
        if self._websocket.client_state is WebSocketState.CONNECTED and not self._socket_closed:
            try:
                await self._websocket.close()
            except Exception as exc:
                logger.debug("Closing the media socket failed: %s", type(exc).__name__)
        self._socket_closed = True


async def run_call(
    line: CallLine, orchestrator: CallOrchestrator, on_handoff: HandoffSink
) -> CallRecord:
    """Run the orchestrator over `line` until the call ends."""
    send, receive = anyio.create_memory_object_stream[bytes](CALLER_AUDIO_BUFFER)
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(line.read_caller, send)
        with receive:
            record = await orchestrator.run(receive, line.play, on_handoff)
        task_group.cancel_scope.cancel()
    return record
