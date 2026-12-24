"""The call orchestrator, driven by a scripted voice session, scripted tools and a fake clock."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from decimal import Decimal
from typing import Any

import anyio
import pytest

from fakes.fake_clock import START, FakeClock
from fakes.fake_voice_session import MODEL_RESPONSE, FakeVoiceSession
from receptionist.call import (
    CLOSING_LINE,
    EMERGENCY_LINE,
    GOODBYE_LINE,
    GOODBYE_SILENCE_SECONDS,
    HOLD_LINES,
    MESSAGE_LINE,
    REPROMPT_LINE,
    SILENCE_CLOSING_LINE,
    SILENCE_REPROMPT_SECONDS,
    TAKE_A_MESSAGE,
    TRANSFER_LINE,
    TRANSFERRING,
    CallOrchestrator,
    CallRecord,
    HandoffOutcome,
    HandoffSummary,
    OutputQueue,
    SystemClock,
    TokenUsage,
    call_cost,
    greeting_line,
    note_unpriced_calls,
    percentile,
)
from receptionist.config import HANDOFF_RING_GRACE_SECONDS, Settings
from receptionist.mcp_server import GENERIC_ERROR, ToolReply
from receptionist.voice_session import (
    AgentTranscript,
    AudioOut,
    FunctionCall,
    ResponseDone,
    ResponseStarted,
    SessionError,
    SpeechStarted,
    SpeechStopped,
    TurnLatency,
    Usage,
    UserTranscript,
    VoiceEvent,
)

pytestmark = pytest.mark.anyio

CALL_ID = 42
WAIT = 5  # seconds of real time any test may take before it counts as hung
ONE_SECOND = 48_000  # bytes of PCM16, 24 kHz, mono

AVAILABILITY = {"type_code": "checkup", "day": "2027-01-12"}
BOOKING = {
    "patient_id": 7,
    "identity_token": "identity-secret",
    "type_code": "checkup",
    "starts_at": "2027-01-12T10:00:00-05:00",
    "idempotency_key": "book-1",
}
NOT_VERIFIED = ToolReply({"error": "The caller is not verified."}, error_kind="IdentityNotVerified")
TAKEN = ToolReply({"error": "That time is not available."}, error_kind="SlotUnavailable")
ASKED_FOR_PERSON = {
    "reason": "asked_for_person",
    "summary": "Wants a person.",
    "urgency": "routine",
}
EMERGENCY = {"reason": "emergency", "summary": "Swollen jaw since today.", "urgency": "urgent"}


# --- Test doubles -------------------------------------------------------------------------


class ScriptedTools:
    """Answers each tool name with its replies in turn; records every call."""

    def __init__(self, replies: dict[str, list[ToolReply]] | None = None) -> None:
        self.replies = {name: list(answers) for name, answers in (replies or {}).items()}
        self.calls: list[tuple[int, str, dict[str, Any]]] = []

    async def __call__(self, call_id: int, name: str, arguments: dict[str, Any]) -> ToolReply:
        self.calls.append((call_id, name, arguments))
        return self.replies[name].pop(0)


class Script(FakeVoiceSession):
    """A fake session with controls. `hang`: after its script it stays open with nothing
    more to say, until cancelled. `wait_before[i]` holds event `i` back until set;
    `signal_before[i]` is set just before event `i` is yielded (after event `i - 1` was
    handled). `spoken(text)` is set once `text` has been said."""

    def __init__(
        self,
        script: list[VoiceEvent],
        *,
        hang: bool = False,
        wait_before: dict[int, anyio.Event] | None = None,
        signal_before: dict[int, anyio.Event] | None = None,
    ) -> None:
        super().__init__(script)
        self.hang = hang
        self.wait_before = wait_before or {}
        self.signal_before = signal_before or {}
        self._spoken: dict[str, anyio.Event] = {}

    def spoken(self, text: str) -> anyio.Event:
        return self._spoken.setdefault(text, anyio.Event())

    async def say(self, text: str) -> None:
        await super().say(text)
        self.spoken(text).set()

    async def events(self) -> AsyncIterator[VoiceEvent]:
        for index, event in enumerate(self.script):
            if index in self.wait_before:
                await self.wait_before[index].wait()
            if index in self.signal_before:
                self.signal_before[index].set()
            if self.closed:
                return
            self.deliver(index)
            yield event
        if self.hang:
            await anyio.sleep_forever()


class FrontDesk:
    """Records each handoff, with what the agent had said by then, rings with `ring` (if
    given) and gives `answer`."""

    def __init__(
        self,
        session: FakeVoiceSession,
        answer: HandoffOutcome = "answered",
        ring: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.session = session
        self.answer: HandoffOutcome = answer
        self.ring = ring
        self.summaries: list[HandoffSummary] = []
        self.said_before_handoff: list[str] = []
        self.session_open_while_ringing: list[bool] = []

    async def __call__(self, summary: HandoffSummary) -> HandoffOutcome:
        self.summaries.append(summary)
        self.said_before_handoff = list(self.session.said)
        if self.ring is not None:
            await self.ring()
        self.session_open_while_ringing.append(not self.session.closed)
        return self.answer


class Speaker:
    """The caller's earpiece: records the agent audio forwarded to it."""

    def __init__(self, on_play: anyio.Event | None = None) -> None:
        self.played: list[bytes] = []
        self.on_play = on_play

    async def __call__(self, pcm16: bytes) -> None:
        self.played.append(pcm16)
        if self.on_play is not None:
            self.on_play.set()


async def caller_stays_on(chunks: tuple[bytes, ...] = ()) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk
    await anyio.sleep_forever()


async def caller_says(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


async def caller_leaves_after(signal: anyio.Event) -> AsyncIterator[bytes]:
    await signal.wait()
    return
    yield b""  # makes this an async generator


def make(
    session: FakeVoiceSession,
    settings: Settings,
    tools: ScriptedTools | None = None,
    clock: FakeClock | None = None,
    *,
    greeting: str | None = None,
    silence_seconds: float | None = None,
    on_barge_in: Callable[[], Awaitable[None]] | None = None,
    answered_at: float | None = None,
) -> CallOrchestrator:
    """An orchestrator for a test. Without `greeting` it opens with no line, and without
    `silence_seconds` it never re-prompts, so a test sees only what it is about."""
    return CallOrchestrator(
        session,
        settings,
        call_id=CALL_ID,
        channel="browser",
        tools=tools or ScriptedTools(),
        clock=clock or FakeClock(),
        on_barge_in=on_barge_in,
        greeting=greeting,
        silence_seconds=silence_seconds,
        answered_at=answered_at,
    )


async def run_call(
    orchestrator: CallOrchestrator,
    desk: FrontDesk,
    *,
    audio_in: AsyncIterator[bytes] | None = None,
    speaker: Callable[[bytes], Awaitable[None]] | None = None,
) -> CallRecord:
    with anyio.fail_after(WAIT):
        return await orchestrator.run(
            audio_in if audio_in is not None else caller_stays_on(),
            speaker or Speaker(),
            desk,
        )


class Timed:
    """Runs a call in the background so a test can move the fake clock."""

    def __init__(
        self,
        orchestrator: CallOrchestrator,
        desk: FrontDesk,
        *,
        audio_in: AsyncIterator[bytes] | None = None,
        speaker: Callable[[bytes], Awaitable[None]] | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.desk = desk
        self.audio_in = audio_in
        self.speaker = speaker
        self.records: list[CallRecord] = []

    async def __call__(self) -> None:
        self.records.append(
            await self.orchestrator.run(
                self.audio_in if self.audio_in is not None else caller_stays_on(),
                self.speaker or Speaker(),
                self.desk,
            )
        )


def call(call_id: str, name: str, arguments: dict[str, Any]) -> FunctionCall:
    return FunctionCall(call_id=call_id, name=name, arguments=arguments)


# --- Tool calls ---------------------------------------------------------------------------


async def test_tool_call_routed_and_result_returned(settings: Settings) -> None:
    slots = {"slots": [{"starts_at": "2027-01-12T10:00:00-05:00", "summary": "Tuesday 10 AM"}]}
    tools = ScriptedTools({"check_availability": [ToolReply(slots)]})
    session = FakeVoiceSession([call("c1", "check_availability", AVAILABILITY)])
    desk = FrontDesk(session)

    record = await run_call(make(session, settings, tools), desk)

    assert tools.calls == [(CALL_ID, "check_availability", AVAILABILITY)]
    assert session.function_results == [("c1", slots)]
    assert session.responded == [True]  # the agent goes on with the result
    assert record.outcome == "completed"
    assert record.call_id == CALL_ID
    assert record.channel == "browser"
    assert record.handoff is None
    assert desk.summaries == []
    assert session.closed


async def test_every_call_of_a_response_gets_a_result(settings: Settings) -> None:
    tools = ScriptedTools(
        {"check_availability": [ToolReply({"slots": []}), TAKEN], "book_appointment": [TAKEN]}
    )
    session = FakeVoiceSession(
        [
            call("c1", "check_availability", AVAILABILITY),
            call("c2", "check_availability", AVAILABILITY),
            call("c3", "book_appointment", BOOKING),
        ]
    )

    await run_call(make(session, settings, tools), FrontDesk(session))

    assert [call_id for call_id, _ in session.function_results] == ["c1", "c2", "c3"]
    assert session.responses == [MODEL_RESPONSE]
    assert session.conflicts == []


async def test_a_tool_that_raises_still_gets_a_result(settings: Settings) -> None:
    async def broken(call_id: int, name: str, arguments: dict[str, Any]) -> ToolReply:
        raise RuntimeError("database is down")

    session = FakeVoiceSession([call("c1", "check_availability", AVAILABILITY)])
    orchestrator = CallOrchestrator(
        session,
        settings,
        call_id=CALL_ID,
        channel="phone",
        tools=broken,
        clock=FakeClock(),
        greeting=None,
    )

    record = await run_call(orchestrator, FrontDesk(session))

    assert session.function_results == [("c1", {"error": GENERIC_ERROR})]
    assert record.outcome == "completed"


# --- Forced handoffs ----------------------------------------------------------------------


async def test_two_failures_same_tool_forces_handoff(settings: Settings) -> None:
    tools = ScriptedTools({"book_appointment": [NOT_VERIFIED, NOT_VERIFIED]})
    session = Script(
        [
            call("c1", "book_appointment", BOOKING),
            call("c2", "book_appointment", BOOKING),
            AgentTranscript(TRANSFER_LINE),
        ],
        hang=True,
    )
    desk = FrontDesk(session)

    record = await run_call(make(session, settings, tools), desk)

    # Both calls were answered before the handoff, so the session is never left waiting, and
    # the failing one asked for no response: the transfer line is the only one.
    assert session.function_results == [
        ("c1", NOT_VERIFIED.payload),
        ("c2", NOT_VERIFIED.payload),
    ]
    assert session.responded == [True, False]
    assert session.responses == [TRANSFER_LINE]
    assert session.conflicts == []
    assert desk.said_before_handoff == [TRANSFER_LINE]
    [summary] = desk.summaries
    assert summary.reason == "repeated_failure"
    assert summary.urgency == "routine"
    assert summary.what_was_tried == [
        "book_appointment: failed (The caller is not verified.)",
        "book_appointment: failed (The caller is not verified.)",
    ]
    assert summary.pending_appointment == "Booking a checkup at 2027-01-12T10:00:00-05:00"
    assert record.outcome == "handed_off"
    assert record.handoff == summary
    assert session.closed


async def test_after_a_handoff_no_result_starts_a_response_over_the_transfer_line(
    settings: Settings,
) -> None:
    # c2 fails for the second time and c3 came in the same response. c3 is answered while
    # the transfer line plays; asking for a response then would be rejected by the service.
    tools = ScriptedTools({"book_appointment": [NOT_VERIFIED, NOT_VERIFIED]})
    session = Script(
        [
            call("c1", "book_appointment", BOOKING),
            AgentTranscript("Sorry, let me try that again."),
            call("c2", "book_appointment", BOOKING),
            call("c3", "check_availability", AVAILABILITY),
            AgentTranscript(TRANSFER_LINE),
        ],
        hang=True,
    )
    session.wait_before[3] = session.spoken(TRANSFER_LINE)
    desk = FrontDesk(session)

    record = await run_call(make(session, settings, tools), desk)

    assert session.conflicts == []  # the service would have rejected a response
    assert session.cancels == 0
    assert session.responses == [MODEL_RESPONSE, TRANSFER_LINE]
    assert session.responded == [True, False, False]
    assert [name for _, name, _ in tools.calls] == ["book_appointment", "book_appointment"]
    assert record.outcome == "handed_off"


async def test_slot_taken_twice_is_relayed_not_handed_off(settings: Settings) -> None:
    tools = ScriptedTools({"book_appointment": [TAKEN, TAKEN]})
    session = FakeVoiceSession(
        [call("c1", "book_appointment", BOOKING), call("c2", "book_appointment", BOOKING)]
    )
    desk = FrontDesk(session)

    record = await run_call(make(session, settings, tools), desk)

    assert desk.summaries == []
    assert session.said == []
    assert record.outcome == "completed"


async def test_session_error_says_transfer_line_and_hands_off(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session = FakeVoiceSession([SessionError("The Voice Live connection was lost.")])
    desk = FrontDesk(session)

    record = await run_call(make(session, settings), desk)

    assert desk.said_before_handoff == [TRANSFER_LINE]
    [summary] = desk.summaries
    assert summary.reason == "service_error"
    assert summary.urgency == "routine"
    assert record.outcome == "handed_off"
    assert session.closed
    assert "service_error" in caplog.text


async def test_the_transfer_line_cuts_off_the_agent_mid_sentence(settings: Settings) -> None:
    session = Script([ResponseStarted(), AudioOut(b"\x01\x00"), SessionError("lost")], hang=True)
    desk = FrontDesk(session)
    clock = FakeClock()
    call_ = Timed(make(session, settings, clock=clock), desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            assert session.said == [TRANSFER_LINE]
            await clock.advance(10)  # the line is never heard back: hand off anyway

    assert session.cancels == 1
    assert session.conflicts == []
    assert call_.records[0].outcome == "handed_off"


async def test_handoff_goes_ahead_when_the_transfer_line_cannot_be_said(
    settings: Settings,
) -> None:
    class Mute(FakeVoiceSession):
        async def say(self, text: str) -> None:
            raise RuntimeError("The Voice Live session is not open.")

    session = Mute([SessionError("lost")])
    desk = FrontDesk(session)

    record = await run_call(make(session, settings), desk)

    assert [summary.reason for summary in desk.summaries] == ["service_error"]
    assert record.outcome == "handed_off"


async def test_lost_caller_audio_upload_hands_off_as_service_error(settings: Settings) -> None:
    class Deaf(Script):
        async def send_audio(self, pcm16: bytes) -> None:
            raise RuntimeError("The Voice Live session is not open.")

    session = Deaf([], hang=True)
    desk = FrontDesk(session)
    clock = FakeClock()
    call_ = Timed(
        make(session, settings, clock=clock),
        desk,
        audio_in=caller_stays_on((b"\x01\x00", b"\x02\x00")),
    )

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            assert session.said == [TRANSFER_LINE]
            await clock.advance(10)  # the line's audio never comes back; stop waiting for it

    assert [summary.reason for summary in desk.summaries] == ["service_error"]
    assert call_.records[0].outcome == "handed_off"


async def test_call_hands_off_before_the_time_limit(settings: Settings) -> None:
    clock = FakeClock()
    session = Script([], hang=True)
    desk = FrontDesk(session)
    call_ = Timed(make(session, settings, clock=clock), desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(259)
            assert session.said == []
            await clock.advance(1)  # the ring time, its grace and 15 s before the 300 s cap
            assert session.said == [TRANSFER_LINE]
            assert desk.summaries == []  # the line is still playing
            await clock.advance(10)

    [record] = call_.records
    [summary] = desk.summaries
    assert summary.reason == "time_limit"
    assert record.outcome == "handed_off"
    assert record.started_at == START
    assert record.duration_seconds == 270
    assert (record.ended_at - record.started_at).total_seconds() == 270
    assert session.closed


async def test_the_time_limit_counts_from_answering_not_from_the_media_connection(
    settings: Settings,
) -> None:
    # The call was answered at 0 s and its media connected 12 s later: the handoff and the
    # hard stop keep to the same instants as the watchdog, which counts from answering.
    clock = FakeClock()
    clock.jump(12)
    session = Script([], hang=True)
    desk = FrontDesk(session)
    call_ = Timed(make(session, settings, clock=clock, answered_at=0.0), desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(247)  # 259 s after answering
            assert session.said == []
            await clock.advance(1)  # 260 s after answering
            assert session.said == [TRANSFER_LINE]
            await clock.advance(10)

    [record] = call_.records
    [summary] = desk.summaries
    assert summary.reason == "time_limit"
    assert record.outcome == "handed_off"
    assert record.started_at == START  # when it was answered
    assert record.duration_seconds == 270
    assert (record.ended_at - record.started_at).total_seconds() == 270


async def test_the_hard_stop_counts_from_answering(settings: Settings) -> None:
    clock = FakeClock()
    clock.jump(12)
    session = Script([AudioOut(b"\x01\x00")], hang=True)
    desk = FrontDesk(session)

    async def stuck(pcm16: bytes) -> None:
        await anyio.sleep_forever()

    call_ = Timed(make(session, settings, clock=clock, answered_at=0.0), desk, speaker=stuck)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(248)
            await clock.advance(10)
            await clock.advance(29)  # 299 s after answering
            assert call_.records == []
            await clock.advance(1)

    [record] = call_.records
    assert record.outcome == "time_limit"
    assert record.duration_seconds == 300
    assert clock.monotonic() == 300


class EarlyWakeClock(FakeClock):
    """A clock whose sleeps may end a moment early, as real timers can."""

    async def sleep(self, seconds: float) -> None:
        await super().sleep(seconds - 0.001)


async def test_the_time_limit_handoff_starts_even_if_the_clock_wakes_early(
    settings: Settings,
) -> None:
    clock = EarlyWakeClock()
    session = Script([], hang=True)
    desk = FrontDesk(session)
    call_ = Timed(make(session, settings, clock=clock), desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(259.999)  # the watcher wakes just before the deadline
            assert session.said == [TRANSFER_LINE]
            await clock.advance(10)

    [summary] = desk.summaries
    assert summary.reason == "time_limit"
    assert call_.records[0].outcome == "handed_off"


async def test_call_hard_stops_at_max_call_seconds(settings: Settings) -> None:
    clock = FakeClock()
    session = Script([AudioOut(b"\x01\x00")], hang=True)
    desk = FrontDesk(session)

    async def stuck(pcm16: bytes) -> None:
        await anyio.sleep_forever()  # the caller's connection stopped taking audio

    call_ = Timed(make(session, settings, clock=clock), desk, speaker=stuck)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(260)
            await clock.advance(10)  # the line times out; the queued audio cannot drain
            assert call_.records == []
            await clock.advance(30)

    [record] = call_.records
    assert record.outcome == "time_limit"
    assert record.duration_seconds == 300
    assert record.handoff is not None
    assert record.handoff.reason == "time_limit"
    assert desk.summaries == []
    assert session.closed


# --- The front desk -----------------------------------------------------------------------


async def test_the_front_desk_rings_while_the_call_is_still_up(settings: Settings) -> None:
    clock = FakeClock()
    ringing = anyio.Event()
    session = Script([SessionError("lost"), AgentTranscript(TRANSFER_LINE)], hang=True)

    async def ring() -> None:
        ringing.set()
        await clock.sleep(20)

    async def caller() -> AsyncIterator[bytes]:
        await ringing.wait()
        yield b"\x05\x00"  # "hello?" while it rings: still reaches the agent
        await anyio.sleep_forever()

    desk = FrontDesk(session, ring=ring)
    call_ = Timed(make(session, settings, clock=clock), desk, audio_in=caller())

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            assert ringing.is_set()
            assert session.audio_sent == [b"\x05\x00"]
            await clock.advance(20)

    [record] = call_.records
    assert desk.session_open_while_ringing == [True]
    assert record.outcome == "handed_off"
    assert record.duration_seconds == 20
    assert session.closed


async def test_a_missed_handoff_takes_a_message(settings: Settings) -> None:
    hung_up = anyio.Event()
    tools = ScriptedTools()
    session = Script(
        [
            AudioOut(b"\x01\x00"),  # "Let me connect you."
            call("c1", "transfer_to_front_desk", ASKED_FOR_PERSON),
            ResponseStarted(),
            UserTranscript("Bo Chen, 212 555 0101, about my bill.", final=True),
            call("c2", "find_patient", {"full_name": "Bo Chen"}),
            AgentTranscript("Thank you, goodbye."),
        ],
        hang=True,
        signal_before={5: hung_up},
    )
    session.wait_before[2] = session.spoken(MESSAGE_LINE)
    desk = FrontDesk(session, answer="missed")

    record = await run_call(
        make(session, settings, tools), desk, audio_in=caller_leaves_after(hung_up)
    )

    assert session.said == [MESSAGE_LINE]
    assert tools.calls == []
    assert session.function_results == [
        ("c1", {"status": "transferring"}),
        ("c2", {"error": TAKE_A_MESSAGE}),
    ]
    assert session.responded == [False, True]  # the agent goes on taking the message
    assert ("caller", "Bo Chen, 212 555 0101, about my bill.") in [
        (turn.speaker, turn.text) for turn in record.transcript
    ]
    assert record.outcome == "missed_handoff"
    assert record.handoff == desk.summaries[0]
    assert record.handoff_reason == "asked_for_person"
    assert session.closed


async def test_an_emergency_caller_hears_about_911_before_the_desk_rings(
    settings: Settings,
) -> None:
    warning = f"{EMERGENCY_LINE} {TRANSFER_LINE}"
    session = Script(
        [call("c1", "transfer_to_front_desk", EMERGENCY), AgentTranscript(warning)],
        hang=True,
    )
    desk = FrontDesk(session, answer="missed")

    record = await run_call(
        make(session, settings),
        desk,
        audio_in=caller_leaves_after(session.spoken(MESSAGE_LINE)),
    )

    assert desk.said_before_handoff == [warning]
    assert session.said == [warning, MESSAGE_LINE]
    assert EMERGENCY_LINE == (
        "If this is severe, please call 911 or go to the nearest emergency room."
    )
    assert record.outcome == "missed_handoff"
    assert record.handoff is not None
    assert record.handoff.urgency == "urgent"


async def test_an_emergency_caller_hears_about_911_also_when_the_agent_announced_the_transfer(
    settings: Settings,
) -> None:
    session = Script(
        [
            AudioOut(b"\x01\x00"),  # "I'm connecting you."
            call("c1", "transfer_to_front_desk", EMERGENCY),
            AgentTranscript(EMERGENCY_LINE),
        ],
        hang=True,
    )
    desk = FrontDesk(session, answer="answered")

    await run_call(make(session, settings), desk)

    assert desk.said_before_handoff == [EMERGENCY_LINE]


async def test_the_caller_is_kept_company_while_the_desk_rings(settings: Settings) -> None:
    clock = FakeClock()
    session = Script(
        [
            AudioOut(b"\x01\x00"),  # "Let me connect you."
            call("c1", "transfer_to_front_desk", ASKED_FOR_PERSON),
            ResponseDone(),
            ResponseDone(),
        ],
        hang=True,
    )
    session.wait_before = {2 + n: session.spoken(line) for n, line in enumerate(HOLD_LINES)}
    desk = FrontDesk(session, answer="answered", ring=lambda: clock.sleep(12))
    call_ = Timed(make(session, settings, clock=clock), desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            for second in range(13):
                await clock.advance(1 if second else 0)

    assert session.said == list(HOLD_LINES)  # and nothing more once the desk has answered
    [record] = call_.records
    assert record.outcome == "handed_off"


async def test_a_missed_time_limit_handoff_ends_politely(settings: Settings) -> None:
    clock = FakeClock()
    session = Script([AgentTranscript(CLOSING_LINE)], hang=True)
    session.wait_before[0] = session.spoken(CLOSING_LINE)
    # The longest a ring can take: the app's backstop, when Call Automation never reports.
    longest_ring = settings.handoff_ring_seconds + HANDOFF_RING_GRACE_SECONDS
    desk = FrontDesk(session, answer="missed", ring=lambda: clock.sleep(longest_ring))
    call_ = Timed(make(session, settings, clock=clock), desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(260)
            await clock.advance(10)  # the transfer line times out: the desk rings
            await clock.advance(longest_ring)  # nobody picks up; the closing line is heard

    [record] = call_.records
    assert session.said == [TRANSFER_LINE, CLOSING_LINE]
    assert record.outcome == "missed_handoff"
    assert record.handoff_reason == "time_limit"
    assert record.duration_seconds == 295  # within the 300 s cap
    assert session.closed


async def test_taking_a_message_ends_with_the_closing_line_at_the_time_limit(
    settings: Settings,
) -> None:
    clock = FakeClock()
    session = Script(
        [AudioOut(b"\x01\x00"), call("c1", "transfer_to_front_desk", ASKED_FOR_PERSON)],
        hang=True,
    )
    desk = FrontDesk(session, answer="missed")
    call_ = Timed(make(session, settings, clock=clock), desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            assert session.said == [MESSAGE_LINE]
            await clock.advance(260)
            assert session.said == [MESSAGE_LINE, CLOSING_LINE]
            await clock.advance(10)

    [record] = call_.records
    assert record.outcome == "missed_handoff"
    assert record.duration_seconds == 270


async def test_taking_a_message_ends_when_the_session_ends(settings: Settings) -> None:
    session = Script(
        [
            AudioOut(b"\x01\x00"),
            call("c1", "transfer_to_front_desk", ASKED_FOR_PERSON),
            UserTranscript("Bo Chen, 212 555 0101.", final=True),
        ]
    )
    session.wait_before[2] = session.spoken(MESSAGE_LINE)
    desk = FrontDesk(session, answer="missed")

    record = await run_call(make(session, settings), desk)

    assert session.said == [MESSAGE_LINE]  # no closing line over a session that is gone
    assert record.outcome == "missed_handoff"
    assert record.transcript[-1].text == "Bo Chen, 212 555 0101."


async def test_the_hard_stop_ends_an_unanswered_ring_and_keeps_the_summary(
    settings: Settings,
) -> None:
    clock = FakeClock()
    session = Script([SessionError("lost"), AgentTranscript(TRANSFER_LINE)], hang=True)
    desk = FrontDesk(session, ring=anyio.sleep_forever)
    call_ = Timed(make(session, settings, clock=clock), desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(300)

    [record] = call_.records
    assert record.outcome == "time_limit"
    assert record.handoff_reason == "service_error"
    assert len(desk.summaries) == 1
    assert session.closed


async def test_caller_hanging_up_during_the_ring_stops_it(settings: Settings) -> None:
    ringing = anyio.Event()
    stopped: list[bool] = []
    session = Script([SessionError("lost"), AgentTranscript(TRANSFER_LINE)], hang=True)

    async def ring() -> None:
        ringing.set()
        try:
            await anyio.sleep_forever()
        finally:
            stopped.append(True)

    desk = FrontDesk(session, ring=ring)

    record = await run_call(make(session, settings), desk, audio_in=caller_leaves_after(ringing))

    assert stopped == [True]
    assert record.outcome == "missed_handoff"
    assert record.handoff_reason == "service_error"
    assert session.closed


async def test_caller_hanging_up_before_the_handoff_keeps_the_summary(
    settings: Settings,
) -> None:
    left = anyio.Event()
    session = Script(
        [SessionError("lost"), UserTranscript("Hello?", final=True)],
        hang=True,
        signal_before={1: left},
    )
    desk = FrontDesk(session)

    record = await run_call(make(session, settings), desk, audio_in=caller_leaves_after(left))

    assert desk.summaries == []  # nobody left to connect
    assert record.outcome == "missed_handoff"  # so the front desk can call back
    assert record.handoff is not None
    assert record.handoff.reason == "service_error"


# --- Model-initiated transfer -------------------------------------------------------------


async def test_model_transfer_call_produces_summary(settings: Settings) -> None:
    found = ToolReply(
        {"status": "found", "patient_id": 7, "identity_token": "identity-secret", "upcoming": []}
    )
    preview = ToolReply(
        {"confirm_token": "confirm-secret", "summary": "Move your checkup to Tuesday 10 AM"}
    )
    tools = ScriptedTools({"find_patient": [found], "move_appointment": [preview]})
    transfer = {
        "reason": "emergency",
        "summary": "Caller has a swollen jaw and wants to be seen today.",
        "urgency": "urgent",
    }
    session = FakeVoiceSession(
        [
            call("c1", "find_patient", {"full_name": "Ann  Lee", "date_of_birth": "1990-02-03"}),
            call("c2", "move_appointment", {"patient_id": 7, "appointment_id": 3}),
            AudioOut(b"\x01\x00"),  # "I'm connecting you to our front desk."
            call("c3", "transfer_to_front_desk", transfer),
        ]
    )
    desk = FrontDesk(session)

    record = await run_call(make(session, settings, tools), desk)

    assert [name for _, name, _ in tools.calls] == ["find_patient", "move_appointment"]
    assert session.function_results[-1] == ("c3", {"status": "transferring"})
    assert session.responded[-1] is False
    assert session.said == [EMERGENCY_LINE]  # the model announced the transfer itself
    [summary] = desk.summaries
    assert summary == HandoffSummary(
        reason="emergency",
        urgency="urgent",
        caller_name="Ann Lee",
        patient_id=7,
        caller_need="Caller has a swollen jaw and wants to be seen today.",
        what_was_tried=[
            "find_patient: found",
            "move_appointment: waiting for the caller to confirm",
        ],
        pending_appointment="Move your checkup to Tuesday 10 AM",
    )
    assert "secret" not in summary.model_dump_json()
    assert record.outcome == "handed_off"


@pytest.mark.parametrize(
    "before",
    [
        [],
        [AudioOut(b"\x01\x00"), SpeechStarted(), UserTranscript("A person!", final=True)],
    ],
    ids=["nothing said", "cut off by the caller"],
)
async def test_a_silent_model_transfer_gets_the_transfer_line(
    settings: Settings, before: list[VoiceEvent]
) -> None:
    session = FakeVoiceSession([*before, call("c1", "transfer_to_front_desk", ASKED_FOR_PERSON)])
    desk = FrontDesk(session)

    record = await run_call(make(session, settings), desk)

    assert desk.said_before_handoff == [TRANSFER_LINE]
    assert session.conflicts == []
    assert record.outcome == "handed_off"


async def test_invalid_transfer_arguments_get_an_error_and_count_as_failures(
    settings: Settings,
) -> None:
    session = Script(
        [
            call("c1", "transfer_to_front_desk", {"reason": "bored"}),
            call("c2", "transfer_to_front_desk", {}),
            AgentTranscript(TRANSFER_LINE),
        ],
        hang=True,
    )
    desk = FrontDesk(session)

    await run_call(make(session, settings), desk)

    errors = [output["error"] for _, output in session.function_results]
    assert all(
        error.startswith("Invalid arguments for transfer_to_front_desk:") for error in errors
    )
    assert "reason" in errors[0]
    assert "bored" not in errors[0]
    assert session.responded == [True, False]
    assert [summary.reason for summary in desk.summaries] == ["repeated_failure"]


async def test_tool_calls_during_a_handoff_are_answered_without_running(
    settings: Settings,
) -> None:
    tools = ScriptedTools()
    session = FakeVoiceSession(
        [SessionError("lost"), call("c1", "check_availability", AVAILABILITY)]
    )

    await run_call(make(session, settings, tools), FrontDesk(session))

    assert tools.calls == []
    [(call_id, output)] = session.function_results
    assert call_id == "c1"
    assert "front desk" in output["error"]
    assert session.responded == [False]


async def test_completed_change_clears_the_pending_appointment(settings: Settings) -> None:
    preview = ToolReply({"confirm_token": "t", "summary": "Cancel your checkup on Tuesday"})
    done = ToolReply({"appointment_id": 3, "status": "cancelled", "summary": "Cancelled"})
    registered = ToolReply({"patient_id": 9, "created": True, "identity_token": "x"})
    tools = ScriptedTools(
        {
            "register_patient": [registered],
            "cancel_appointment": [preview, done],
            "check_availability": [ToolReply({"slots": []})],
        }
    )
    session = FakeVoiceSession(
        [
            call("c0", "register_patient", {"full_name": "Bo Chen", "phone": "+1-212-555-0101"}),
            call("c1", "cancel_appointment", {"appointment_id": 3}),
            call("c2", "cancel_appointment", {"appointment_id": 3, "confirm_token": "t"}),
            call("c3", "check_availability", AVAILABILITY),
            call("c4", "transfer_to_front_desk", ASKED_FOR_PERSON),
        ]
    )
    desk = FrontDesk(session)

    await run_call(make(session, settings, tools), desk)

    [summary] = desk.summaries
    assert summary.pending_appointment is None
    assert summary.caller_name == "Bo Chen"
    assert summary.patient_id == 9
    assert summary.what_was_tried == [
        "register_patient: succeeded",
        "cancel_appointment: waiting for the caller to confirm",
        "cancel_appointment: succeeded",
        "check_availability: succeeded",
    ]


# --- Barge-in and playback ----------------------------------------------------------------


async def test_barge_in_drops_pending_audio(settings: Settings) -> None:
    forwarding = anyio.Event()  # the first chunk is on its way to the caller
    barge_in_handled = anyio.Event()
    session = Script(
        [
            AudioOut(b"a"),
            AudioOut(b"b"),
            AudioOut(b"c"),
            SpeechStarted(),
            ResponseStarted(),
            AudioOut(b"d"),
        ],
        wait_before={3: forwarding},
        signal_before={4: barge_in_handled},
    )
    played: list[bytes] = []

    async def slow_line(pcm16: bytes) -> None:
        if pcm16 == b"a":
            forwarding.set()
            await barge_in_handled.wait()
        played.append(pcm16)

    with anyio.fail_after(WAIT):
        await make(session, settings).run(caller_stays_on(), slow_line, FrontDesk(session))

    # "a" was already playing; "b" and "c" were queued when the caller spoke and are dropped.
    assert played == [b"a", b"d"]


async def test_a_barge_in_over_the_agent_is_reported_to_the_call_line(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session = Script(
        [
            SpeechStarted(),
            ResponseStarted(),
            AudioOut(b"a"),
            SpeechStarted(),
            SpeechStarted(),
            ResponseStarted(),
            AudioOut(b"b"),
        ]
    )
    stops: list[int] = []

    async def stop_audio() -> None:
        stops.append(len(stops))
        raise ConnectionError("the line is gone")  # reported, and the call goes on

    orchestrator = CallOrchestrator(
        session,
        settings,
        call_id=CALL_ID,
        channel="phone",
        tools=ScriptedTools(),
        clock=FakeClock(),
        on_barge_in=stop_audio,
        greeting=None,
    )
    with caplog.at_level(logging.WARNING):
        record = await run_call(orchestrator, FrontDesk(session))

    # Only a caller who speaks over the agent stops the audio the call line still holds.
    assert stops == [0]
    assert record.outcome == "completed"
    assert "stopping the agent's audio failed: ConnectionError" in caplog.text


async def test_late_audio_of_the_interrupted_response_is_dropped(settings: Settings) -> None:
    first_played = anyio.Event()
    session = Script(
        [
            ResponseStarted(),
            AudioOut(b"a"),
            SpeechStarted(),
            AudioOut(b"late"),  # sent before the service saw the caller speak
            ResponseStarted(),
            AudioOut(b"reply"),
        ],
        wait_before={2: first_played},
    )
    speaker = Speaker(on_play=first_played)

    await run_call(make(session, settings), FrontDesk(session), speaker=speaker)

    assert speaker.played == [b"a", b"reply"]


async def test_playback_keeps_at_most_a_fifth_of_a_second_ahead(settings: Settings) -> None:
    clock = FakeClock()
    chunks = [bytes([n]) * ONE_SECOND for n in (1, 2, 3)]
    session = FakeVoiceSession([AudioOut(chunk) for chunk in chunks])
    speaker = Speaker()
    call_ = Timed(make(session, settings, clock=clock), FrontDesk(session), speaker=speaker)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            assert speaker.played == chunks[:1]
            await clock.advance(0.5)
            assert speaker.played == chunks[:1]  # due 0.2 s before the first one ends
            await clock.advance(0.5)
            assert speaker.played == chunks[:2]
            await clock.advance(1)

    assert speaker.played == chunks
    assert call_.records[0].outcome == "completed"


async def test_a_barge_in_drops_audio_held_back_for_pacing(settings: Settings) -> None:
    clock = FakeClock()
    first_played = anyio.Event()
    chunks = [bytes([n]) * ONE_SECOND for n in (1, 2, 3)]
    session = Script(
        [
            ResponseStarted(),
            *(AudioOut(chunk) for chunk in chunks),
            SpeechStarted(),
            ResponseStarted(),
            AudioOut(b"reply"),
        ],
        wait_before={4: first_played},
    )
    speaker = Speaker(on_play=first_played)
    call_ = Timed(make(session, settings, clock=clock), FrontDesk(session), speaker=speaker)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            assert speaker.played == chunks[:1]
            await clock.advance(1)

    assert speaker.played == [chunks[0], b"reply"]


def test_output_queue_clear_reports_dropped_chunks() -> None:
    queue = OutputQueue()
    queue.put(b"a")
    queue.put(b"b")

    assert queue.clear() == 2
    assert queue.clear() == 0


async def test_output_queue_ignores_audio_after_close() -> None:
    queue = OutputQueue()
    queue.put(b"a")
    queue.close()
    queue.put(b"b")

    assert await queue.get() == b"a"
    assert await queue.get() is None


async def test_output_queue_is_drained_once_the_player_waits_for_more() -> None:
    queue = OutputQueue()
    queue.put(b"a")
    drained = anyio.Event()

    async def wait_drained() -> None:
        await queue.drained()
        drained.set()

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(wait_drained)
            await anyio.wait_all_tasks_blocked()
            assert await queue.get() == b"a"
            assert not drained.is_set()  # "a" is still being played
            tg.start_soon(queue.get)  # the player asks for more: nothing left
            await anyio.wait_all_tasks_blocked()
            assert drained.is_set()
            queue.close()


# --- Metrics ------------------------------------------------------------------------------


async def test_cost_and_latency_recorded(settings: Settings) -> None:
    priced = settings.model_copy(
        update={
            "voice_live_audio_input_usd_per_1m": Decimal("11"),
            "voice_live_audio_output_usd_per_1m": Decimal("22"),
            "voice_live_text_usd_per_1m": Decimal("0.66"),
        }
    )
    session = FakeVoiceSession(
        [
            UserTranscript("I'd like", final=False),
            UserTranscript("I'd like a cleaning.", final=True),
            TurnLatency(ms=300),
            AgentTranscript("Sure, which day?"),
            Usage(input_audio_tokens=1_000, output_audio_tokens=2_000, text_tokens=500),
            TurnLatency(ms=900),
            TurnLatency(ms=500),
            TurnLatency(ms=700),
            Usage(input_audio_tokens=234, output_audio_tokens=1_111, text_tokens=1_234),
        ]
    )

    record = await run_call(make(session, priced), FrontDesk(session))

    assert [(turn.speaker, turn.text) for turn in record.transcript] == [
        ("caller", "I'd like a cleaning."),
        ("agent", "Sure, which day?"),
    ]
    assert record.latency_ms_p50 == 500
    assert record.latency_ms_p95 == 900
    assert record.usage == TokenUsage(
        input_audio_tokens=1_234, output_audio_tokens=3_111, text_tokens=1_734
    )
    # 1234 * 11 + 3111 * 22 + 1734 * 0.66 = 13574 + 68442 + 1144.44 = 83160.44 per million
    assert record.cost_usd == Decimal("0.0832")


async def test_an_unpriced_call_records_no_cost_and_says_so_once(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    note_unpriced_calls.cache_clear()
    records = []
    for _ in range(2):
        session = FakeVoiceSession(
            [Usage(input_audio_tokens=10, output_audio_tokens=20, text_tokens=5)]
        )
        records.append(await run_call(make(session, settings), FrontDesk(session)))

    assert [record.cost_usd for record in records] == [None, None]  # not shown as $0
    assert records[0].latency_ms_p50 is None
    assert records[0].latency_ms_p95 is None
    assert caplog.text.count("prices are not set") == 1


@pytest.mark.parametrize(
    ("samples", "pct", "expected"),
    [([], 50, None), ([40], 95, 40), ([30, 10, 20], 50, 20), (list(range(1, 101)), 95, 95)],
)
def test_percentile_is_nearest_rank(samples: list[int], pct: int, expected: int | None) -> None:
    assert percentile(samples, pct) == expected


def test_call_cost_rounds_half_up_to_a_hundredth_of_a_cent(settings: Settings) -> None:
    priced = settings.model_copy(update={"voice_live_text_usd_per_1m": Decimal("1")})

    assert call_cost(TokenUsage(text_tokens=50), priced) == Decimal("0.0001")
    assert call_cost(TokenUsage(text_tokens=49), priced) == Decimal("0.0000")
    assert call_cost(TokenUsage(text_tokens=50), settings) is None  # no prices set


# --- Ending and cleanup -------------------------------------------------------------------


async def test_caller_hanging_up_ends_the_call(settings: Settings) -> None:
    session = Script([], hang=True)
    desk = FrontDesk(session)

    record = await run_call(
        make(session, settings), desk, audio_in=caller_says(b"\x01\x00", b"\x02\x00")
    )

    assert session.audio_sent == [b"\x01\x00", b"\x02\x00"]
    assert record.outcome == "completed"
    assert desk.summaries == []
    assert session.closed


async def test_a_call_that_is_ending_starts_no_handoff(settings: Settings) -> None:
    clock = FakeClock()
    session = FakeVoiceSession([AudioOut(b"\x01\x00")])  # the last words, then the end

    async def stuck(pcm16: bytes) -> None:
        await anyio.sleep_forever()

    desk = FrontDesk(session)
    call_ = Timed(make(session, settings, clock=clock), desk, speaker=stuck)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(260)  # the time-limit deadline passes during the playback
            assert session.said == []
            await clock.advance(40)

    [record] = call_.records
    assert record.handoff is None
    assert desk.summaries == []
    assert record.outcome == "time_limit"


async def test_duration_is_measured_before_the_session_is_closed(settings: Settings) -> None:
    clock = FakeClock()

    class SlowToClose(FakeVoiceSession):
        async def close(self) -> None:
            clock.jump(1.5)
            await super().close()

    session = SlowToClose([])

    record = await run_call(make(session, settings, clock=clock), FrontDesk(session))

    assert record.duration_seconds == 0
    assert record.ended_at == START
    assert session.closed


async def test_cancelled_call_still_closes_the_session(settings: Settings) -> None:
    session = Script([], hang=True)

    with anyio.move_on_after(0.05) as scope:
        await make(session, settings).run(caller_stays_on(), Speaker(), FrontDesk(session))

    assert scope.cancelled_caught
    assert session.closed


async def test_unexpected_failure_ends_the_call_as_an_error(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session = Script([AudioOut(b"\x01\x00")], hang=True)
    desk = FrontDesk(session)

    async def broken_line(pcm16: bytes) -> None:
        raise ConnectionResetError("caller socket for Ann Lee closed")

    record = await run_call(make(session, settings), desk, speaker=broken_line)

    assert record.outcome == "error"
    assert desk.summaries == []
    assert session.closed
    assert "ConnectionResetError" in caplog.text
    assert "Ann Lee" not in caplog.text


async def test_handoff_callback_failure_is_an_error(settings: Settings) -> None:
    session = FakeVoiceSession([SessionError("lost")])

    async def unreachable(summary: HandoffSummary) -> HandoffOutcome:
        raise RuntimeError("front desk offline")

    with anyio.fail_after(WAIT):
        record = await make(session, settings).run(caller_stays_on(), Speaker(), unreachable)

    assert record.outcome == "error"
    assert record.handoff is not None
    assert record.handoff.reason == "service_error"


async def test_logs_hold_no_personal_data(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    found = ToolReply({"status": "found", "patient_id": 7, "identity_token": "identity-secret"})
    tools = ScriptedTools({"find_patient": [found], "book_appointment": [NOT_VERIFIED] * 2})
    session = Script(
        [
            UserTranscript("This is Ann Lee, born March third.", final=True),
            call("c1", "find_patient", {"full_name": "Ann Lee", "date_of_birth": "1990-03-03"}),
            call("c2", "book_appointment", BOOKING),
            call("c3", "book_appointment", BOOKING),
            AgentTranscript(TRANSFER_LINE),
        ],
        hang=True,
    )

    record = await run_call(
        make(session, settings, tools),
        FrontDesk(session, answer="missed"),
        audio_in=caller_leaves_after(session.spoken(MESSAGE_LINE)),
    )

    assert record.outcome == "missed_handoff"
    assert "repeated_failure" in caplog.text
    assert "missed" in caplog.text
    for private in ("Ann Lee", "1990-03-03", "identity-secret", "March"):
        assert private not in caplog.text


async def test_failing_event_stream_hands_off_as_service_error(settings: Settings) -> None:
    class Broken(FakeVoiceSession):
        async def events(self) -> AsyncIterator[VoiceEvent]:
            raise RuntimeError("The Voice Live session is not open.")
            yield AudioOut(b"")  # makes this an async generator

    session = Broken([])
    desk = FrontDesk(session, answer="missed")

    record = await run_call(make(session, settings), desk)

    assert desk.said_before_handoff == [TRANSFER_LINE]
    assert session.said == [TRANSFER_LINE]  # no message can be taken without the session
    assert record.handoff_reason == "service_error"
    assert record.outcome == "missed_handoff"


async def test_failing_result_upload_hands_off_as_service_error(settings: Settings) -> None:
    class Unanswerable(FakeVoiceSession):
        async def send_function_result(
            self, call_id: str, output: dict[str, Any], *, respond: bool = True
        ) -> None:
            raise RuntimeError("The Voice Live session is not open.")

    tools = ScriptedTools({"check_availability": [ToolReply({"slots": []})]})
    session = Unanswerable([call("c1", "check_availability", AVAILABILITY)])
    desk = FrontDesk(session)

    record = await run_call(make(session, settings, tools), desk)

    assert record.handoff_reason == "service_error"


async def test_a_failing_close_does_not_lose_the_record(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    class Sticky(FakeVoiceSession):
        async def close(self) -> None:
            raise RuntimeError("already closed")

    session = Sticky([])

    record = await run_call(make(session, settings), FrontDesk(session))

    assert record.outcome == "completed"
    assert "closing the voice session failed: RuntimeError" in caplog.text


async def test_an_orchestrator_runs_one_call_only(settings: Settings) -> None:
    session = FakeVoiceSession([])
    orchestrator = make(session, settings)
    await run_call(orchestrator, FrontDesk(session))

    with pytest.raises(RuntimeError, match="one call only"):
        await run_call(orchestrator, FrontDesk(session))


async def test_system_clock_moves_forward() -> None:
    clock = SystemClock()
    before, wall = clock.monotonic(), clock.now()

    await clock.sleep(0)

    assert clock.monotonic() >= before
    assert wall.tzinfo is not None


# --- Ending the call ----------------------------------------------------------------------


async def test_the_agent_ends_the_call_after_its_goodbye_has_played(settings: Settings) -> None:
    session = Script(
        [
            AudioOut(b"\x01\x00"),
            AgentTranscript("Thank you for calling, goodbye."),
            call("c1", "end_call", {}),
        ],
        hang=True,
    )
    speaker = Speaker()

    record = await run_call(make(session, settings), FrontDesk(session), speaker=speaker)

    assert speaker.played == [b"\x01\x00"]  # the goodbye is heard before the call ends
    assert session.function_results == [("c1", {"status": "ending"})]
    assert session.responded == [False]
    assert record.outcome == "completed"
    assert record.handoff is None
    assert session.closed


async def test_a_silent_end_call_gets_the_goodbye_line(settings: Settings) -> None:
    """The model hangs up without a word: the call says goodbye before it ends."""
    session = Script(
        [
            AudioOut(b"\x01\x00"),  # an earlier answer, before the caller's last words
            SpeechStarted(),
            SpeechStopped(),
            UserTranscript("That's all, bye.", final=True),
            call("c1", "end_call", {}),
            *echo(GOODBYE_LINE),
        ],
        hang=True,
    )
    session.wait_before[5] = session.spoken(GOODBYE_LINE)

    record = await run_call(make(session, settings), FrontDesk(session))

    assert session.said == [GOODBYE_LINE]
    assert record.outcome == "completed"
    assert record.transcript[-1].text == GOODBYE_LINE
    assert session.conflicts == []


CHECKUP = "Checkup with Dr. Lee on Tuesday, January 12 at 10:00 AM"


@pytest.mark.parametrize(
    ("tool", "summary", "result"),
    [
        (
            "cancel_appointment",
            f"{CHECKUP} (cancelled)",
            "Your checkup with Dr. Lee on Tuesday, January 12 at 10:00 AM has been cancelled.",
        ),
        (
            "move_appointment",
            CHECKUP,
            "Your appointment has been moved. You now have your checkup with Dr. Lee on "
            "Tuesday, January 12 at 10:00 AM.",
        ),
        (
            "book_appointment",
            CHECKUP,
            "Your checkup with Dr. Lee on Tuesday, January 12 at 10:00 AM is booked.",
        ),
    ],
)
@pytest.mark.parametrize("last_words", [None, "Thank you for calling, goodbye."])
async def test_a_change_is_told_before_the_call_ends_when_the_agent_did_not_tell_it(
    settings: Settings, tool: str, summary: str, result: str, last_words: str | None
) -> None:
    line = f"{result} {GOODBYE_LINE}"
    words: list[VoiceEvent] = (
        [AudioOut(b"\x01\x00"), AgentTranscript(last_words)] if last_words else []
    )
    script = [
        SpeechStarted(),
        SpeechStopped(),
        UserTranscript("Yes, go ahead.", final=True),
        call("c1", tool, {"appointment_id": 3, "confirm_token": "t"}),
        *words,
        call("c2", "end_call", {}),
        *echo(line),
    ]
    session = Script(script, hang=True)
    session.wait_before[len(script) - len(echo(line))] = session.spoken(line)
    tools = ScriptedTools({tool: [ToolReply({"appointment_id": 3, "summary": summary})]})

    record = await run_call(make(session, settings, tools=tools), FrontDesk(session))

    assert session.said == [line]
    assert record.outcome == "completed"


async def test_a_change_the_agent_told_is_not_told_again(settings: Settings) -> None:
    """Also after a preview, which changes nothing yet."""
    session = Script(
        [
            call("c1", "cancel_appointment", {"appointment_id": 3, "confirm_token": "t"}),
            AudioOut(b"\x01\x00"),
            AgentTranscript("Your checkup on Tuesday has been canceled. Goodbye."),
            call("c2", "move_appointment", {"appointment_id": 4}),
            call("c3", "end_call", {}),
        ],
        hang=True,
    )
    preview = ToolReply({"confirm_token": "t", "summary": "Move the cleaning"})
    tools = ScriptedTools(
        {
            "cancel_appointment": [ToolReply({"summary": f"{CHECKUP} (cancelled)"})],
            "move_appointment": [preview],
        }
    )

    await run_call(make(session, settings, tools=tools), FrontDesk(session))

    assert session.said == []


async def test_a_message_taken_after_a_missed_handoff_ends_with_end_call(
    settings: Settings,
) -> None:
    session = Script(
        [
            AudioOut(b"\x01\x00"),  # "Let me connect you."
            call("c1", "transfer_to_front_desk", ASKED_FOR_PERSON),
            ResponseStarted(),
            UserTranscript("Bo Chen, 212 555 0101, about my bill.", final=True),
            AgentTranscript("Thank you, I will pass that on. Goodbye."),
            call("c2", "end_call", {}),
        ],
        hang=True,
    )
    session.wait_before[2] = session.spoken(MESSAGE_LINE)
    desk = FrontDesk(session, answer="missed")

    record = await run_call(make(session, settings), desk)

    assert session.said == [MESSAGE_LINE]
    assert session.function_results == [
        ("c1", {"status": "transferring"}),
        ("c2", {"status": "ending"}),
    ]
    assert record.outcome == "missed_handoff"
    assert record.handoff == desk.summaries[0]


async def test_ending_the_call_while_the_front_desk_rings_is_refused(settings: Settings) -> None:
    refused = anyio.Event()
    session = Script(
        [
            AudioOut(b"\x01\x00"),
            call("c1", "transfer_to_front_desk", ASKED_FOR_PERSON),
            call("c2", "end_call", {}),
            AgentTranscript("(after the refusal)"),
        ],
        hang=True,
        signal_before={3: refused},
    )
    desk = FrontDesk(session, answer="answered", ring=refused.wait)

    record = await run_call(make(session, settings), desk)

    assert ("c2", {"error": TRANSFERRING}) in session.function_results
    assert record.outcome == "handed_off"


@pytest.mark.parametrize(
    ("latencies", "expected"),
    [([], (None, None)), ([640], (640, 640)), ([300, 1200, 500, 900], (500, 1200))],
    ids=["no-timed-turn", "one-timed-turn", "four-timed-turns"],
)
def test_a_records_latency_percentiles_come_from_its_timed_turns(
    latencies: list[int], expected: tuple[int | None, int | None]
) -> None:
    """The record keeps its turns' latencies only: p50 and p95 are worked out from them, so
    the two can never disagree."""
    record = CallRecord(
        call_id=1,
        channel="browser",
        started_at=START,
        ended_at=START,
        duration_seconds=1.0,
        outcome="completed",
        handoff=None,
        transcript=[],
        usage=TokenUsage(),
        cost_usd=None,
        turn_latencies_ms=latencies,
    )

    assert (record.latency_ms_p50, record.latency_ms_p95) == expected
    assert "latency_ms_p50" not in CallRecord.model_fields


# --- The greeting and a silent caller -----------------------------------------------------

GREETING = "Thanks for calling. How can I help you today?"
TENTH_OF_A_SECOND = ONE_SECOND // 10


def echo(text: str, audio: bytes = bytes(TENTH_OF_A_SECOND)) -> list[VoiceEvent]:
    """The service playing a line the call said: its response, its audio and its words."""
    return [ResponseStarted(), AudioOut(audio), AgentTranscript(text)]


def caller_turn(text: str, reply: str) -> list[VoiceEvent]:
    """The caller says something and the model answers it."""
    return [
        SpeechStarted(),
        SpeechStopped(),
        UserTranscript(text, final=True),
        *echo(reply),
    ]


class SaidBeforeEvents(FakeVoiceSession):
    """Notes what the call had said by the time it first read the session's events."""

    said_before_events: list[str] | None = None

    async def events(self) -> AsyncIterator[VoiceEvent]:
        self.said_before_events = list(self.said)
        async for event in super().events():
            yield event


def test_the_greeting_names_the_clinic_and_says_when_the_call_may_be_recorded() -> None:
    assert greeting_line("Swanvik Dental Studio", recorded=False) == (
        "Thanks for calling Swanvik Dental Studio. I'm the clinic's virtual assistant. "
        "How can I help you today?"
    )
    assert greeting_line("Swanvik Dental Studio", recorded=True) == (
        "Thanks for calling Swanvik Dental Studio. I'm the clinic's virtual assistant, and "
        "this call may be recorded. How can I help you today?"
    )


async def test_the_call_opens_with_the_greeting_before_the_caller_speaks(
    settings: Settings,
) -> None:
    session = SaidBeforeEvents(
        [*echo(GREETING), *caller_turn("Hi, I need a cleaning.", "Of course.")]
    )

    record = await run_call(make(session, settings, greeting=GREETING), FrontDesk(session))

    assert session.said_before_events == [GREETING]
    assert session.responses == [GREETING]
    assert session.conflicts == []
    assert [(turn.speaker, turn.text) for turn in record.transcript] == [
        ("agent", GREETING),
        ("caller", "Hi, I need a cleaning."),
        ("agent", "Of course."),
    ]


async def test_without_a_greeting_the_call_says_nothing_first(settings: Settings) -> None:
    session = FakeVoiceSession(caller_turn("Hello?", "Hello, how can I help?"))

    await run_call(make(session, settings, greeting=None), FrontDesk(session))

    assert session.said == []


async def test_the_caller_can_cut_the_greeting_off(settings: Settings) -> None:
    clock = FakeClock()
    first_played = anyio.Event()
    chunks = [bytes([n]) * ONE_SECOND for n in (1, 2, 3)]
    session = Script(
        [
            ResponseStarted(),
            *(AudioOut(chunk) for chunk in chunks),
            SpeechStarted(),
            AudioOut(b"late"),  # of the greeting, sent before the service heard the caller
            UserTranscript("Sorry, I need to cancel.", final=True),
            ResponseStarted(),
            AudioOut(b"reply"),
        ]
    )
    session.wait_before = {0: session.spoken(GREETING), 4: first_played}
    stops: list[int] = []

    async def stop_audio() -> None:
        stops.append(len(stops))

    speaker = Speaker(on_play=first_played)
    orchestrator = make(session, settings, clock=clock, greeting=GREETING, on_barge_in=stop_audio)
    call_ = Timed(orchestrator, FrontDesk(session), speaker=speaker)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(1)

    assert session.said == [GREETING]
    assert stops == [0]
    assert speaker.played == [chunks[0], b"reply"]
    assert call_.records[0].outcome == "completed"


async def test_a_silent_caller_is_asked_once_then_the_call_ends(settings: Settings) -> None:
    clock = FakeClock()
    session = Script(
        [*echo(GREETING), *echo(REPROMPT_LINE), *echo(SILENCE_CLOSING_LINE)], hang=True
    )
    session.wait_before = {
        0: session.spoken(GREETING),
        3: session.spoken(REPROMPT_LINE),
        6: session.spoken(SILENCE_CLOSING_LINE),
    }
    desk = FrontDesk(session)
    orchestrator = make(
        session,
        settings,
        clock=clock,
        greeting=GREETING,
        silence_seconds=SILENCE_REPROMPT_SECONDS,
    )
    call_ = Timed(orchestrator, desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            # The greeting's 0.1 s of audio plays, then the silence is timed.
            await clock.advance(SILENCE_REPROMPT_SECONDS - 0.5)
            assert session.said == [GREETING]
            await clock.advance(1)
            assert session.said == [GREETING, REPROMPT_LINE]
            await clock.advance(SILENCE_REPROMPT_SECONDS - 0.5)
            assert session.said == [GREETING, REPROMPT_LINE]
            await clock.advance(1)
            assert session.said == [GREETING, REPROMPT_LINE, SILENCE_CLOSING_LINE]
            await clock.advance(1)

    [record] = call_.records
    assert record.outcome == "caller_silent"
    assert record.handoff is None
    assert desk.summaries == []  # nobody at the front desk is rung for a silent line
    assert record.transcript[-1].text == SILENCE_CLOSING_LINE
    assert session.conflicts == []
    assert session.closed


@pytest.mark.parametrize(
    ("words", "ended"),
    [
        ("You're welcome. Goodbye!", True),
        ("Bye, take care.", True),
        ("Anything else before I say goodbye?", False),
        ("Is there anything else?", False),
    ],
)
async def test_a_goodbye_without_end_call_ends_the_call_after_a_short_silence(
    settings: Settings, words: str, ended: bool
) -> None:
    """A model that says goodbye but never calls end_call must not leave the caller on an
    open line, asked whether they are still there."""
    clock = FakeClock()
    session = Script(caller_turn("That's all, thanks.", words), hang=True)
    orchestrator = make(session, settings, clock=clock, silence_seconds=SILENCE_REPROMPT_SECONDS)
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(GOODBYE_SILENCE_SECONDS + 1)
            assert bool(call_.records) is ended
            assert session.said == []
            tg.cancel_scope.cancel()

    if ended:
        assert call_.records[0].outcome == "completed"


async def test_a_caller_who_speaks_after_the_goodbye_keeps_the_call(settings: Settings) -> None:
    clock = FakeClock()
    more = anyio.Event()
    session = Script(
        [*caller_turn("Thanks.", "Goodbye!"), *caller_turn("Oh, one more thing.", "Of course?")],
        hang=True,
    )
    session.wait_before = {len(caller_turn("", "")): more}
    orchestrator = make(session, settings, clock=clock, silence_seconds=SILENCE_REPROMPT_SECONDS)
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(GOODBYE_SILENCE_SECONDS - 1)
            more.set()
            await clock.advance(0)
            await clock.advance(GOODBYE_SILENCE_SECONDS + 1)
            assert call_.records == []
            tg.cancel_scope.cancel()


async def test_caller_speech_restarts_the_silence_and_a_later_silence_is_asked_again(
    settings: Settings,
) -> None:
    clock = FakeClock()
    first_words, second_words = anyio.Event(), anyio.Event()
    session = Script(
        [
            *echo(GREETING),
            *caller_turn("Hello? Sorry, one moment.", "Take your time."),
            *echo(REPROMPT_LINE),
            *caller_turn("Yes, I'm here.", "Great. How can I help?"),
        ],
        hang=True,
    )
    session.wait_before = {
        0: session.spoken(GREETING),
        3: first_words,
        9: session.spoken(REPROMPT_LINE),
        12: second_words,
    }
    orchestrator = make(
        session,
        settings,
        clock=clock,
        greeting=GREETING,
        silence_seconds=SILENCE_REPROMPT_SECONDS,
    )
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(7)
            first_words.set()  # at 7 s, just before the re-prompt was due
            await clock.advance(0)
            await clock.advance(7.5)
            assert session.said == [GREETING]
            await clock.advance(1)
            assert session.said == [GREETING, REPROMPT_LINE]
            second_words.set()  # the caller answers the re-prompt
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            # A new silence: asked again, not ended.
            assert session.said == [GREETING, REPROMPT_LINE, REPROMPT_LINE]
            tg.cancel_scope.cancel()

    assert session.conflicts == []


async def test_a_caller_heard_only_by_their_transcript_also_counts_as_answering(
    settings: Settings,
) -> None:
    # A turn the service reports with a final transcript alone (as typed input does) is
    # still the caller answering the re-prompt.
    clock = FakeClock()
    answered = anyio.Event()
    session = Script(
        [
            *echo(GREETING),
            *echo(REPROMPT_LINE),
            UserTranscript("Yes, I'm here.", final=True),
            *echo("Great. How can I help?"),
        ],
        hang=True,
    )
    session.wait_before = {0: session.spoken(GREETING), 3: session.spoken(REPROMPT_LINE)}
    session.wait_before[6] = answered
    orchestrator = make(
        session,
        settings,
        clock=clock,
        greeting=GREETING,
        silence_seconds=SILENCE_REPROMPT_SECONDS,
    )
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            assert session.said == [GREETING, REPROMPT_LINE]
            answered.set()
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            # Asked again, not ended: the transcript was an answer.
            assert session.said == [GREETING, REPROMPT_LINE, REPROMPT_LINE]
            tg.cancel_scope.cancel()


async def test_a_late_transcript_does_not_end_the_callers_next_turn(settings: Settings) -> None:
    # The caller pauses, the service starts answering, and the caller goes on talking (a
    # new turn, which cuts the answer off). The first turn's transcript arrives while the
    # caller is still talking: the call must not take that as the end of their speech.
    clock = FakeClock()
    stopped = anyio.Event()
    session = Script(
        [
            SpeechStarted(),
            SpeechStopped(),
            ResponseStarted(),  # the service answers the pause
            SpeechStarted(),  # the caller goes on, cutting it off
            UserTranscript("I'd like to book", final=True),  # the first turn's words
            SpeechStopped(),
            *echo(REPROMPT_LINE),
        ],
        hang=True,
    )
    session.wait_before = {5: stopped, 6: session.spoken(REPROMPT_LINE)}
    orchestrator = make(session, settings, clock=clock, silence_seconds=SILENCE_REPROMPT_SECONDS)
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            assert session.said == []  # the caller is still talking
            stopped.set()
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            assert session.said == [REPROMPT_LINE]  # once they stop, silence is timed
            tg.cancel_scope.cancel()


async def test_a_response_that_starts_while_the_caller_talks_does_not_end_their_turn(
    settings: Settings,
) -> None:
    # A tool's result asks for a response; the caller starts talking before it starts.
    clock = FakeClock()
    stopped = anyio.Event()
    tools = ScriptedTools({"check_availability": [ToolReply({"slots": []})]})
    session = Script(
        [
            *echo(GREETING),
            call("c1", "check_availability", AVAILABILITY),
            SpeechStarted(),
            ResponseStarted(),  # the response the result asked for
            AudioOut(bytes(TENTH_OF_A_SECOND)),
            AgentTranscript("Let me check."),
            SpeechStopped(),
        ],
        hang=True,
    )
    session.wait_before = {0: session.spoken(GREETING), 8: stopped}
    orchestrator = make(
        session,
        settings,
        tools,
        clock=clock,
        greeting=GREETING,
        silence_seconds=SILENCE_REPROMPT_SECONDS,
    )
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            assert session.said == [GREETING]  # the caller is still talking
            stopped.set()
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            assert session.said == [GREETING, REPROMPT_LINE]
            tg.cancel_scope.cancel()


class SlowSay(Script):
    """A session whose `say` returns only once `returns` is set, so the line's own events
    can be handled before the send that asked for them returns."""

    def __init__(self, script: list[VoiceEvent], returns: anyio.Event) -> None:
        super().__init__(script, hang=True)
        self.returns = returns

    async def say(self, text: str) -> None:
        await super().say(text)
        await self.returns.wait()


async def test_a_line_that_ends_before_its_send_returns_is_not_still_running(
    settings: Settings,
) -> None:
    clock = FakeClock()
    heard = anyio.Event()
    # The trailing event only marks that the greeting's transcript has been handled.
    session = SlowSay([*echo(GREETING), SpeechStopped()], returns=heard)
    session.wait_before = {0: session.spoken(GREETING)}
    session.signal_before = {3: heard}
    orchestrator = make(
        session,
        settings,
        clock=clock,
        greeting=GREETING,
        silence_seconds=SILENCE_REPROMPT_SECONDS,
    )
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            assert session.said == [GREETING, REPROMPT_LINE]
            tg.cancel_scope.cancel()


class CannotSay(Script):
    """A session that cannot say any line; it notes each one it was asked to say."""

    def __init__(self, script: list[VoiceEvent]) -> None:
        super().__init__(script, hang=True)
        self.tried: list[str] = []

    async def say(self, text: str) -> None:
        self.tried.append(text)
        raise ConnectionError("the session is gone")


async def test_a_line_that_cannot_be_said_does_not_keep_the_call_responding(
    settings: Settings,
) -> None:
    clock = FakeClock()
    session = CannotSay([])
    orchestrator = make(
        session,
        settings,
        clock=clock,
        greeting=GREETING,
        silence_seconds=SILENCE_REPROMPT_SECONDS,
    )
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 1)
            # The greeting failed; the silence watch still runs and asks.
            assert session.tried == [GREETING, REPROMPT_LINE]
            tg.cancel_scope.cancel()


async def test_no_re_prompt_while_the_agent_is_still_talking(settings: Settings) -> None:
    clock = FakeClock()
    long_reply = bytes(ONE_SECOND * 20)
    session = Script([*caller_turn("Hi.", "x")[:4], AudioOut(long_reply)], hang=True)
    orchestrator = make(session, settings, clock=clock, silence_seconds=SILENCE_REPROMPT_SECONDS)
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(60)  # the response never finishes: no transcript comes
            assert session.said == []
            tg.cancel_scope.cancel()


async def test_silence_is_timed_from_the_end_of_the_agents_audio(settings: Settings) -> None:
    clock = FakeClock()
    session = Script(
        [*echo("A long answer.", audio=bytes(ONE_SECOND * 20)), *echo(REPROMPT_LINE)], hang=True
    )
    session.wait_before = {3: session.spoken(REPROMPT_LINE)}
    orchestrator = make(session, settings, clock=clock, silence_seconds=SILENCE_REPROMPT_SECONDS)
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            # At 19.9 s the last of the answer has been handed to the line, 0.1 s before it
            # ends: the silence counts from its end, at 20 s.
            await clock.advance(19.9)
            await clock.advance(SILENCE_REPROMPT_SECONDS + 0.05)
            assert session.said == []
            await clock.advance(0.1)
            assert session.said == [REPROMPT_LINE]
            tg.cancel_scope.cancel()


async def test_no_re_prompt_while_a_tool_runs(settings: Settings) -> None:
    clock = FakeClock()
    release = anyio.Event()

    async def slow_tool(call_id: int, name: str, arguments: dict[str, Any]) -> ToolReply:
        await release.wait()
        return ToolReply({"slots": []})

    session = Script([*echo(GREETING), call("c1", "check_availability", AVAILABILITY)], hang=True)
    session.wait_before = {0: session.spoken(GREETING)}
    orchestrator = CallOrchestrator(
        session,
        settings,
        call_id=CALL_ID,
        channel="phone",
        tools=slow_tool,
        clock=clock,
        greeting=GREETING,
        silence_seconds=SILENCE_REPROMPT_SECONDS,
    )
    call_ = Timed(orchestrator, FrontDesk(session))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(30)
            assert session.said == [GREETING]
            release.set()
            await clock.advance(0)
            # The result asked for a response, which has not started: still not silence.
            await clock.advance(30)
            assert session.said == [GREETING]
            tg.cancel_scope.cancel()


async def test_no_re_prompt_once_a_handoff_is_under_way(settings: Settings) -> None:
    clock = FakeClock()
    never = anyio.Event()
    session = Script(
        [
            *echo(GREETING),
            *caller_turn("Can I talk to a person?", "Sure, connecting you now."),
            call("t1", "transfer_to_front_desk", ASKED_FOR_PERSON),
        ],
        hang=True,
    )
    session.wait_before = {0: session.spoken(GREETING)}
    desk = FrontDesk(session, ring=never.wait)  # the desk keeps ringing
    orchestrator = make(
        session,
        settings,
        clock=clock,
        greeting=GREETING,
        silence_seconds=SILENCE_REPROMPT_SECONDS,
    )
    call_ = Timed(orchestrator, desk)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call_)
            await clock.advance(0)
            await clock.advance(40)
            assert REPROMPT_LINE not in session.said
            assert set(session.said) <= {GREETING, *HOLD_LINES}
            assert [summary.reason for summary in desk.summaries] == ["asked_for_person"]
            tg.cancel_scope.cancel()
