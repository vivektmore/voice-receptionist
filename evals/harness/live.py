"""The live run: each scenario's caller turns through a real Azure Voice Live session.

Caller turns go in as text, not speech: each is a user message with `input_text` content
(`conversation.item.create`), followed by `response.create`, as the Voice Live API
reference describes (version 2026-04-10, "conversation.item.create" and "response.create":
https://learn.microsoft.com/azure/ai-services/speech-service/voice-live-api-reference-2026-04-10).
Text needs no speech synthesis and keeps the caller's words exact; what it skips is speech
recognition and turn detection on the caller's side, so latency here runs from the caller's
text being sent to the agent's first audio. With a caller model set (`harness.caller`), the
first turn and any barge-in go as written and the rest are worded to what the agent said;
without one, every turn goes as written. The model, its instructions, its tools, the call
orchestrator and the clinic tools are the real ones, and each call is judged by the same
checks as the offline run, except that it is free in how it gets there: see
`checks.check`. A call the agent leaves open after the caller is done is a failure.

The call greets the caller first, so the first turn, like every later one, waits until the
agent has spoken and gone quiet; a turn spoken over the agent (`caller_interrupts`) goes as
soon as the agent is speaking, cancelling its response. Latency counts only audio of the
response to the turn just sent, not late audio of one it cut off. The silence timer runs as
on a real call. A scenario whose script needs something a live session cannot be made to do
(a service error), or whose seeded visit would fall outside opening hours at the time of the
run, is skipped, with the reason in the results; a scenario that raises or runs out of time
is recorded as failed, so a paid run always writes its results file. Mid-call `state` steps
are checked only offline.
"""

import time
from collections import deque
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import anyio
from pydantic import ValidationError
from sqlalchemy import Engine

from harness.caller import Caller, Heard
from harness.checks import Observation, ObservedCall, check
from harness.database import OutsideHours, prepare
from harness.scenario import GREETING_LINE, ErrorStep, Refs, Scenario, ScenarioError
from receptionist.call import (
    SILENCE_REPROMPT_SECONDS,
    CallOrchestrator,
    HandoffOutcome,
    HandoffSummary,
    clinic_tools,
)
from receptionist.call import percentile as nearest_rank
from receptionist.config import Settings
from receptionist.voice_session import (
    AgentTranscript,
    AudioOut,
    AzureVoiceLiveSession,
    Connector,
    FunctionCall,
    ResponseStarted,
    SpeechStarted,
    SpeechStopped,
    UserTranscript,
    VoiceEvent,
    VoiceLiveUnavailable,
    response_cancel_event,
    response_create_event,
)

QUIET_SECONDS = 1.5  # the agent has answered once it has been quiet this long
TURN_TIMEOUT_SECONDS = 30.0
END_TIMEOUT_SECONDS = 30.0  # after the last turn, for the agent to end the call
POLL_SECONDS = 0.1
MAX_CALLER_TURNS = 14
NOTE_LIMIT = 160


@dataclass(frozen=True)
class LiveTurn:
    text: str
    barge_in: bool = False


@dataclass(frozen=True)
class LivePlan:
    """What the live run sends, or why it cannot run the scenario."""

    turns: list[LiveTurn]
    skip: str | None = None


@dataclass
class LiveRow:
    """One scenario's live result."""

    name: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    latencies_ms: list[int] = field(default_factory=list)
    cost_usd: Decimal | None = None
    skipped: str | None = None
    conversation: list[str] = field(default_factory=list)


def user_text_event(text: str) -> dict[str, Any]:
    """A caller turn as a user message with text content."""
    return {
        "type": "conversation.item.create",
        "item": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def live_plan(scenario: Scenario, refs: Refs) -> LivePlan:
    """The caller turns to send, in order (references resolved), or why to skip."""
    if scenario.live.skip:
        return LivePlan([], skip=scenario.live.skip)
    if any(isinstance(step, ErrorStep) for step in scenario.script):
        return LivePlan(
            [], skip="The script needs a service error, which a live session cannot make."
        )
    turns = deque(scenario.caller_turns)
    plan = []
    for step in scenario.script:
        if step in ("caller", "caller_interrupts"):
            text = str(refs.resolve(turns.popleft()))
            plan.append(LiveTurn(text, barge_in=step == "caller_interrupts"))
    return LivePlan(plan)


# --- Results ------------------------------------------------------------------------------


def results_path(directory: Path, run_date: date) -> Path:
    return directory / f"{run_date.isoformat()}.md"


def overall_latency(rows: Sequence[LiveRow], pct: float) -> int | None:
    """The nearest-rank percentile of every turn's latency across the scenarios run."""
    return nearest_rank([ms for row in rows if row.skipped is None for ms in row.latencies_ms], pct)


def render_results(
    run_date: date, model: str, rows: Sequence[LiveRow], *, caller_model: str | None = None
) -> str:
    """The results file: a summary, then one table row per scenario."""
    ran = [row for row in rows if row.skipped is None]
    passed = sum(1 for row in ran if row.passed)
    turns = sum(len(row.latencies_ms) for row in ran)
    costs = [row.cost_usd for row in ran if row.cost_usd is not None]
    by_caller = f" and worded by {_cell(caller_model)}" if caller_model else ""
    lines = [
        f"# Live scenario results, {run_date.isoformat()}",
        "",
        f"Model: {_cell(model)}. Each scenario ran once through Azure Voice Live, caller turns "
        f"sent as text{by_caller}, and was judged on what it did: the database afterwards, the "
        "handoff, the outcome and what was said (`uv run python evals/run.py --live`).",
        "",
        f"- Passed: {passed} of {len(ran)} scenarios run"
        + (f" ({len(rows) - len(ran)} skipped)" if len(ran) < len(rows) else ""),
        f"- Latency (caller text sent to the agent's first audio), over {turns} turns: "
        f"p50 {_ms(overall_latency(rows, 50))}, p95 {_ms(overall_latency(rows, 95))}",
        "- Cost: "
        + (
            f"${sum(costs, Decimal(0)):.4f} in all"
            if costs
            else "not priced (set the VOICE_LIVE_*_USD_PER_1M prices to record it)"
        ),
        "",
        "| Scenario | Result | p50 | p95 | Cost (USD) | Notes |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        if row.skipped is not None:
            lines.append(f"| {row.name} | skipped | - | - | - | {_cell(row.skipped)} |")
            continue
        cost = f"{row.cost_usd:.4f}" if row.cost_usd is not None else "-"
        notes = "; ".join(row.failures)
        lines.append(
            f"| {row.name} | {'pass' if row.passed else 'fail'} "
            f"| {_ms(nearest_rank(row.latencies_ms, 50))} "
            f"| {_ms(nearest_rank(row.latencies_ms, 95))} | {cost} | {_cell(notes)} |"
        )
    return "\n".join(lines) + "\n"


def _ms(value: int | None) -> str:
    return "-" if value is None else f"{value} ms"


def _cell(text: str) -> str:
    """Text safe in one table cell, cut to `NOTE_LIMIT` characters."""
    flat = " ".join(text.replace("|", "\\|").split())
    return flat if len(flat) <= NOTE_LIMIT else flat[: NOTE_LIMIT - 1] + "…"


# --- The session --------------------------------------------------------------------------


class LiveTextSession(AzureVoiceLiveSession):
    """A Voice Live session that also takes the caller's turns as text, and notes what the
    call did for the checks: function calls and results, lines said and turn latencies.

    `send_text` uses the session's private `_responses`, `_send` and `_start_response`, so
    that a typed turn follows the same one-response-at-a-time bookkeeping as the call's own
    requests; it must change with them.
    """

    def __init__(self, settings: Settings, refs: Refs, *, connect: Connector | None = None) -> None:
        super().__init__(settings, connect=connect)
        self.refs = refs
        self.calls: list[ObservedCall] = []
        self.said: list[str] = []
        self.heard: list[Heard] = []
        self.log: list[str] = []  # the conversation with its tool calls, for reading
        self.latencies_ms: list[int] = []
        self._injected: deque[VoiceEvent] = deque()
        self._sent_at: float | None = None
        self._fresh = False  # the response to the turn just sent has started
        self._replied = False
        self._speaking = False
        self._last_event_at = time.monotonic()

    async def send_text(self, text: str, *, barge_in: bool = False) -> None:
        """Send a caller turn and ask for a response, cutting off a running one first."""
        # A spoken turn starts and ends the caller's speech, which is how the call knows that
        # what the agent said before belongs to an earlier turn.
        self._injected.extend((SpeechStarted(), SpeechStopped()))
        self.heard.append(Heard("caller", text))
        self.log.append(f"CALLER: {text}")
        self._injected.append(UserTranscript(text, final=True))
        # Reset before sending: the service may start the new response before a send returns.
        self._fresh = self._replied = self._speaking = False
        self._sent_at = time.monotonic()
        if self._responses.active:
            await self._send(response_cancel_event())
            self._responses.cancel_sent()
        await self._send(user_text_event(text))
        await self._start_response(response_create_event())

    async def events(self) -> AsyncIterator[VoiceEvent]:
        async for event in super().events():
            while self._injected:
                yield self._injected.popleft()
            self._note(event)
            yield event

    async def send_function_result(
        self, call_id: str, output: dict[str, Any], *, respond: bool = True
    ) -> None:
        await super().send_function_result(call_id, output, respond=respond)
        for call in self.calls:
            if call.call_id == call_id and call.result is None:
                call.result = output
                self.log.append(f"  RESULT {call.name}: {str(output)[:200]}")
                self.refs.results.append((call.name, output))

    async def say(self, text: str) -> None:
        self.said.append(text)
        await super().say(text)

    async def agent_answered(self) -> None:
        """Wait until the agent has answered the last turn and been quiet for a while."""
        with anyio.move_on_after(TURN_TIMEOUT_SECONDS):
            while not self._closed and not (
                self._replied and time.monotonic() - self._last_event_at > QUIET_SECONDS
            ):
                await anyio.sleep(POLL_SECONDS)

    async def agent_speaking(self) -> None:
        with anyio.move_on_after(TURN_TIMEOUT_SECONDS):
            while not self._closed and not self._speaking:
                await anyio.sleep(POLL_SECONDS)

    def _note(self, event: VoiceEvent) -> None:
        self._last_event_at = time.monotonic()
        match event:
            case ResponseStarted():
                self._fresh = self._sent_at is not None
            case AudioOut():
                # Audio (and a transcript) that comes after a turn is sent but before its
                # response starts is the cut-off response's, arriving late: it is neither the
                # turn's latency nor its answer.
                if self._sent_at is not None and self._fresh:
                    self.latencies_ms.append(round((time.monotonic() - self._sent_at) * 1000))
                    self._sent_at = None
                if self._current():
                    self._speaking = True
            case AgentTranscript(text=text):
                self.heard.append(Heard("agent", text))
                self.log.append(f"AGENT: {text}")
                if self._current():
                    self._replied = True
            case FunctionCall(call_id=call_id, name=name, arguments=arguments):
                self.calls.append(ObservedCall(call_id, name, arguments))
                self.log.append(f"  CALL {name} {arguments}")
            case _:
                pass

    def _current(self) -> bool:
        """Whether the agent's output now belongs to the latest turn (or to no turn yet)."""
        return self._fresh or self._sent_at is None


def live_settings(settings: Settings, overrides: dict[str, Any]) -> Settings:
    """`settings` with a scenario's overrides, through the app's own validation (raises
    `ValidationError` for a combination it refuses)."""
    return Settings.model_validate({**settings.model_dump(), **overrides})


async def run_live(
    scenario: Scenario,
    engine: Engine,
    settings: Settings,
    *,
    connect: Connector | None = None,
    caller: Caller | None = None,
) -> LiveRow:
    """Play one scenario through Voice Live and check it. Never raises (bar cancellation):
    an error or a timeout is a failed row naming the error's type."""
    try:
        return await _run_live(scenario, engine, settings, connect, caller)
    except Exception as exc:
        return LiveRow(scenario.name, passed=False, failures=[f"the run failed: {_kind(exc)}"])


def _kind(exc: BaseException) -> str:
    """The error's type (its message may hold personal data), seen through task groups."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return "it ran out of time" if isinstance(exc, TimeoutError) else type(exc).__name__


async def _run_live(
    scenario: Scenario,
    engine: Engine,
    settings: Settings,
    connect: Connector | None,
    caller: Caller | None,
) -> LiveRow:
    refs = Refs()
    plan = live_plan(scenario, refs)
    if plan.skip is not None:
        return LiveRow(scenario.name, passed=True, skipped=plan.skip)
    try:
        settings = live_settings(settings, scenario.settings.model_dump(exclude_none=True))
    except ValidationError as exc:
        problems = "; ".join(f"{e['loc'][0]}: {e['msg']}" for e in exc.errors())
        return LiveRow(scenario.name, passed=False, failures=[f"settings: {problems}"])
    try:
        call_id = prepare(engine, scenario.setup, refs)
    except OutsideHours as exc:
        return LiveRow(scenario.name, passed=True, skipped=f"Not at this time of day: {exc}.")
    except ScenarioError as exc:
        return LiveRow(scenario.name, passed=False, failures=[f"setup: {exc}"])
    session = LiveTextSession(settings, refs, connect=connect)
    try:
        await session.open()
    except VoiceLiveUnavailable:
        return LiveRow(scenario.name, passed=False, failures=["Voice Live could not be reached"])
    orchestrator = CallOrchestrator(
        session,
        settings,
        call_id=call_id,
        channel="browser",
        tools=clinic_tools(engine, settings),
        greeting=GREETING_LINE,
    )
    hang_up = anyio.Event()
    finished = anyio.Event()
    records = []
    notes: list[str] = []
    rings = 0

    async def caller_line() -> AsyncIterator[bytes]:
        await hang_up.wait()  # turns go as text; the line only tells when the caller left
        return
        yield b""  # makes this an async generator

    async def speaker(pcm16: bytes) -> None:
        pass

    async def front_desk(summary: HandoffSummary) -> HandoffOutcome:
        nonlocal rings
        rings += 1
        return scenario.front_desk

    async def call() -> None:
        records.append(await orchestrator.run(caller_line(), speaker, front_desk))
        finished.set()

    async def converse() -> None:
        lines = [turn.text for turn in plan.turns]
        written = deque(plan.turns)
        for number in range(MAX_CALLER_TURNS if lines else 0):
            as_written = caller is None or number == 0 or (written and written[0].barge_in)
            turn = written.popleft() if as_written and written else None
            if turn is None and caller is None:
                break
            if turn is not None and turn.barge_in:
                await session.agent_speaking()
            else:  # the first turn waits for the greeting
                await session.agent_answered()
            if finished.is_set():
                break
            if turn is not None:
                await session.send_text(turn.text, barge_in=turn.barge_in)
                continue
            assert caller is not None  # noqa: S101  (narrowed above)
            reply = await caller.reply(lines, session.heard)
            if finished.is_set():
                break
            await session.send_text(reply.say)
            if reply.done:
                break
        # A caller who never speaks is asked once, then the call ends: two silences.
        end_wait = END_TIMEOUT_SECONDS + (0 if plan.turns else 2 * SILENCE_REPROMPT_SECONDS)
        with anyio.move_on_after(end_wait):
            await finished.wait()
        if not finished.is_set():
            notes.append("the agent left the call open after the caller was done")
        hang_up.set()

    with anyio.fail_after(settings.max_call_seconds + END_TIMEOUT_SECONDS + 30.0):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(call)
            task_group.start_soon(converse)
    record = records[0]
    observation = Observation(
        call_id=call_id,
        record=record,
        calls=session.calls,
        said=session.said,
        refs=refs,
        rings=rings,
        notes=notes,
    )
    failures = check(scenario, observation, engine, live=True)
    return LiveRow(
        scenario.name,
        passed=not failures,
        failures=failures,
        latencies_ms=session.latencies_ms,
        cost_usd=record.cost_usd,
        conversation=session.log,
    )
