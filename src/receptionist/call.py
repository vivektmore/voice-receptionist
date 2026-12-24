"""One call: the caller's audio, the voice session and the clinic tools, tied together.

The call opens with a fixed greeting (`greeting_line`: the clinic's name, that the caller
is talking to its virtual assistant and, when a recording is under way or about to start,
that the call may be recorded), said as soon as the media connects, before the caller
speaks; the caller can talk over it like any agent audio.

`CallOrchestrator.run` runs these tasks in one task group, plus the call's own course:
- caller audio in: from the caller's connection to the voice session;
- session events: tool calls, transcripts, timings, usage and errors;
- agent audio out: from a small output queue to the caller, paced to real time (at most
  `PLAYBACK_LEAD_SECONDS` ahead), so a caller who starts speaking (barge-in) can still drop
  what is queued; audio of the interrupted response that arrives late is dropped too;
- the clock: the time-limit handoff `HANDOFF_RING_SECONDS + 20` s before `MAX_CALL_SECONDS`
  (`config.time_limit_margin`: the ring, its grace and 15 s for two lines), and a hard stop
  at it, both counted from when the call was answered, as the calling service's watchdog
  counts, so a slow media connection does not eat into the margin;
- the silence watch (below), unless it is turned off.

Every `FunctionCall` gets a result, whatever happens (success, a domain error, invalid
arguments, an unknown tool, an internal error, a handoff), because the session holds the
next response until every call of the current one is answered. Clinic tools run through the
same dispatch as the MCP server, with this call's id, so the audit rows, identity tokens and
confirm tokens are tied to the call.

A handoff happens when the model calls `transfer_to_front_desk`, or when the handoff policy
forces one (a service error, the same tool failing twice, the time limit). From then on no
tool result asks the agent for a response. The agent says the transfer line (unless the
model already spoke to the caller), and the summary goes to the front desk while the call is
still up and under the time cap. If the desk answers, the voice session is closed. If nobody
answers, the agent says so and takes a short message (name, callback number, reason); near the
time cap it says a closing line instead. An urgent caller is told about 911 before the desk
rings, and while it rings the agent says a hold line every few seconds.

A silent caller: once the agent's audio has played out, no response is running, no tool
call is being answered, the caller is not speaking and no handoff is under way, the call
waits `SILENCE_REPROMPT_SECONDS` for the caller. If nothing happens, the agent asks
`REPROMPT_LINE` once; after another such silence it says `SILENCE_CLOSING_LINE` and the call
ends with the outcome `caller_silent`, without ringing the front desk. Anything the caller
says starts the count again, and a later silence is asked about again.

The agent ends the call itself by calling `end_call` (after a message, or when the caller is
done); the call says `GOODBYE_LINE` unless the model already spoke to the caller, and ends
when its last words have played. If the model says goodbye without calling `end_call`, the
call ends after `GOODBYE_SILENCE_SECONDS` of quiet instead of asking a caller who has
finished whether they are still there.
The call also ends when the caller hangs up, when the session ends, or at the hard stop.
The voice session is closed on every way out, cancellation included.

Logs carry ids, tool names, reasons, counts and timings, never what the caller said or
any argument value, which could be personal data.
"""

import functools
import itertools
import logging
import math
import re
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol

import anyio
import anyio.abc
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import Engine

from receptionist.config import Settings
from receptionist.db import CallChannel, CallOutcome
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
    END_CALL_TOOL,
    SAMPLE_RATE_HZ,
    TRANSFER_TOOL,
    AgentTranscript,
    AudioOut,
    FunctionCall,
    ResponseDone,
    ResponseStarted,
    SessionError,
    SpeechStarted,
    SpeechStopped,
    TransferRequest,
    TurnLatency,
    Usage,
    UserTranscript,
    VoiceEvent,
    VoiceSession,
)

logger = logging.getLogger(__name__)

# What the agent says, word for word, around a handoff.
TRANSFER_LINE = "Let me transfer you to our front desk."
EMERGENCY_LINE = "If this is severe, please call 911 or go to the nearest emergency room."
MESSAGE_LINE = (
    "I'm sorry, nobody at the front desk can take your call right now. I can take a "
    "message: may I have your name, a callback number and the reason for your call?"
)
CLOSING_LINE = (
    "I'm sorry, nobody at the front desk can take your call right now, and this call has "
    "reached its time limit. Please call us again later. Thank you for calling, goodbye."
)
# Said in turn while the front desk rings, so that the caller doesn't think the call is lost.
# The pause is counted from the end of the last words; two of them fit in a 20 s ring.
HOLD_LINES = (
    "I'm still trying the front desk. Please stay on the line.",
    "Thank you for holding. One more moment, please.",
)
HOLD_PAUSE_SECONDS = 5.0
GOODBYE_LINE = "Thank you for calling. Goodbye!"
# How long the line stays open after the agent said goodbye without hanging up, so that a
# caller with one more thing to say still can.
GOODBYE_SILENCE_SECONDS = 3.0
# A silent caller is asked once whether they are still there, then the call ends.
SILENCE_REPROMPT_SECONDS = 8.0
REPROMPT_LINE = "Are you still there?"
SILENCE_CLOSING_LINE = (
    "I'm sorry, I can't hear you, so I'll end the call now. Please call us again. Goodbye."
)
# How long to wait for a line to be heard back before going on anyway.
LINE_TIMEOUT_SECONDS = 10.0
CLOSE_TIMEOUT_SECONDS = 2.0
# Agent audio goes to the caller at most this far ahead of real time, so that the rest stays
# in the queue, where a barge-in can still drop it.
PLAYBACK_LEAD_SECONDS = 0.2
PCM16_BYTES_PER_SECOND = SAMPLE_RATE_HZ * 2  # mono
# Tool results once a handoff is under way (the agent is not asked to respond) and once the
# front desk missed it (the agent goes on taking a message).
TRANSFERRING = "The call is being transferred to the front desk; do not call any more tools."
TAKE_A_MESSAGE = (
    "The front desk cannot take the call. Do not call any tool but end_call: take the "
    "caller's name, callback number and reason, then call end_call."
)
TRANSFER_STARTED = {"status": "transferring"}
CALL_ENDING = {"status": "ending"}
COST_QUANTUM = Decimal("0.0001")  # the precision of `calls.cost_usd`
TOKENS_PER_PRICE_UNIT = Decimal(1_000_000)

_CLINIC_TOOLS = frozenset(tool.name for tool in TOOLS)
_CHANGE_TOOLS = frozenset({"book_appointment", "move_appointment", "cancel_appointment"})
# Words with which an agent says that a change went through.
_DONE_WORDS = frozenset(
    [
        "booked",
        "scheduled",
        "confirmed",
        "moved",
        "rescheduled",
        "changed",
        "cancelled",
        "canceled",
        "set",
        "done",
    ]
)
# Errors that mean the booking was never really attempted, so nothing is in progress.
_NOT_ATTEMPTED = frozenset({"InvalidArguments", "UnknownTool"})

type TransferReason = Literal["emergency", "asked_for_person", "cannot_help"]
type SummaryReason = HandoffReason | TransferReason
type HandoffOutcome = Literal["answered", "missed"]
type ToolInvoker = Callable[[int, str, dict[str, Any]], Awaitable[ToolReply]]
type AudioSink = Callable[[bytes], Awaitable[None]]
type HandoffSink = Callable[["HandoffSummary"], Awaitable[HandoffOutcome]]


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
    """What the calls page shows.

    `ended_at` and `duration_seconds` run until the front desk answered or the agent's part
    ended. `handoff` is set whenever a handoff was decided, also when it was never answered
    (outcome `missed_handoff`, so the front desk can call back) or the call ended first.
    `cost_usd` is None when no prices are configured, so an unpriced call never reads $0.
    `turn_latencies_ms` holds each timed turn's latency (the caller's end of speech to the
    agent's first audio), and is the record's only latency data: `latency_ms_p50` and
    `latency_ms_p95` are worked out from it, as nearest-rank percentiles (`percentile`): None
    without a timed turn, and that turn's own latency with one. `patient_id` is the patient
    the call identified, if any.
    """

    call_id: int
    channel: CallChannel
    started_at: datetime
    ended_at: datetime
    duration_seconds: float
    outcome: CallOutcome
    handoff: HandoffSummary | None
    transcript: list[TranscriptTurn]
    usage: TokenUsage
    cost_usd: Decimal | None
    turn_latencies_ms: list[int] = []
    patient_id: int | None = None

    @property
    def handoff_reason(self) -> SummaryReason | None:
        return self.handoff.reason if self.handoff else None

    @property
    def latency_ms_p50(self) -> int | None:
        return percentile(self.turn_latencies_ms, 50)

    @property
    def latency_ms_p95(self) -> int | None:
        return percentile(self.turn_latencies_ms, 95)


# --- Pure helpers -------------------------------------------------------------------------


def percentile(samples: Sequence[int], pct: float) -> int | None:
    """The nearest-rank percentile (the smallest sample with at least `pct` % of the samples
    at or below it), or None without samples."""
    if not samples:
        return None
    ordered = sorted(samples)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def call_cost(usage: TokenUsage, settings: Settings) -> Decimal | None:
    """Tokens times the configured per-million prices, in exact decimal arithmetic, rounded
    half up to $0.0001; None when no price is set."""
    prices = (
        settings.voice_live_audio_input_usd_per_1m,
        settings.voice_live_audio_output_usd_per_1m,
        settings.voice_live_text_usd_per_1m,
    )
    if not any(prices):
        return None
    total = (
        usage.input_audio_tokens * settings.voice_live_audio_input_usd_per_1m
        + usage.output_audio_tokens * settings.voice_live_audio_output_usd_per_1m
        + usage.text_tokens * settings.voice_live_text_usd_per_1m
    ) / TOKENS_PER_PRICE_UNIT
    return total.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)


def greeting_line(clinic_name: str, *, recorded: bool) -> str:
    """The line every call opens with. `recorded`: a recording is started or about to start
    (it can still fail, so the line says the call may be recorded, never that it is)."""
    recording = ", and this call may be recorded" if recorded else ""
    return (
        f"Thanks for calling {clinic_name}. I'm the clinic's virtual assistant{recording}. "
        "How can I help you today?"
    )


@functools.cache
def note_unpriced_calls() -> None:
    """Say once per process that calls are not priced."""
    logger.info("Voice Live prices are not set (VOICE_LIVE_*_USD_PER_1M), so calls record no cost")


def _words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9 ]", "", text.lower()).split()


def _is_goodbye(text: str) -> bool:
    """The agent is parting ("You're welcome, goodbye!"), not asking something."""
    parting = not {"goodbye", "bye"}.isdisjoint(_words(text))
    return parting and not text.rstrip().endswith("?")


def _exception_types(exc: BaseException) -> str:
    """The class names of an exception or of every exception in a group, never messages."""
    if isinstance(exc, BaseExceptionGroup):
        return ", ".join(_exception_types(inner) for inner in exc.exceptions)
    return type(exc).__name__


def result_line(tool: str, summary: str) -> str:
    """What to tell a caller whose change went through, from the summary the tool returned."""
    visit = summary.removesuffix(" (cancelled)")
    visit = f"your {visit[:1].lower()}{visit[1:]}"
    if tool == "move_appointment":
        return f"Your appointment has been moved. You now have {visit}."
    done = "has been cancelled" if tool == "cancel_appointment" else "is booked"
    return f"{visit[:1].upper()}{visit[1:]} {done}."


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
    (barge-in); `close()` lets the forwarder finish what is left and stop; `drained()` waits
    until the forwarder has taken everything and waits for more."""

    def __init__(self) -> None:
        self._chunks: deque[bytes] = deque()
        self._ready = anyio.Event()
        self._idle = anyio.Event()  # set while the forwarder waits with nothing queued
        self._closed = False

    def put(self, pcm16: bytes) -> None:
        if self._closed:
            return
        self._chunks.append(pcm16)
        self._ready.set()
        if self._idle.is_set():
            self._idle = anyio.Event()

    def clear(self) -> int:
        """Drop every chunk not yet taken; returns how many were dropped."""
        dropped = len(self._chunks)
        self._chunks.clear()
        return dropped

    def close(self) -> None:
        self._closed = True
        self._ready.set()

    @property
    def finished(self) -> bool:
        """Closed, and everything in it taken."""
        return self._closed and not self._chunks

    async def get(self) -> bytes | None:
        """The next chunk, or None once the queue is closed and empty."""
        while not self._chunks:
            if self._closed:
                return None
            self._ready = anyio.Event()
            self._idle.set()
            await self._ready.wait()
        return self._chunks.popleft()

    async def drained(self) -> None:
        while not self._idle.is_set():
            await self._idle.wait()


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
        on_barge_in: Callable[[], Awaitable[None]] | None = None,
        greeting: str | None,
        silence_seconds: float | None = SILENCE_REPROMPT_SECONDS,
        answered_at: float | None = None,
    ) -> None:
        """`on_barge_in` is called when the caller starts speaking over the agent, to drop
        agent audio the call line itself still holds. `greeting` is the line the call opens
        with (`greeting_line`; None: the call opens with none). `silence_seconds` is how long
        a silence lasts before the caller is asked whether they are still there (None: never
        asked, and never hung up on for silence). `answered_at` is when the call was
        answered, in `clock.monotonic()` time: the time cap, the duration and the transcript
        times count from it, so the time-limit handoff keeps to the same instant as the
        calling service's watchdog however long the media connection took (None: from
        `run`)."""
        self._session = session
        self._greeting = greeting
        self._silence_seconds = silence_seconds
        self._on_barge_in = on_barge_in
        self._settings = settings
        self._call_id = call_id
        self._channel: CallChannel = channel
        self._tools = tools
        self._clock: Clock = clock or SystemClock()
        self._ran = False
        self._answered_at = answered_at
        self._started = 0.0
        # How the call stands. `_notify()` wakes whoever waits for a change.
        self._changed = anyio.Event()
        self._conduct_scope = anyio.CancelScope()
        self._caller_left = False
        self._session_over = False
        self._settled = False  # the call ends without a handoff; none can start now
        self._end_requested = False  # the agent called `end_call`, or said goodbye and stopped
        self._say_goodbye = False  # the agent hung up without a word to the caller
        self._said_goodbye = False  # the agent's last words, with nothing from the caller since
        self._untold = ""  # the result of a change the agent has not told the caller yet
        self._out_of_time = False  # past the time-limit handoff deadline
        self._upload_failed = False
        self._caller_silent = False  # ended after the caller stayed silent
        # What the silence watch follows: a response running or asked for, the caller
        # speaking, a tool call being answered, and a count of everything either side did.
        self._responding = False
        self._caller_speaking = False  # between `SpeechStarted` and `SpeechStopped` only
        self._answering = 0
        self._caller_turns = 0  # caller turns seen (speech starts and final transcripts)
        self._activity = 0
        self._line: list[str] = []  # the words of the line the agent is saying, if any
        self._line_heard = False
        # Agent audio.
        self._output = OutputQueue()
        self._played = anyio.Event()
        self._playback_ends = 0.0  # monotonic time at which the audio forwarded so far ends
        self._muted = False  # after a barge-in, until the next response starts
        self._agent_spoke = False  # agent audio since the caller last started speaking
        # What the call has seen.
        self._transcript: list[TranscriptTurn] = []
        self._latencies: list[int] = []
        self._usage = TokenUsage()
        self._failures: Counter[str] = Counter()
        self._session_error = False
        # The handoff.
        self._handoff_reason: SummaryReason | None = None
        self._handoff_line = ""  # said before the front desk rings
        self._handoff: HandoffSummary | None = None
        self._handoff_outcome: CallOutcome | None = None
        self._taking_message = False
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
        """Run the call to its end and return its record.

        `audio_in` ends when the caller hangs up. `audio_out` plays agent audio to the
        caller; it may write each chunk at once, because the orchestrator paces playback to
        real time itself. Both directions are PCM16, 24 kHz, mono.

        `on_handoff` gets the summary when the call goes to the front desk, while the call is
        still up and within its time cap: it rings the desk and says whether it was
        "answered" (the voice session is then closed and the desk has the caller) or
        "missed" (the agent takes a message). It is cancelled if the caller hangs up or the
        call reaches its hard stop.
        """
        if self._ran:
            raise RuntimeError("A CallOrchestrator runs one call only.")
        self._ran = True
        now = self._clock.monotonic()
        self._started = now if self._answered_at is None else min(self._answered_at, now)
        started_at = self._clock.now() - timedelta(seconds=now - self._started)
        logger.info("Call %s started (%s)", self._call_id, self._channel)
        failed = False
        hard_stopped = False
        try:
            try:
                hard_stopped = await self._converse(audio_in, audio_out, on_handoff)
            except Exception as exc:
                logger.error("Call %s failed: %s", self._call_id, _exception_types(exc))
                failed = True
            duration = round(self._elapsed(), 3)
            ended_at = self._clock.now()
        finally:
            await self._close_session()

        outcome: CallOutcome
        if failed:
            outcome = "error"
        elif self._handoff_outcome is not None:
            outcome = self._handoff_outcome
        elif hard_stopped:
            outcome = "time_limit"
        elif self._caller_silent:
            outcome = "caller_silent"
        elif self._handoff_reason is not None:
            outcome = "missed_handoff"  # the caller hung up before anyone answered
        else:
            outcome = "completed"
        if hard_stopped:
            logger.warning(
                "Call %s reached its %s s limit", self._call_id, self._settings.max_call_seconds
            )
        handoff = self._handoff
        if handoff is None and self._handoff_reason is not None:
            handoff = self._summary(self._handoff_reason)
        cost = call_cost(self._usage, self._settings)
        if cost is None:
            note_unpriced_calls()

        record = CallRecord(
            call_id=self._call_id,
            channel=self._channel,
            started_at=started_at,
            ended_at=ended_at,
            duration_seconds=duration,
            outcome=outcome,
            handoff=handoff,
            transcript=list(self._transcript),
            usage=self._usage,
            cost_usd=cost,
            turn_latencies_ms=list(self._latencies),
            patient_id=self._patient_id,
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

    async def _converse(
        self, audio_in: AsyncIterator[bytes], audio_out: AudioSink, on_handoff: HandoffSink
    ) -> bool:
        """Run until the call ends; True if the hard stop ended it."""
        with anyio.CancelScope() as deadline:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(self._pump_caller_audio, audio_in)
                task_group.start_soon(self._consume_events)
                task_group.start_soon(self._play, audio_out)
                task_group.start_soon(self._watch_the_clock, deadline)
                if self._silence_seconds is not None:
                    task_group.start_soon(self._watch_silence, self._silence_seconds)
                # Cancelled when the caller hangs up: nothing is left to say or play.
                with self._conduct_scope:
                    await self._conduct(on_handoff)
                    self._output.close()
                    await self._played.wait()
                task_group.cancel_scope.cancel()
        return deadline.cancelled_caught

    async def _conduct(self, on_handoff: HandoffSink) -> None:
        """The call's course: greet, then talk until the session ends, the agent ends the
        call, the caller stays silent or a handoff is decided."""
        if self._greeting is not None:
            await self._say(self._greeting)
        await self._wait_until(
            lambda: (
                self._session_over
                or self._end_requested
                or self._caller_silent
                or self._handoff_reason is not None
            )
        )
        if self._caller_silent:
            await self._speak(SILENCE_CLOSING_LINE)
            return
        if self._handoff_reason is None:
            self._settled = True
            await self._part()
            return
        if self._handoff_line:
            await self._speak(self._handoff_line)
        await self._output.drained()  # the caller hears the agent out before it rings
        self._handoff = self._summary(self._handoff_reason)
        answer = await self._ring(on_handoff, self._handoff)
        if answer is None:
            self._handoff_outcome = "error"
            return
        if answer == "answered":
            logger.info("Call %s: handed off (reason=%s)", self._call_id, self._handoff.reason)
            self._handoff_outcome = "handed_off"
            self._output.clear()  # the front desk has the caller now
            return
        logger.warning("Call %s: the front desk missed the handoff", self._call_id)
        self._handoff_outcome = "missed_handoff"
        if self._session_over:
            return
        if not self._out_of_time:
            self._taking_message = True
            await self._say(MESSAGE_LINE)
            await self._wait_until(
                lambda: self._session_over or self._end_requested or self._out_of_time
            )
            if self._session_over or self._end_requested:
                await self._part()
                return
        await self._speak(CLOSING_LINE)

    async def _ring(
        self, on_handoff: HandoffSink, summary: HandoffSummary
    ) -> HandoffOutcome | None:
        """Ring the front desk, keeping the caller company meanwhile; None if it fails."""
        answer: HandoffOutcome | None = None
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(self._keep_company)
            try:
                answer = await on_handoff(summary)
            except Exception as exc:
                logger.error("Call %s: the handoff failed: %s", self._call_id, type(exc).__name__)
            task_group.cancel_scope.cancel()
        return answer

    async def _keep_company(self) -> None:
        """Say a hold line after each pause while the front desk rings."""
        for line in itertools.cycle(HOLD_LINES):
            await self._wait_until(lambda: not (self._responding or self._caller_speaking))
            await self._output.drained()
            await self._clock.sleep(HOLD_PAUSE_SECONDS)
            if self._session_over:
                return
            if not (self._responding or self._caller_speaking):
                with anyio.CancelScope(shield=True):  # never half a message to the session
                    await self._say(line)

    async def _part(self) -> None:
        """Say what an agent that hung up has left out: the result of the caller's change, and
        the goodbye when it did not speak to the caller at all."""
        if self._session_over:
            return
        if self._untold:
            logger.info("Call %s: telling the result the agent left out", self._call_id)
            await self._speak(f"{self._untold} {GOODBYE_LINE}")
        elif self._say_goodbye:
            await self._speak(GOODBYE_LINE)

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
        self._conduct_scope.cancel()

    async def _consume_events(self) -> None:
        try:
            async for event in self._session.events():
                await self._handle(event)
        except Exception as exc:
            logger.error(
                "Call %s: reading session events failed: %s", self._call_id, type(exc).__name__
            )
            self._service_failed()
        self._session_over = True
        self._notify()

    async def _play(self, audio_out: AudioSink) -> None:
        """Forward agent audio, keeping at most `PLAYBACK_LEAD_SECONDS` ahead of real time."""
        played_until = self._clock.monotonic()  # when the audio forwarded so far ends
        while True:
            ahead = played_until - self._clock.monotonic()
            if ahead > PLAYBACK_LEAD_SECONDS and not self._output.finished:
                await self._clock.sleep(ahead - PLAYBACK_LEAD_SECONDS)
            chunk = await self._output.get()
            if chunk is None:
                break
            played_until = max(played_until, self._clock.monotonic())
            played_until += len(chunk) / PCM16_BYTES_PER_SECOND
            self._playback_ends = played_until
            await audio_out(chunk)
        self._played.set()

    async def _watch_the_clock(self, deadline: anyio.CancelScope) -> None:
        limit = self._settings.max_call_seconds
        ring = self._settings.handoff_ring_seconds
        await self._clock.sleep(handoff_deadline(limit, ring) - self._elapsed())
        self._out_of_time = True
        # Decided here, not by asking the policy again: a timer can wake a moment early, and
        # the policy would then read the elapsed time as just short of the deadline.
        if self._handoff_reason is None:
            self._urgency = "routine"
            self._decide_handoff("time_limit", say_transfer_line=True)
        self._notify()
        await self._clock.sleep(limit - self._elapsed())
        deadline.cancel()

    async def _handle(self, event: VoiceEvent) -> None:
        if not isinstance(event, TurnLatency | Usage):
            self._activity += 1
            self._notify()
        match event:
            case AudioOut(pcm16=pcm16):
                if self._muted:
                    logger.debug("Call %s: dropped late audio after a barge-in", self._call_id)
                else:
                    self._output.put(pcm16)
                    self._agent_spoke = True
            case SpeechStarted():
                self._caller_turns += 1
                self._caller_speaking = True
                self._said_goodbye = False
                self._responding = False  # the caller cut the running response off
                self._muted = True
                interrupted = self._agent_spoke
                self._agent_spoke = False
                dropped = self._output.clear()
                if dropped:
                    logger.debug("Call %s: barge-in dropped %d chunks", self._call_id, dropped)
                if interrupted and self._on_barge_in is not None:
                    await self._stop_line_audio(self._on_barge_in)
            case SpeechStopped():
                self._caller_speaking = False
            case ResponseStarted():
                # Not the end of the caller's speech: a response can start while they talk.
                self._responding = True
                self._muted = False
            case ResponseDone():
                self._responding = False
            case UserTranscript(text=text, final=True):
                # A turn may come as its transcript alone (typed input has no speech events).
                # It does not end the caller's speech: a turn's transcript can arrive while
                # the caller is already saying the next one. Only `SpeechStopped` ends it.
                self._caller_turns += 1
                self._turn("caller", text)
            case UserTranscript():
                pass  # partial: the final transcript follows
            case AgentTranscript(text=text):
                self._responding = False  # the transcript comes at the response's end
                self._turn("agent", text)
                self._said_goodbye = _is_goodbye(text)
                if not _DONE_WORDS.isdisjoint(_words(text)):
                    self._untold = ""
                if self._line and _words(text) == self._line:
                    self._line_heard = True
                    self._notify()
            case TurnLatency(ms=ms):
                self._latencies.append(ms)
            case Usage():
                self._usage = self._usage.plus(event)
            case SessionError():
                # The service's message is not logged: it may echo request details.
                logger.error("Call %s: the voice service reported an error", self._call_id)
                self._service_failed()
            case FunctionCall():
                # A function call comes at its response's end; until it is answered, the
                # call is not silent, whatever the caller does.
                self._responding = False
                self._answering += 1
                try:
                    await self._answer(event)
                finally:
                    self._answering -= 1
                    self._notify()

    async def _stop_line_audio(self, stop: Callable[[], Awaitable[None]]) -> None:
        try:
            await stop()
        except Exception as exc:
            logger.warning(
                "Call %s: stopping the agent's audio failed: %s", self._call_id, type(exc).__name__
            )

    def _turn(self, speaker: Literal["caller", "agent"], text: str) -> None:
        at = round(self._elapsed(), 3)
        self._transcript.append(TranscriptTurn(speaker=speaker, text=text, at_seconds=at))

    # --- Tool calls -----------------------------------------------------------------------

    async def _answer(self, call: FunctionCall) -> None:
        if call.name == END_CALL_TOOL and (self._taking_message or self._handoff_reason is None):
            await self._end_call(call)
            return
        if self._taking_message:
            await self._reply(call.call_id, {"error": TAKE_A_MESSAGE})
            return
        if self._handoff_reason is not None:
            await self._reply(call.call_id, {"error": TRANSFERRING}, respond=False)
            return
        if call.name == TRANSFER_TOOL:
            await self._transfer(call)
            return
        reply = await self._run_tool(call.name, call.arguments)
        self._remember(call.name, call.arguments, reply)
        self._check_policy()
        await self._reply(call.call_id, reply.payload, respond=self._handoff_reason is None)

    async def _run_tool(self, name: str, arguments: dict[str, Any]) -> ToolReply:
        try:
            return await self._tools(self._call_id, name, arguments)
        except Exception as exc:
            label = name if name in _CLINIC_TOOLS else "unknown tool"
            logger.error("Call %s: tool %s failed: %s", self._call_id, label, type(exc).__name__)
            return ToolReply({"error": GENERIC_ERROR}, error_kind=INTERNAL_ERROR)

    async def _reply(self, call_id: str, output: dict[str, Any], *, respond: bool = True) -> None:
        """Send a result. Once a handoff is decided, results ask for no response: the agent
        must not talk over the transfer line or start another response."""
        try:
            await self._session.send_function_result(call_id, output, respond=respond)
            if respond:
                self._responding = True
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
            self._check_policy()
            await self._reply(
                call.call_id, {"error": message}, respond=self._handoff_reason is None
            )
            return
        self._urgency = request.urgency
        self._caller_need = request.summary
        logger.info(
            "Call %s: the agent asked for the front desk (reason=%s urgency=%s)",
            self._call_id,
            request.reason,
            request.urgency,
        )
        # The model is told to hand off before speaking, so the call says the transfer line;
        # when the model spoke first anyway, the caller has already been told.
        self._decide_handoff(request.reason, say_transfer_line=not self._agent_spoke)
        await self._reply(call.call_id, dict(TRANSFER_STARTED), respond=False)

    async def _end_call(self, call: FunctionCall) -> None:
        """The agent hangs up: the call ends once its last words have played. The model is told
        to call `end_call` before speaking, so the call says goodbye; when the model spoke to
        the caller first anyway, that was its goodbye."""
        logger.info("Call %s: the agent ended the call", self._call_id)
        self._end_requested = True
        self._say_goodbye = not self._agent_spoke
        await self._reply(call.call_id, dict(CALL_ENDING), respond=False)
        self._notify()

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
            if summary := payload.get("summary"):
                self._untold = result_line(name, str(summary))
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
            handoff_ring_seconds=self._settings.handoff_ring_seconds,
            failures_by_tool=dict(self._failures),
            session_error=self._session_error,
        )
        reason = should_force_handoff(state)
        if reason is not None and self._handoff_reason is None:
            self._urgency = "routine"
            self._decide_handoff(reason, say_transfer_line=True)

    def _decide_handoff(self, reason: SummaryReason, *, say_transfer_line: bool) -> None:
        """Hand off for `reason`, unless a handoff is already decided or the call is ending
        without one (the caller left, or the session ended)."""
        if self._handoff_reason is not None or self._settled or self._caller_left:
            return
        self._handoff_reason = reason
        # About 911 before the desk rings: a severe case must not wait for that.
        lines = [EMERGENCY_LINE] if self._urgency == "urgent" else []
        if say_transfer_line:
            lines.append(TRANSFER_LINE)
        self._handoff_line = " ".join(lines)
        if lines:
            self._expect(self._handoff_line)
        logger.warning("Call %s: handing off to the front desk (reason=%s)", self._call_id, reason)
        self._notify()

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

    # --- Saying lines ---------------------------------------------------------------------

    def _expect(self, text: str) -> None:
        """Listen for `text` in the agent's transcript, from now on."""
        self._line = _words(text)
        self._line_heard = False

    async def _say(self, text: str) -> bool:
        """Have the agent say `text`, cutting off whatever it is saying; False if it cannot."""
        # Set before sending: the line can start and finish before the send returns.
        self._responding = True
        self._notify()
        try:
            await self._session.say(text)
        except Exception as exc:
            logger.error("Call %s: a line could not be said: %s", self._call_id, type(exc).__name__)
            self._responding = False
            self._notify()
            return False
        return True

    async def _speak(self, text: str) -> None:
        """Say `text` and wait until it is heard back, the session ends, or
        `LINE_TIMEOUT_SECONDS` pass."""
        if self._line != _words(text):
            self._expect(text)
        if not await self._say(text):
            return
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(self._stop_waiting_after, task_group.cancel_scope)
            await self._wait_until(lambda: self._line_heard or self._session_over)
            task_group.cancel_scope.cancel()

    async def _stop_waiting_after(self, scope: anyio.CancelScope) -> None:
        await self._clock.sleep(LINE_TIMEOUT_SECONDS)
        logger.warning("Call %s: a line was not heard back in time", self._call_id)
        scope.cancel()

    # --- A silent caller ------------------------------------------------------------------

    def _quiet(self) -> bool:
        """Nobody is talking and nothing is under way: the line is silent, waiting for the
        caller. Agent audio still playing is waited out separately."""
        return not (
            self._responding
            or self._caller_speaking
            or self._answering
            or self._end_requested
            or self._session_over
            or self._settled
            or self._handoff_reason is not None
        )

    async def _watch_silence(self, seconds: float) -> None:
        """Ask a silent caller once whether they are still there; end the call after a
        second silence. After the agent's goodbye, a short silence ends it. It stays idle once
        the call is ending or a handoff is decided, and is cancelled with the call."""
        asked_at: int | None = None  # how many turns the caller had begun when asked
        while True:
            await self._wait_until(self._quiet)
            await self._output.drained()
            if not self._quiet():
                continue
            parting = self._said_goodbye
            if not await self._stays_quiet(GOODBYE_SILENCE_SECONDS if parting else seconds):
                continue
            if parting:
                logger.info("Call %s: the agent said goodbye; ending the call", self._call_id)
                self._end_requested = True
                self._notify()
                return
            if asked_at != self._caller_turns:
                asked_at = self._caller_turns
                logger.info("Call %s: the caller is silent; asking again", self._call_id)
                if not await self._say(REPROMPT_LINE):
                    return
                continue
            logger.info("Call %s: the caller stayed silent; ending the call", self._call_id)
            self._settled = True  # no handoff can start now
            self._caller_silent = True
            self._expect(SILENCE_CLOSING_LINE)
            self._notify()
            return

    async def _stays_quiet(self, seconds: float) -> bool:
        """True if the line stays quiet, with nothing said on either side, for `seconds`
        after the agent's audio has finished playing."""
        activity = self._activity
        elapsed = False
        async with anyio.create_task_group() as task_group:

            async def alarm() -> None:
                nonlocal elapsed
                playing = max(0.0, self._playback_ends - self._clock.monotonic())
                await self._clock.sleep(playing + seconds)
                elapsed = True
                task_group.cancel_scope.cancel()

            task_group.start_soon(alarm)
            await self._wait_until(lambda: self._activity != activity or not self._quiet())
            task_group.cancel_scope.cancel()
        return elapsed and self._activity == activity and self._quiet()

    # --- Waiting and cleanup --------------------------------------------------------------

    def _notify(self) -> None:
        """Wake every `_wait_until` to check its condition again."""
        changed, self._changed = self._changed, anyio.Event()
        changed.set()

    async def _wait_until(self, condition: Callable[[], bool]) -> None:
        while not condition():
            await self._changed.wait()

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
