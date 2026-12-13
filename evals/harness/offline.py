"""The offline run: the real call orchestrator and clinic tools, with a scripted agent.

`ScriptedSession` is the fake voice session (`fakes.fake_voice_session`) replaying a
scenario's script: caller turns, the model's lines and function calls (their arguments
resolved against the results so far), service errors, silences and checks of the database
mid-call. Like the service, it plays back each line the call says (`say`) as a response of
its own, so the call hears its greeting and fixed lines, and it starts a response when a
tool result asks for one. The script starts once the greeting has been said.

The run uses a real Postgres, a fake clock that a ticker moves on whenever every task is
waiting (no real sleeping), and an idle caller line. The call starts at a pinned time,
`OFFLINE_START` on the next day the clinic is open, so that the clinic tools see the same
day every run. They run in the event loop itself, at the fake clock's time, so that the
clock never moves while a tool is working. What this checks is the call flow around the
model: it says nothing about which tools a real model would choose. In particular, the tools
called are the script's; that they reached the clinic is checked against the audit log.
"""

import secrets
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import anyio
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine

from fakes.fake_clock import FakeClock
from fakes.fake_voice_session import FakeVoiceSession
from harness.checks import Observation, ObservedCall, check, state_failures
from harness.database import prepare
from harness.scenario import (
    GREETING_LINE,
    LINES,
    AgentStep,
    AwaitLineStep,
    CallStep,
    ErrorStep,
    Refs,
    Scenario,
    ScenarioError,
    SilenceStep,
    StateStep,
    Step,
    offline_start,
)
from receptionist.call import (
    PCM16_BYTES_PER_SECOND,
    CallOrchestrator,
    HandoffOutcome,
    HandoffSummary,
)
from receptionist.config import Settings
from receptionist.mcp_server import ToolReply, invoke_tool
from receptionist.voice_session import (
    AgentTranscript,
    AudioOut,
    FunctionCall,
    ResponseStarted,
    SessionError,
    SpeechStarted,
    SpeechStopped,
    UserTranscript,
    VoiceEvent,
)

CHUNK_SECONDS = 0.1
CHUNK = bytes(round(PCM16_BYTES_PER_SECOND * CHUNK_SECONDS))
TICK_SECONDS = 0.1
WAKE_EPSILON_SECONDS = 1e-6  # past a wake time, despite floating-point rounding
# How long after the agent's audio ends a caller who waits for it starts to speak: more than
# the playback lead and a tick, so that everything the agent said has been played.
HEARD_MARGIN_SECONDS = 0.5
# Real seconds one offline scenario may take; a stuck one fails instead of hanging.
REAL_SECONDS_PER_SCENARIO = 30.0


@dataclass
class ScenarioResult:
    name: str
    failures: list[str]
    observation: Observation | None = None

    @property
    def passed(self) -> bool:
        return not self.failures


def offline_settings(overrides: dict[str, Any]) -> Settings:
    """Settings for an offline run: no environment, no `.env`, placeholder service values
    (nothing is called) and a fresh access key, which signs the call's tokens. They go
    through the app's own validation, so an override it would refuse raises
    `ValidationError`."""
    values: dict[str, Any] = {
        "database_url": "postgresql+psycopg://offline@localhost/offline",
        "access_key": SecretStr(secrets.token_urlsafe(32)),
        "acs_connection_string": SecretStr("endpoint=https://acs.example.com/;accesskey=change-me"),
        "voice_live_endpoint": "https://voice-live.example.com",
        "voice_live_api_key": SecretStr("change-me"),
        "voice_live_model": "offline",
        "voice_live_voice": "offline",
        "public_base_url": "https://receptionist.example.com",
    }
    # `model_validate` validates without reading the environment or `.env`.
    return Settings.model_validate({**values, **overrides})


class JumpingClock(FakeClock):
    """A fake clock that knows when its sleepers wake, so the run can move time straight to
    the next one instead of in small steps (each step costs real time to settle)."""

    def __init__(self, start: datetime) -> None:
        super().__init__(start)
        self._wakes: list[float] = []

    async def sleep(self, seconds: float) -> None:
        wake_at = self.monotonic() + seconds
        self._wakes.append(wake_at)
        try:
            await super().sleep(seconds)
        finally:
            self._wakes.remove(wake_at)

    def until_next_wake(self) -> float:
        """Seconds until the next sleeper wakes (a step if nobody sleeps)."""
        if not self._wakes:
            return TICK_SECONDS
        return max(0.0, min(self._wakes) - self.monotonic()) + WAKE_EPSILON_SECONDS


class ScriptedSession(FakeVoiceSession):
    """Replays a scenario's script as the voice session of one call."""

    def __init__(
        self,
        scenario: Scenario,
        refs: Refs,
        clock: JumpingClock,
        state_check: Callable[[StateStep], list[str]],
    ) -> None:
        super().__init__([])
        self._state_check = state_check
        self._steps = list(scenario.script)
        self._turns = deque(scenario.caller_turns)
        self._refs = refs
        self._clock = clock
        self._inbox: deque[VoiceEvent] = deque()
        self._changed = anyio.Event()
        self._awaited: dict[str, int] = {}
        self.calls: list[ObservedCall] = []
        self.problems: list[str] = []
        self.audio_made = 0
        self._audio_until = 0.0  # when the agent audio sent so far has played, roughly

    # --- The session protocol -------------------------------------------------------------

    async def events(self) -> AsyncIterator[VoiceEvent]:
        # The call greets the caller first; the script starts after the greeting.
        while not self.said and not self.closed:
            changed = self._changed
            await changed.wait()
        try:
            for step in self._steps:
                async for event in self._step(step):
                    if self.closed:
                        return
                    yield event
        except ScenarioError as exc:
            self.problems.append(f"script: {exc}")
            return
        while not self.closed:
            changed = self._changed
            while self._inbox:
                yield self._deliver(self._inbox.popleft())
            if not self.closed:
                await changed.wait()

    async def send_function_result(
        self, call_id: str, output: dict[str, Any], *, respond: bool = True
    ) -> None:
        responses = len(self.responses)
        await super().send_function_result(call_id, output, respond=respond)
        call = next(c for c in self.calls if c.call_id == call_id)
        call.result = output
        self._refs.results.append((call.name, output))
        if len(self.responses) > responses:
            self._push(ResponseStarted())  # the service starts the response we asked for

    async def say(self, text: str) -> None:
        await super().say(text)
        self._push(ResponseStarted(), AudioOut(CHUNK), AgentTranscript(text))

    async def close(self) -> None:
        await super().close()
        self._poke()

    # --- Replaying the script -------------------------------------------------------------

    async def _step(self, step: Step) -> AsyncIterator[VoiceEvent]:
        while self._inbox:
            yield self._deliver(self._inbox.popleft())
        match step:
            case "caller" | "caller_interrupts":
                if step == "caller":
                    # The caller waits for the agent to finish speaking.
                    async for event in self._wait(self._audio_until + HEARD_MARGIN_SECONDS):
                        yield event
                text = str(self._refs.resolve(self._turns.popleft()))
                yield self._deliver(SpeechStarted())
                if step == "caller_interrupts":
                    # Audio of the response the caller cut off, arriving late: never played.
                    yield self._deliver(AudioOut(CHUNK))
                yield self._deliver(SpeechStopped())  # the service hears the caller stop
                yield self._deliver(UserTranscript(text, final=True))
                yield self._deliver(ResponseStarted())  # turn detection starts a response
            case AgentStep(agent=text, audio_seconds=seconds, cut_off=cut_off):
                for _ in range(max(1, round(seconds / CHUNK_SECONDS))):
                    yield self._deliver(AudioOut(CHUNK))
                if not cut_off:
                    yield self._deliver(AgentTranscript(str(self._refs.resolve(text))))
            case CallStep(call=name, args=args):
                arguments = self._refs.resolve(args)
                call = ObservedCall(f"call_{len(self.calls) + 1}", name, arguments)
                self.calls.append(call)
                yield self._deliver(FunctionCall(call.call_id, name, arguments))
            case AwaitLineStep(await_line=line_name):
                line = LINES[line_name]
                wanted = self._awaited.get(line_name, 0) + 1
                self._awaited[line_name] = wanted
                while sum(line in said for said in self.said) < wanted and not self.closed:
                    changed = self._changed
                    while self._inbox:
                        yield self._deliver(self._inbox.popleft())
                    await changed.wait()
            case ErrorStep(error=message):
                yield self._deliver(SessionError(message))
            case SilenceStep(silence=seconds):
                async for event in self._wait(self._clock.monotonic() + seconds):
                    yield event
            case StateStep():
                self.problems.extend(f"mid-call state: {p}" for p in self._state_check(step))
        while self._inbox:
            yield self._deliver(self._inbox.popleft())

    async def _wait(self, until: float) -> AsyncIterator[VoiceEvent]:
        """Let fake time pass until `until`, passing on what the session says meanwhile."""
        while self._clock.monotonic() < until and not self.closed:
            while self._inbox:
                yield self._deliver(self._inbox.popleft())
            await self._nap(until - self._clock.monotonic())

    async def _nap(self, seconds: float) -> None:
        """Sleep on the fake clock until `seconds` pass or the session has news."""
        changed = self._changed
        async with anyio.create_task_group() as task_group:

            async def alarm() -> None:
                await self._clock.sleep(seconds)
                task_group.cancel_scope.cancel()

            task_group.start_soon(alarm)
            await changed.wait()
            task_group.cancel_scope.cancel()

    def _deliver(self, event: VoiceEvent) -> VoiceEvent:
        self.script.append(event)
        self.deliver(len(self.script) - 1)
        if isinstance(event, AudioOut):
            self.audio_made += len(event.pcm16)
            start = max(self._audio_until, self._clock.monotonic())
            self._audio_until = start + len(event.pcm16) / PCM16_BYTES_PER_SECOND
        return event

    def _push(self, *events: VoiceEvent) -> None:
        self._inbox.extend(events)
        self._poke()

    def _poke(self) -> None:
        changed, self._changed = self._changed, anyio.Event()
        changed.set()


async def run_offline(scenario: Scenario, engine: Engine) -> ScenarioResult:
    """Play one scenario offline and check it."""
    refs = Refs.at(offline_start(datetime.now(UTC)))
    try:
        settings = offline_settings(scenario.settings.model_dump(exclude_none=True))
    except ValidationError as exc:
        problems = "; ".join(f"{e['loc'][0]}: {e['msg']}" for e in exc.errors())
        return ScenarioResult(scenario.name, [f"settings: {problems}"])
    try:
        call_id = prepare(engine, scenario.setup, refs)
    except ScenarioError as exc:
        return ScenarioResult(scenario.name, [f"setup: {exc}"])
    clock = JumpingClock(refs.now)
    session = ScriptedSession(
        scenario,
        refs,
        clock,
        lambda step: state_failures(step.state, scenario, refs, engine),
    )
    barge_ins = 0
    played = 0
    rings = 0

    async def on_barge_in() -> None:
        nonlocal barge_ins
        barge_ins += 1

    async def speaker(pcm16: bytes) -> None:
        nonlocal played
        played += len(pcm16)

    async def tools(call: int, name: str, arguments: dict[str, Any]) -> ToolReply:
        return invoke_tool(engine, settings, call, name, arguments, now=clock.now())

    async def front_desk(summary: HandoffSummary) -> HandoffOutcome:
        nonlocal rings
        rings += 1
        return scenario.front_desk

    async def caller_stays_on() -> AsyncIterator[bytes]:
        await anyio.sleep_forever()
        yield b""  # never reached: the caller stays on the line

    orchestrator = CallOrchestrator(
        session,
        settings,
        call_id=call_id,
        channel="browser",
        tools=tools,
        clock=clock,
        on_barge_in=on_barge_in,
        greeting=GREETING_LINE,
    )
    records = []
    done = anyio.Event()

    async def call() -> None:
        records.append(await orchestrator.run(caller_stays_on(), speaker, front_desk))
        done.set()

    async def keep_time() -> None:
        while not done.is_set():
            await anyio.wait_all_tasks_blocked()
            if not done.is_set():
                await clock.advance(clock.until_next_wake())

    try:
        with anyio.fail_after(REAL_SECONDS_PER_SCENARIO):
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(call)
                task_group.start_soon(keep_time)
    except TimeoutError:
        return ScenarioResult(scenario.name, ["the call did not end in time"])
    observation = Observation(
        call_id=call_id,
        record=records[0],
        calls=session.calls,
        said=list(session.said),
        refs=refs,
        rings=rings,
        barge_ins=barge_ins,
        audio_made=session.audio_made,
        audio_played=played,
        conflicts=list(session.conflicts),
        notes=list(session.problems),
    )
    return ScenarioResult(scenario.name, check(scenario, observation, engine), observation)
