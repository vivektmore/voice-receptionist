"""The voice conversation: one Voice Live session per call, behind a small protocol.

`VoiceSession` is what the call orchestrator talks to. `AzureVoiceLiveSession` implements it
over the Azure Voice Live WebSocket (through the `azure-ai-voicelive` SDK, which handles the
URL, API version and `api-key` header); the test suite has a scripted fake.

The wire format lives in pure functions, testable without a network: `build_session_update`
and the other `*_event` builders make the client events, `ServerEventParser` maps server
events to `VoiceEvent`s, and `ResponseTracker` follows whether a response is running. The
session class only moves those dicts over the connection.

The service runs one response at a time and rejects a request for another while one runs.
So `say()` first cuts off a running response, and `send_function_result(..., respond=False)`
answers a call without asking for a new response (for a call that is being handed off).

Event shapes follow the Voice Live API reference, version 2026-04-10. The API key is a
`SecretStr` until the moment it is handed to the SDK, and never appears in logs or errors.
"""

import argparse
import base64
import json
import logging
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import anyio
from azure.ai.voicelive.aio import ConnectionClosed, connect
from azure.core.credentials import AzureKeyCredential
from azure.core.exceptions import AzureError
from pydantic import BaseModel, ConfigDict, Field
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from receptionist.clinic import load_clinic
from receptionist.config import Settings, load_settings
from receptionist.log_setup import configure_logging
from receptionist.mcp_server import FunctionSpec, tool_specs
from receptionist.prompts import render_system_prompt

logger = logging.getLogger(__name__)

VOICE_LIVE_API_VERSION = "2026-04-10"
SAMPLE_RATE_HZ = 24_000  # PCM16 mono, both directions
CONNECT_ATTEMPTS = 3
CONNECT_BUDGET_SECONDS = 5.0
CLOSE_TIMEOUT_SECONDS = 2.0
TRANSFER_TOOL = "transfer_to_front_desk"
END_CALL_TOOL = "end_call"
# The service's answer to a `response.cancel` that found nothing running: harmless.
CANCEL_NOT_ACTIVE = "response_cancel_not_active"
# The service's answer to a request for a response while one is running (a race with its
# own turn detection): harmless too, because the running response still talks.
RESPONSE_ALREADY_ACTIVE = "conversation_already_has_active_response"
BENIGN_ERRORS = frozenset({CANCEL_NOT_ACTIVE, RESPONSE_ALREADY_ACTIVE})


# --- Events the session yields ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AudioOut:
    """Agent speech to play to the caller: PCM16, 24 kHz, mono."""

    pcm16: bytes


@dataclass(frozen=True, slots=True)
class FunctionCall:
    """The model wants a tool run; answer with `send_function_result(call_id, ...)`."""

    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class UserTranscript:
    """What the caller said; partial while `final` is false."""

    text: str
    final: bool


@dataclass(frozen=True, slots=True)
class AgentTranscript:
    """What the agent said in one response."""

    text: str


@dataclass(frozen=True, slots=True)
class SpeechStarted:
    """The caller started speaking: stop playing agent audio (barge-in)."""


@dataclass(frozen=True, slots=True)
class SpeechStopped:
    """The caller stopped speaking."""


@dataclass(frozen=True, slots=True)
class ResponseStarted:
    """The agent started a new response. Audio after a barge-in that comes before the next
    `ResponseStarted` belongs to the response the caller interrupted."""


@dataclass(frozen=True, slots=True)
class ResponseDone:
    """A response ended (completed, cancelled or failed). It comes before the function
    calls and usage that the same response produced, so a response asked for by answering
    those calls is never taken for the one that ended."""


@dataclass(frozen=True, slots=True)
class TurnLatency:
    """Time from the end of the caller's speech to the first agent audio of the reply."""

    ms: int


@dataclass(frozen=True, slots=True)
class Usage:
    """Tokens one response used, for the call's cost."""

    input_audio_tokens: int
    output_audio_tokens: int
    text_tokens: int


@dataclass(frozen=True, slots=True)
class SessionError:
    """The service reported an error, or the connection was lost."""

    message: str


type VoiceEvent = (
    AudioOut
    | FunctionCall
    | UserTranscript
    | AgentTranscript
    | SpeechStarted
    | SpeechStopped
    | ResponseStarted
    | ResponseDone
    | TurnLatency
    | Usage
    | SessionError
)


class VoiceSession(Protocol):
    """One live voice conversation."""

    async def send_audio(self, pcm16: bytes) -> None:
        """Send caller audio: PCM16, 24 kHz, mono."""
        ...

    def events(self) -> AsyncIterator[VoiceEvent]:
        """Events until the session ends."""
        ...

    async def send_function_result(
        self, call_id: str, output: dict[str, Any], *, respond: bool = True
    ) -> None:
        """Answer a `FunctionCall`. With `respond`, the agent goes on once every pending call
        is answered; without it the agent stays quiet (the call is being handed off)."""
        ...

    async def say(self, text: str) -> None:
        """Have the agent speak exactly `text`, cutting off any response in progress."""
        ...

    async def close(self) -> None: ...


class VoiceLiveUnavailable(Exception):
    """Voice Live could not be reached within the retry budget."""


# --- The handoff tool ---------------------------------------------------------------------


class TransferRequest(BaseModel):
    """Arguments of `transfer_to_front_desk`."""

    model_config = ConfigDict(extra="forbid")

    reason: Literal["emergency", "asked_for_person", "cannot_help"] = Field(
        description="emergency: pain, swelling, bleeding or an injury; asked_for_person: the "
        "caller asked for a person; cannot_help: you cannot help or a tool keeps failing."
    )
    summary: str = Field(
        min_length=1,
        max_length=300,
        description="One sentence for the front desk on what the caller needs, without "
        "their date of birth.",
    )
    urgency: Literal["routine", "urgent"] = Field(
        description="urgent for an emergency, otherwise routine."
    )


def session_tools() -> list[FunctionSpec]:
    """Everything the agent may call: the clinic tools, the handoff to a person and the
    hang-up."""
    transfer: FunctionSpec = {
        "type": "function",
        "name": TRANSFER_TOOL,
        "description": (
            "Hand the call to the clinic's front desk. Use it when the caller mentions pain, "
            "swelling, bleeding or an injury (reason emergency, urgency urgent), asks for a "
            "person (asked_for_person), or when you cannot help (cannot_help). Do not "
            "announce it: the call itself tells the caller they are being transferred."
        ),
        "parameters": TransferRequest.model_json_schema(),
    }
    end_call: FunctionSpec = {
        "type": "function",
        "name": END_CALL_TOOL,
        "description": (
            "Hang up. Use it as soon as the caller has nothing more to ask or says goodbye, or "
            "after taking a message for the front desk. Do not say goodbye first: the call "
            "itself says goodbye."
        ),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    return [*tool_specs(), transfer, end_call]


# --- Client events (pure) -----------------------------------------------------------------


def build_session_update(
    *, instructions: str, voice: str, tools: Sequence[FunctionSpec]
) -> dict[str, Any]:
    """The `session.update` event that configures a call: audio formats, turn detection with
    barge-in, caller transcription, the voice, the instructions and the tools."""
    return {
        "type": "session.update",
        "session": {
            "modalities": ["text", "audio"],
            "instructions": instructions,
            "voice": {"name": voice, "type": "azure-standard"},
            "input_audio_format": "pcm16",
            "input_audio_sampling_rate": SAMPLE_RATE_HZ,
            "output_audio_format": "pcm16",
            "turn_detection": {
                "type": "azure_semantic_vad",
                "interrupt_response": True,
                "create_response": True,
            },
            "input_audio_noise_reduction": {"type": "azure_deep_noise_suppression"},
            "input_audio_echo_cancellation": {"type": "server_echo_cancellation"},
            "input_audio_transcription": {"model": "azure-speech", "language": "en"},
            "tools": [dict(tool) for tool in tools],
            "tool_choice": "auto",
        },
    }


def audio_append_event(pcm16: bytes) -> dict[str, Any]:
    return {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm16).decode("ascii")}


def function_output_event(call_id: str, output: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "conversation.item.create",
        "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(output)},
    }


def response_create_event() -> dict[str, Any]:
    return {"type": "response.create"}


def response_cancel_event() -> dict[str, Any]:
    """Cancel the response in progress."""
    return {"type": "response.cancel"}


def say_event(text: str) -> dict[str, Any]:
    """A response that speaks `text` word for word (a pre-generated assistant message)."""
    return {
        "type": "response.create",
        "response": {
            "pre_generated_assistant_message": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
            }
        },
    }


# --- Server events (pure) -----------------------------------------------------------------


@dataclass
class ServerEventParser:
    """Maps Voice Live server events to `VoiceEvent`s.

    It keeps one piece of state: when the caller last stopped speaking, to time the agent's
    reply. Function calls are reported once their response is done, as the Voice Live
    function-calling guide does, and only if the response completed (a caller who barges in
    cancels it).
    """

    _speech_stopped_at: float | None = field(default=None, init=False)

    def feed(self, event: Mapping[str, Any], now: float) -> list[VoiceEvent]:
        """The events `event`, received at monotonic time `now` (seconds), stands for."""
        match event.get("type"):
            case "response.audio.delta":
                return [*self._latency(now), AudioOut(base64.b64decode(event.get("delta", "")))]
            case "input_audio_buffer.speech_started":
                self._speech_stopped_at = None
                return [SpeechStarted()]
            case "input_audio_buffer.speech_stopped":
                self._speech_stopped_at = now
                return [SpeechStopped()]
            case "response.created":
                return [ResponseStarted()]
            case "conversation.item.input_audio_transcription.delta":
                return [UserTranscript(str(event.get("delta", "")), final=False)]
            case "conversation.item.input_audio_transcription.completed":
                return [UserTranscript(str(event.get("transcript", "")), final=True)]
            case "response.audio_transcript.done":
                return [AgentTranscript(str(event.get("transcript", "")))]
            case "response.done":
                return _response_done(event.get("response") or {})
            case "error":
                error = event.get("error") or {}
                if error.get("code") in BENIGN_ERRORS:
                    logger.debug("Voice Live ignored a request: %s", error.get("code"))
                    return []
                return [SessionError(str(error.get("message") or "Unknown Voice Live error."))]
            case _:
                return []

    def _latency(self, now: float) -> list[VoiceEvent]:
        if self._speech_stopped_at is None:
            return []
        elapsed = now - self._speech_stopped_at
        self._speech_stopped_at = None
        return [TurnLatency(ms=round(elapsed * 1000))]


@dataclass
class ResponseTracker:
    """Whether a response is running, as the service will see it when it reads our next event.

    The service reads client events in order, so a response we asked for runs from the
    moment we send the request; one it starts itself (turn detection) runs from its
    `response.created`. Each runs until its `response.done`, or until we cancel it.
    """

    _running: set[str] = field(default_factory=set, init=False)
    _requested: int = field(default=0, init=False)

    @property
    def active(self) -> bool:
        return bool(self._running) or self._requested > 0

    def observe(self, event: Mapping[str, Any]) -> None:
        """Follow a server event."""
        kind = event.get("type")
        if kind not in ("response.created", "response.done"):
            return
        response_id = str((event.get("response") or {}).get("id") or "")
        if kind == "response.created":
            self._requested = max(0, self._requested - 1)
            self._running.add(response_id)
        else:
            self._running.discard(response_id)

    def create_sent(self) -> None:
        self._requested += 1

    def cancel_sent(self) -> None:
        self._running.clear()
        self._requested = 0


def _response_done(response: Mapping[str, Any]) -> list[VoiceEvent]:
    events: list[VoiceEvent] = [ResponseDone()]
    status = response.get("status")
    if status == "failed":
        error = (response.get("status_details") or {}).get("error") or {}
        events.append(SessionError(str(error.get("message") or "The response failed.")))
    if status == "completed":
        events.extend(_function_calls(response.get("output") or []))
    usage = response.get("usage")
    if usage:
        inputs = usage.get("input_token_details") or {}
        outputs = usage.get("output_token_details") or {}
        events.append(
            Usage(
                input_audio_tokens=int(inputs.get("audio_tokens", 0)),
                output_audio_tokens=int(outputs.get("audio_tokens", 0)),
                text_tokens=int(inputs.get("text_tokens", 0)) + int(outputs.get("text_tokens", 0)),
            )
        )
    return events


def _function_calls(output: Sequence[Mapping[str, Any]]) -> list[VoiceEvent]:
    """The completed function calls in a response's output. A call without a `call_id` or
    `name` cannot be answered, so it is reported as one `SessionError` instead."""
    calls: list[VoiceEvent] = []
    malformed = False
    for item in output:
        if item.get("type") != "function_call" or item.get("status", "completed") != "completed":
            continue
        call_id, name = item.get("call_id"), item.get("name")
        if not (isinstance(call_id, str) and call_id and isinstance(name, str) and name):
            malformed = True
            continue
        calls.append(FunctionCall(call_id, name, _arguments(item.get("arguments"))))
    if malformed:
        logger.warning("Voice Live sent a function call without a call_id or name")
        return [SessionError("Voice Live sent a function call without a call_id or name."), *calls]
    return calls


def _arguments(raw: object) -> dict[str, Any]:
    """The call's JSON arguments; unreadable ones become `{}`, so the tool reports which are
    missing and the model can try again."""
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    logger.warning("Voice Live sent function arguments that are not a JSON object")
    return {}


# --- The Azure session --------------------------------------------------------------------


class VoiceLiveConnection(Protocol):
    """The part of the SDK's connection this module uses."""

    async def send(self, event: Mapping[str, Any]) -> None: ...

    async def recv_bytes(self) -> bytes: ...

    async def close(self) -> None: ...


type Connector = Callable[[], Awaitable[VoiceLiveConnection]]


def sdk_connector(settings: Settings) -> Connector:
    """Opens a Voice Live WebSocket with the SDK, authenticated by the `api-key` header."""

    async def open_connection() -> VoiceLiveConnection:
        # `configure_logging()` keeps the SDK from logging message contents.
        manager = connect(
            endpoint=settings.voice_live_endpoint,
            credential=AzureKeyCredential(settings.voice_live_api_key.get_secret_value()),
            model=settings.voice_live_model,
            api_version=VOICE_LIVE_API_VERSION,
        )
        # The manager's exit only closes the connection, which `close()` does too.
        return await manager.__aenter__()

    return open_connection


class AzureVoiceLiveSession:
    """A `VoiceSession` over Azure Voice Live. Use `async with` or call `open()` first."""

    def __init__(
        self,
        settings: Settings,
        *,
        instructions: str | None = None,
        connect: Connector | None = None,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        clock: Callable[[], float] = time.monotonic,
        connect_budget_seconds: float = CONNECT_BUDGET_SECONDS,
    ) -> None:
        self._voice = settings.voice_live_voice
        self._instructions = instructions or render_system_prompt(load_clinic())
        self._connect = connect or sdk_connector(settings)
        self._sleep = sleep
        self._clock = clock
        self._budget = connect_budget_seconds
        self._parser = ServerEventParser()
        self._responses = ResponseTracker()
        self._connection: VoiceLiveConnection | None = None
        self._closed = False
        self._pending_calls: set[str] = set()

    def __repr__(self) -> str:
        state = "open" if self._connection and not self._closed else "not open"
        return f"AzureVoiceLiveSession(voice={self._voice!r}, {state})"

    async def __aenter__(self) -> "AzureVoiceLiveSession":
        await self.open()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def open(self) -> None:
        """Connect and configure the session: 3 tries, backing off 0.5 s then 1 s, all within
        the time budget (5 s by default)."""
        retrying = AsyncRetrying(
            stop=stop_after_attempt(CONNECT_ATTEMPTS),
            wait=wait_exponential(multiplier=0.5, max=2),
            retry=retry_if_exception_type((AzureError, OSError)),
            sleep=self._sleep,
            reraise=True,
        )
        try:
            with anyio.fail_after(self._budget):
                async for attempt in retrying:
                    with attempt:
                        self._connection = await self._connect_and_configure()
        except (AzureError, OSError, TimeoutError) as exc:
            logger.error("Voice Live connection failed: %s", type(exc).__name__)
            raise VoiceLiveUnavailable("Voice Live could not be reached.") from None

    async def _connect_and_configure(self) -> VoiceLiveConnection:
        update = build_session_update(
            instructions=self._instructions, voice=self._voice, tools=session_tools()
        )
        connection = await self._connect()
        try:
            await connection.send(update)
        except BaseException:
            # Shielded: when the time budget runs out the send is cancelled, and an unshielded
            # close would be cancelled too, leaving the socket open.
            with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS, shield=True):
                await connection.close()
            raise
        return connection

    async def send_audio(self, pcm16: bytes) -> None:
        await self._send(audio_append_event(pcm16))

    async def events(self) -> AsyncIterator[VoiceEvent]:
        """Events until the session ends. After our own `close()` they end quietly; a
        connection the service closes or drops ends them with a `SessionError`."""
        connection = self._open_connection()
        while True:
            try:
                raw = await connection.recv_bytes()
            except ConnectionClosed as exc:
                if self._closed:
                    return
                # The close reason may echo service details; the code is enough.
                logger.error("Voice Live connection closed by the service: code %s", exc.code)
                yield SessionError("The Voice Live connection was lost.")
                return
            except AzureError as exc:
                if self._closed:
                    return
                logger.error("Voice Live connection lost: %s", type(exc).__name__)
                yield SessionError("The Voice Live connection was lost.")
                return
            try:
                event = json.loads(raw)
            except ValueError:
                event = None
            if not isinstance(event, dict):
                logger.warning("Ignored a Voice Live message that is not a JSON object")
                continue
            self._responses.observe(event)
            voice_events = self._parser.feed(event, self._clock())
            # All function calls of a response arrive in its one `response.done`. Register them
            # all before yielding any, so a consumer that answers each call as it arrives does
            # not start the next response after the first result.
            self._pending_calls.update(
                voice_event.call_id
                for voice_event in voice_events
                if isinstance(voice_event, FunctionCall)
            )
            for voice_event in voice_events:
                yield voice_event

    async def send_function_result(
        self, call_id: str, output: dict[str, Any], *, respond: bool = True
    ) -> None:
        """Send the result. With `respond`, the next response starts once every pending call
        has a result; without it, no response is asked for."""
        await self._send(function_output_event(call_id, output))
        self._pending_calls.discard(call_id)
        if respond and not self._pending_calls:
            await self._start_response(response_create_event())

    async def say(self, text: str) -> None:
        """Speak `text` word for word, cutting off a running response first (the service
        rejects a second one)."""
        if self._responses.active:
            await self._send(response_cancel_event())
            self._responses.cancel_sent()
        await self._start_response(say_event(text))

    async def _start_response(self, event: Mapping[str, Any]) -> None:
        await self._send(event)
        self._responses.create_sent()

    async def close(self) -> None:
        if self._connection is not None and not self._closed:
            self._closed = True
            await self._connection.close()

    async def _send(self, event: Mapping[str, Any]) -> None:
        await self._open_connection().send(event)

    def _open_connection(self) -> VoiceLiveConnection:
        if self._connection is None or self._closed:
            raise RuntimeError("The Voice Live session is not open.")
        return self._connection


# --- Manual check against the real service (never run in CI) ------------------------------

SMOKE_WAIT_SECONDS = 15.0


async def smoke(session: AzureVoiceLiveSession, wait_seconds: float = SMOKE_WAIT_SECONDS) -> int:
    """Open a session, send 1 s of silence, ask for a short reply and print the first event."""
    async with session:
        await session.send_audio(bytes(2 * SAMPLE_RATE_HZ))
        await session.say("This is a connection check.")
        with anyio.move_on_after(wait_seconds):
            async for event in session.events():
                print(f"First event: {type(event).__name__}")
                if isinstance(event, SessionError):
                    print(f"Voice Live reported an error: {event.message}")
                    return 1
                return 0
    print(f"No event within {wait_seconds:.0f} s.")
    return 1


def main(argv: Sequence[str] | None = None) -> None:
    """`uv run python -m receptionist.voice_session --smoke` (needs real Voice Live keys)."""
    parser = argparse.ArgumentParser(prog="python -m receptionist.voice_session")
    parser.add_argument("--smoke", action="store_true", help="check the Voice Live connection")
    args = parser.parse_args(argv)
    if not args.smoke:
        parser.error("nothing to do; pass --smoke")
    configure_logging()
    settings = load_settings()
    session = AzureVoiceLiveSession(settings, connect=sdk_connector(settings))
    sys.exit(anyio.run(smoke, session))


if __name__ == "__main__":  # pragma: no cover
    main()
