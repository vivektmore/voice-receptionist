"""One call: the caller's audio, the voice session and the clinic tools, tied together.

`CallOrchestrator.run` runs four tasks in one task group until the call ends:
- caller audio in: from the caller's connection to the voice session;
- session events: tool calls, transcripts, timings, usage and errors;
- agent audio out: from a small output queue to the caller. A caller who starts speaking
  (barge-in) drops whatever agent audio is queued but not yet forwarded;
- the clock: the time-limit handoff 20 s before `MAX_CALL_SECONDS`, and a hard stop at it.

Every `FunctionCall` gets a result, whatever happens (success, a domain error, invalid
arguments, an unknown tool, an internal error, a handoff), because the session holds the
next response until every call of the current one is answered. Clinic tools run through the
same dispatch as the MCP server, with this call's id, so the audit rows, identity tokens and
confirm tokens are tied to the call.

The call ends when the session or the caller's audio ends, when the agent hands off, or at
the hard stop. A handoff happens when the model calls `transfer_to_front_desk`, or when the
handoff policy forces one (a service error, the same tool failing twice, the time limit):
the agent first says the transfer line, then the summary goes to the front desk. The voice
session is closed before the handoff and on every way out, cancellation included. After the
hard stop the call simply ends; once the summary has been handed over the front desk owns
the call, and the time cap no longer applies.

Logs carry ids, tool names, reasons, counts and timings, never what the caller said or
any argument value, which could be personal data.
"""

import logging
import math
import re
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol

import anyio
import anyio.abc
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import Engine

from receptionist.config import Settings
from receptionist.db import CallChannel
from receptionist.handoff_policy import (
    CallState,
    HandoffReason,
    counts_as_failure,
    handoff_deadline,
    should_force_handoff,
)
from receptionist.mcp_server import (
    GENERIC_ERROR,
    INTERNAL_ERROR,
    TOOLS,
    ToolReply,
    describe_invalid_arguments,
    invoke_tool,
)
from receptionist.voice_session import (
    TRANSFER_TOOL,
    AgentTranscript,
    AudioOut,
    FunctionCall,
    SessionError,
    SpeechStarted,
    TransferRequest,
    TurnLatency,
    Usage,
    UserTranscript,
    VoiceEvent,
    VoiceSession,
)

logger = logging.getLogger(__name__)

TRANSFER_LINE = "Let me transfer you to our front desk."
# How long to let the transfer line play before handing off anyway.
TRANSFER_LINE_TIMEOUT_SECONDS = 10.0
CLOSE_TIMEOUT_SECONDS = 2.0
TRANSFERRING = "The call is being transferred to the front desk; do not call any more tools."
TRANSFER_STARTED = {"status": "transferring"}
COST_QUANTUM = Decimal("0.0001")  # the precision of `calls.cost_usd`
TOKENS_PER_PRICE_UNIT = Decimal(1_000_000)

_CLINIC_TOOLS = frozenset(tool.name for tool in TOOLS)
_CHANGE_TOOLS = frozenset({"book_appointment", "move_appointment", "cancel_appointment"})
# Errors that mean the booking was never really attempted, so nothing is in progress.
_NOT_ATTEMPTED = frozenset({"InvalidArguments", "UnknownTool"})

type TransferReason = Literal["emergency", "asked_for_person", "cannot_help"]
type SummaryReason = HandoffReason | TransferReason
type CallOutcome = Literal["completed", "handed_off", "time_limit", "error"]
type ToolInvoker = Callable[[int, str, dict[str, Any]], Awaitable[ToolReply]]
type AudioSink = Callable[[bytes], Awaitable[None]]
type HandoffSink = Callable[["HandoffSummary"], Awaitable[None]]


# --- What a call produces -----------------------------------------------------------------


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TranscriptTurn(_Record):
    """One finished utterance, `at_seconds` after the call started."""

    speaker: Literal["caller", "agent"]
    text: str
    at_seconds: float


class TokenUsage(_Record):
    """Tokens a call used. Text counts input and output text together, as `Usage` does."""

    input_audio_tokens: int = 0
    output_audio_tokens: int = 0
    text_tokens: int = 0

    def plus(self, usage: Usage) -> "TokenUsage":
        return TokenUsage(
            input_audio_tokens=self.input_audio_tokens + usage.input_audio_tokens,
            output_audio_tokens=self.output_audio_tokens + usage.output_audio_tokens,
            text_tokens=self.text_tokens + usage.text_tokens,
        )


class HandoffSummary(_Record):
    """The card the front desk sees. Never holds identity or confirm tokens.

    `caller_need` is the agent's own one-sentence note from `transfer_to_front_desk` (None
    on a forced handoff). `what_was_tried` lists the agent's tool calls and how each went.
    `pending_appointment` describes a booking, move or cancellation that was under way.
    """

    reason: SummaryReason
    urgency: Literal["routine", "urgent"]
    caller_name: str | None = None
    patient_id: int | None = None
    caller_need: str | None = None
    what_was_tried: list[str] = []
    pending_appointment: str | None = None


class CallRecord(_Record):
    """What the calls page shows. `ended_at` and `duration_seconds` cover the agent's part of
    the call, up to the handoff; `handoff` is set when a summary was handed over."""

    call_id: int
    channel: CallChannel
    started_at: datetime
    ended_at: datetime
    duration_seconds: float
    outcome: CallOutcome
    handoff: HandoffSummary | None
    transcript: list[TranscriptTurn]
    latency_ms_p50: int | None
    latency_ms_p95: int | None
    usage: TokenUsage
    cost_usd: Decimal

    @property
    def handoff_reason(self) -> SummaryReason | None:
        return self.handoff.reason if self.handoff else None


# --- Pure helpers -------------------------------------------------------------------------


def percentile(samples: Sequence[int], pct: float) -> int | None:
    """The nearest-rank percentile (the smallest sample with at least `pct` % of the samples
    at or below it), or None without samples."""
    if not samples:
        return None
    ordered = sorted(samples)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def call_cost(usage: TokenUsage, settings: Settings) -> Decimal:
    """Tokens times the configured per-million prices, in exact decimal arithmetic, rounded
    half up to $0.0001."""
    total = (
        usage.input_audio_tokens * settings.voice_live_audio_input_usd_per_1m
        + usage.output_audio_tokens * settings.voice_live_audio_output_usd_per_1m
        + usage.text_tokens * settings.voice_live_text_usd_per_1m
    ) / TOKENS_PER_PRICE_UNIT
    return total.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)


def _words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9 ]", "", text.lower()).split()


def _exception_types(exc: BaseException) -> str:
    """The class names of an exception or of every exception in a group, never messages."""
    if isinstance(exc, BaseExceptionGroup):
        return ", ".join(_exception_types(inner) for inner in exc.exceptions)
    return type(exc).__name__


# --- Collaborators ------------------------------------------------------------------------


class Clock(Protocol):
    """Wall time for timestamps, monotonic time for durations, and sleeping."""

    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


def clinic_tools(engine: Engine, settings: Settings) -> ToolInvoker:
    """The clinic tools through the shared dispatch, run off the event loop."""

    async def run(call_id: int, name: str, arguments: dict[str, Any]) -> ToolReply:
        return await anyio.to_thread.run_sync(
            invoke_tool, engine, settings, call_id, name, arguments
        )

    return run


class OutputQueue:
    """Agent audio waiting to be forwarded to the caller. `clear()` drops what is waiting
    (barge-in); `close()` lets the forwarder finish what is left and stop."""

    def __init__(self) -> None:
        self._chunks: deque[bytes] = deque()
        self._ready = anyio.Event()
        self._closed = False

    def put(self, pcm16: bytes) -> None:
        if self._closed:
            return
        self._chunks.append(pcm16)
        self._ready.set()

    def clear(self) -> int:
        """Drop every chunk not yet taken; returns how many were dropped."""
        dropped = len(self._chunks)
        self._chunks.clear()
        return dropped

    def close(self) -> None:
        self._closed = True
        self._ready.set()

    async def get(self) -> bytes | None:
        """The next chunk, or None once the queue is closed and empty."""
        while not self._chunks:
            if self._closed:
                return None
            self._ready = anyio.Event()
            await self._ready.wait()
        return self._chunks.popleft()


# --- The orchestrator ---------------------------------------------------------------------


class CallOrchestrator:
    """Runs one call; create one per call."""

    def __init__(
        self,
        session: VoiceSession,
        settings: Settings,
        *,
        call_id: int,
        channel: CallChannel,
        tools: ToolInvoker,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._call_id = call_id
        self._channel: CallChannel = channel
        self._tools = tools
        self._clock: Clock = clock or SystemClock()
        self._ran = False
        self._task_group: anyio.abc.TaskGroup | None = None
        self._started = 0.0
        # Ending the conversation.
        self._end = anyio.Event()
        self._played = anyio.Event()
        self._output = OutputQueue()
        self._caller_left = False
        self._upload_failed = False
        self._saying_line = False
        self._line_finished = anyio.Event()  # heard back, or nothing more will be heard
        self._line_done = anyio.Event()  # the transfer line step is over, either way
        # What the call has seen.
        self._transcript: list[TranscriptTurn] = []
        self._latencies: list[int] = []
        self._usage = TokenUsage()
        self._failures: Counter[str] = Counter()
        self._session_error = False
        # For the handoff summary.
        self._handoff_reason: SummaryReason | None = None
        self._urgency: Literal["routine", "urgent"] = "routine"
        self._caller_need: str | None = None
        self._caller_name: str | None = None
        self._patient_id: int | None = None
        self._pending: str | None = None
        self._tried: list[str] = []

    async def run(
        self,
        audio_in: AsyncIterator[bytes],
        audio_out: AudioSink,
        on_handoff: HandoffSink,
    ) -> CallRecord:
        """Run the call to its end and return its record. `audio_in` ends when the caller
        hangs up; `audio_out` plays agent audio to the caller; `on_handoff` gets the summary
        when the call goes to the front desk. Both directions are PCM16, 24 kHz, mono."""
        if self._ran:
            raise RuntimeError("A CallOrchestrator runs one call only.")
        self._ran = True
        started_at = self._clock.now()
        self._started = self._clock.monotonic()
        logger.info("Call %s started (%s)", self._call_id, self._channel)
        outcome: CallOutcome = "completed"
        hard_stopped = False
        try:
            hard_stopped = await self._converse(audio_in, audio_out)
        except Exception as exc:
            logger.error("Call %s failed: %s", self._call_id, _exception_types(exc))
            outcome = "error"
        finally:
            await self._close_session()
        duration = round(self._elapsed(), 3)
        ended_at = self._clock.now()

        handoff: HandoffSummary | None = None
        if outcome == "error":
            pass
        elif hard_stopped:
            logger.warning(
                "Call %s reached its %s s limit", self._call_id, self._settings.max_call_seconds
            )
            outcome = "time_limit"
        elif self._handoff_reason is not None and not self._caller_left:
            handoff = self._summary(self._handoff_reason)
            outcome = await self._hand_off(handoff, on_handoff)

        record = CallRecord(
            call_id=self._call_id,
            channel=self._channel,
            started_at=started_at,
            ended_at=ended_at,
            duration_seconds=duration,
            outcome=outcome,
            handoff=handoff,
            transcript=list(self._transcript),
            latency_ms_p50=percentile(self._latencies, 50),
            latency_ms_p95=percentile(self._latencies, 95),
            usage=self._usage,
            cost_usd=call_cost(self._usage, self._settings),
        )
        logger.info(
            "Call %s ended: outcome=%s handoff_reason=%s duration_s=%.1f latency_ms_p50=%s "
            "latency_ms_p95=%s turns_timed=%d input_audio_tokens=%d output_audio_tokens=%d "
            "text_tokens=%d cost_usd=%s",
            self._call_id,
            record.outcome,
            record.handoff_reason,
            record.duration_seconds,
            record.latency_ms_p50,
            record.latency_ms_p95,
            len(self._latencies),
            self._usage.input_audio_tokens,
            self._usage.output_audio_tokens,
            self._usage.text_tokens,
            record.cost_usd,
        )
        return record

    # --- The conversation -----------------------------------------------------------------

    async def _converse(self, audio_in: AsyncIterator[bytes], audio_out: AudioSink) -> bool:
        """Run until the conversation ends; True if the hard stop ended it."""
        with anyio.CancelScope() as deadline:
            async with anyio.create_task_group() as task_group:
                self._task_group = task_group
                task_group.start_soon(self._pump_caller_audio, audio_in)
                task_group.start_soon(self._consume_events)
                task_group.start_soon(self._play, audio_out)
                task_group.start_soon(self._watch_the_clock, deadline)
                await self._end.wait()
                if self._saying_line and not self._caller_left:
                    await self._line_done.wait()
                self._output.close()
                if not self._caller_left:
                    await self._played.wait()
                task_group.cancel_scope.cancel()
        return deadline.cancelled_caught

    async def _pump_caller_audio(self, audio_in: AsyncIterator[bytes]) -> None:
        async for chunk in audio_in:
            if self._upload_failed:
                continue  # keep reading, to notice when the caller hangs up
            try:
                await self._session.send_audio(chunk)
            except Exception as exc:
                logger.error(
                    "Call %s: sending caller audio failed: %s", self._call_id, type(exc).__name__
                )
                self._upload_failed = True
                self._service_failed()
        logger.info("Call %s: the caller hung up", self._call_id)
        self._caller_left = True
        self._end.set()

    async def _consume_events(self) -> None:
        try:
            async for event in self._session.events():
                await self._handle(event)
        except Exception as exc:
            logger.error(
                "Call %s: reading session events failed: %s", self._call_id, type(exc).__name__
            )
            self._service_failed()
        # Nothing more will be heard, so the transfer line cannot be waited for either.
        self._line_finished.set()
        self._end.set()

    async def _play(self, audio_out: AudioSink) -> None:
        while (chunk := await self._output.get()) is not None:
            await audio_out(chunk)
        self._played.set()

    async def _watch_the_clock(self, deadline: anyio.CancelScope) -> None:
        limit = self._settings.max_call_seconds
        await self._clock.sleep(handoff_deadline(limit) - self._elapsed())
        self._check_policy()
        await self._clock.sleep(limit - self._elapsed())
        deadline.cancel()

    async def _handle(self, event: VoiceEvent) -> None:
        match event:
            case AudioOut(pcm16=pcm16):
                self._output.put(pcm16)
            case SpeechStarted():
                dropped = self._output.clear()
                if dropped:
                    logger.debug("Call %s: barge-in dropped %d chunks", self._call_id, dropped)
            case UserTranscript(text=text, final=True):
                self._turn("caller", text)
            case UserTranscript():
                pass  # partial: the final transcript follows
            case AgentTranscript(text=text):
                self._turn("agent", text)
                if self._saying_line and _words(text) == _words(TRANSFER_LINE):
                    self._line_finished.set()
            case TurnLatency(ms=ms):
                self._latencies.append(ms)
            case Usage():
                self._usage = self._usage.plus(event)
            case SessionError():
                # The service's message is not logged: it may echo request details.
                logger.error("Call %s: the voice service reported an error", self._call_id)
                self._service_failed()
            case FunctionCall():
                await self._answer(event)

    def _turn(self, speaker: Literal["caller", "agent"], text: str) -> None:
        at = round(self._elapsed(), 3)
        self._transcript.append(TranscriptTurn(speaker=speaker, text=text, at_seconds=at))

    # --- Tool calls -----------------------------------------------------------------------

    async def _answer(self, call: FunctionCall) -> None:
        if self._handoff_reason is not None or self._end.is_set():
            await self._reply(call.call_id, {"error": TRANSFERRING})
            return
        if call.name == TRANSFER_TOOL:
            await self._transfer(call)
            return
        reply = await self._run_tool(call.name, call.arguments)
        self._remember(call.name, call.arguments, reply)
        await self._reply(call.call_id, reply.payload)
        self._check_policy()

    async def _run_tool(self, name: str, arguments: dict[str, Any]) -> ToolReply:
        try:
            return await self._tools(self._call_id, name, arguments)
        except Exception as exc:
            label = name if name in _CLINIC_TOOLS else "unknown tool"
            logger.error("Call %s: tool %s failed: %s", self._call_id, label, type(exc).__name__)
            return ToolReply({"error": GENERIC_ERROR}, error_kind=INTERNAL_ERROR)

    async def _reply(self, call_id: str, output: dict[str, Any]) -> None:
        try:
            await self._session.send_function_result(call_id, output)
        except Exception as exc:
            logger.error(
                "Call %s: sending a tool result failed: %s", self._call_id, type(exc).__name__
            )
            self._service_failed()

    async def _transfer(self, call: FunctionCall) -> None:
        try:
            request = TransferRequest.model_validate(call.arguments)
        except ValidationError as exc:
            message = f"Invalid arguments for {TRANSFER_TOOL}: {describe_invalid_arguments(exc)}"
            self._failures[TRANSFER_TOOL] += 1
            logger.warning("Call %s: %s with invalid arguments", self._call_id, TRANSFER_TOOL)
            await self._reply(call.call_id, {"error": message})
            self._check_policy()
            return
        self._handoff_reason = request.reason
        self._urgency = request.urgency
        self._caller_need = request.summary
        logger.info(
            "Call %s: the agent asked for the front desk (reason=%s urgency=%s)",
            self._call_id,
            request.reason,
            request.urgency,
        )
        await self._reply(call.call_id, dict(TRANSFER_STARTED))
        self._end.set()

    def _remember(self, name: str, arguments: dict[str, Any], reply: ToolReply) -> None:
        """Note what the call reached, for the handoff summary; tokens are never kept."""
        if reply.error_kind is not None:
            if counts_as_failure(reply.error_kind):
                self._failures[name] += 1
            logger.info(
                "Call %s: tool %s returned %s",
                self._call_id,
                name if name in _CLINIC_TOOLS else "unknown tool",
                reply.error_kind,
            )
            self._tried.append(f"{name}: failed ({reply.payload.get('error', GENERIC_ERROR)})")
            if name == "book_appointment" and reply.error_kind not in _NOT_ATTEMPTED:
                self._pending = (
                    f"Booking a {arguments.get('type_code')} at {arguments.get('starts_at')}"
                )
            return
        payload = reply.payload
        if "confirm_token" in payload:
            self._pending = str(payload.get("summary") or name)
            self._tried.append(f"{name}: waiting for the caller to confirm")
            return
        if name in _CHANGE_TOOLS:
            self._pending = None
        patient_id = payload.get("patient_id")
        if isinstance(patient_id, int):
            self._patient_id = patient_id
            full_name = arguments.get("full_name")
            if isinstance(full_name, str) and full_name.split():
                self._caller_name = " ".join(full_name.split())
        status = payload.get("status") if name == "find_patient" else None
        self._tried.append(f"{name}: {status}" if isinstance(status, str) else f"{name}: succeeded")

    # --- Handoff --------------------------------------------------------------------------

    def _service_failed(self) -> None:
        self._session_error = True
        self._check_policy()

    def _check_policy(self) -> None:
        state = CallState(
            elapsed_seconds=self._elapsed(),
            max_call_seconds=self._settings.max_call_seconds,
            failures_by_tool=dict(self._failures),
            session_error=self._session_error,
        )
        reason = should_force_handoff(state)
        if reason is None or self._handoff_reason is not None or self._end.is_set():
            return
        self._handoff_reason = reason
        self._urgency = "routine"
        self._saying_line = True
        logger.warning("Call %s: handing off to the front desk (reason=%s)", self._call_id, reason)
        if self._task_group is None:  # pragma: no cover - only called while conversing
            raise RuntimeError("The call is not running.")
        self._task_group.start_soon(self._say_transfer_line)

    async def _say_transfer_line(self) -> None:
        """Say the transfer line and wait until it has been spoken, at most
        `TRANSFER_LINE_TIMEOUT_SECONDS`; a line that cannot be said is skipped."""
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(self._stop_waiting_after, task_group.cancel_scope)
            try:
                await self._session.say(TRANSFER_LINE)
            except Exception as exc:
                logger.error(
                    "Call %s: the transfer line could not be said: %s",
                    self._call_id,
                    type(exc).__name__,
                )
            else:
                await self._line_finished.wait()
            task_group.cancel_scope.cancel()
        self._line_done.set()
        self._end.set()

    async def _stop_waiting_after(self, scope: anyio.CancelScope) -> None:
        await self._clock.sleep(TRANSFER_LINE_TIMEOUT_SECONDS)
        logger.warning("Call %s: the transfer line was not heard back in time", self._call_id)
        scope.cancel()

    def _summary(self, reason: SummaryReason) -> HandoffSummary:
        return HandoffSummary(
            reason=reason,
            urgency=self._urgency,
            caller_name=self._caller_name,
            patient_id=self._patient_id,
            caller_need=self._caller_need,
            what_was_tried=list(self._tried),
            pending_appointment=self._pending,
        )

    async def _hand_off(self, summary: HandoffSummary, on_handoff: HandoffSink) -> CallOutcome:
        try:
            await on_handoff(summary)
        except Exception as exc:
            logger.error("Call %s: the handoff failed: %s", self._call_id, type(exc).__name__)
            return "error"
        logger.info("Call %s: handed off (reason=%s)", self._call_id, summary.reason)
        return "handed_off"

    # --- Cleanup --------------------------------------------------------------------------

    async def _close_session(self) -> None:
        # Shielded, so a cancelled call still closes its session, and bounded in time.
        with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS, shield=True):
            try:
                await self._session.close()
            except Exception as exc:
                logger.warning(
                    "Call %s: closing the voice session failed: %s",
                    self._call_id,
                    type(exc).__name__,
                )

    def _elapsed(self) -> float:
        return self._clock.monotonic() - self._started
