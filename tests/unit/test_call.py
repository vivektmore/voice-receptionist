"""The call orchestrator, driven by a scripted voice session, scripted tools and a fake clock."""

import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import anyio
import pytest

from fakes.fake_clock import START, FakeClock
from fakes.fake_voice_session import FakeVoiceSession
from receptionist.call import (
    TRANSFER_LINE,
    CallOrchestrator,
    CallRecord,
    HandoffSummary,
    OutputQueue,
    SystemClock,
    TokenUsage,
    call_cost,
    percentile,
)
from receptionist.config import Settings
from receptionist.mcp_server import GENERIC_ERROR, ToolReply
from receptionist.voice_session import (
    AgentTranscript,
    AudioOut,
    FunctionCall,
    SessionError,
    SpeechStarted,
    TurnLatency,
    Usage,
    UserTranscript,
    VoiceEvent,
)

pytestmark = pytest.mark.anyio

CALL_ID = 42
WAIT = 5  # seconds of real time any test may take before it counts as hung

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


# --- Test doubles -------------------------------------------------------------------------


class ScriptedTools:
    """Answers each tool name with its replies in turn; records every call."""

    def __init__(self, replies: dict[str, list[ToolReply]] | None = None) -> None:
        self.replies = {name: list(answers) for name, answers in (replies or {}).items()}
        self.calls: list[tuple[int, str, dict[str, Any]]] = []

    async def __call__(self, call_id: int, name: str, arguments: dict[str, Any]) -> ToolReply:
        self.calls.append((call_id, name, arguments))
        return self.replies[name].pop(0)


class HangingSession(FakeVoiceSession):
    """Plays its script, then stays open with nothing more to say until cancelled."""

    async def events(self) -> AsyncIterator[VoiceEvent]:
        async for event in super().events():
            yield event
        await anyio.sleep_forever()


class GatedSession(FakeVoiceSession):
    """Holds event `i` back until `wait_before[i]` is set; sets `signal_before[i]` just before
    yielding it (which is after the event before it was handled)."""

    def __init__(
        self,
        script: list[VoiceEvent],
        *,
        wait_before: dict[int, anyio.Event],
        signal_before: dict[int, anyio.Event],
    ) -> None:
        super().__init__(script)
        self.wait_before = wait_before
        self.signal_before = signal_before

    async def events(self) -> AsyncIterator[VoiceEvent]:
        for index, event in enumerate(self.script):
            if index in self.wait_before:
                await self.wait_before[index].wait()
            if index in self.signal_before:
                self.signal_before[index].set()
            yield event


class FrontDesk:
    """Records each handoff, with what the agent had said by then."""

    def __init__(self, session: FakeVoiceSession) -> None:
        self.session = session
        self.summaries: list[HandoffSummary] = []
        self.said_before_handoff: list[str] = []

    async def __call__(self, summary: HandoffSummary) -> None:
        self.summaries.append(summary)
        self.said_before_handoff = list(self.session.said)


class Speaker:
    """The caller's earpiece: records the agent audio forwarded to it."""

    def __init__(self) -> None:
        self.played: list[bytes] = []

    async def __call__(self, pcm16: bytes) -> None:
        self.played.append(pcm16)


async def caller_stays_on(chunks: tuple[bytes, ...] = ()) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk
    await anyio.sleep_forever()


async def caller_says(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def make(
    session: FakeVoiceSession,
    settings: Settings,
    tools: ScriptedTools | None = None,
    clock: FakeClock | None = None,
) -> CallOrchestrator:
    return CallOrchestrator(
        session,
        settings,
        call_id=CALL_ID,
        channel="browser",
        tools=tools or ScriptedTools(),
        clock=clock or FakeClock(),
    )


async def run_call(
    orchestrator: CallOrchestrator,
    desk: FrontDesk,
    *,
    audio_in: AsyncIterator[bytes] | None = None,
    speaker: Speaker | None = None,
) -> CallRecord:
    with anyio.fail_after(WAIT):
        return await orchestrator.run(
            audio_in if audio_in is not None else caller_stays_on(),
            speaker or Speaker(),
            desk,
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


async def test_a_tool_that_raises_still_gets_a_result(settings: Settings) -> None:
    async def broken(call_id: int, name: str, arguments: dict[str, Any]) -> ToolReply:
        raise RuntimeError("database is down")

    session = FakeVoiceSession([call("c1", "check_availability", AVAILABILITY)])
    orchestrator = CallOrchestrator(
        session, settings, call_id=CALL_ID, channel="phone", tools=broken, clock=FakeClock()
    )

    record = await run_call(orchestrator, FrontDesk(session))

    assert session.function_results == [("c1", {"error": GENERIC_ERROR})]
    assert record.outcome == "completed"


# --- Forced handoffs ----------------------------------------------------------------------


async def test_two_failures_same_tool_forces_handoff(settings: Settings) -> None:
    tools = ScriptedTools({"book_appointment": [NOT_VERIFIED, NOT_VERIFIED]})
    session = HangingSession(
        [
            call("c1", "book_appointment", BOOKING),
            call("c2", "book_appointment", BOOKING),
            AgentTranscript(TRANSFER_LINE),
        ]
    )
    desk = FrontDesk(session)

    record = await run_call(make(session, settings, tools), desk)

    # Both calls were answered before the handoff, so the session is never left waiting.
    assert session.function_results == [
        ("c1", NOT_VERIFIED.payload),
        ("c2", NOT_VERIFIED.payload),
    ]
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
    class Deaf(HangingSession):
        async def send_audio(self, pcm16: bytes) -> None:
            raise RuntimeError("The Voice Live session is not open.")

    session = Deaf([])
    desk = FrontDesk(session)
    clock = FakeClock()
    orchestrator = make(session, settings, clock=clock)
    records: list[CallRecord] = []

    async def go() -> None:
        records.append(
            await orchestrator.run(caller_stays_on((b"\x01\x00", b"\x02\x00")), Speaker(), desk)
        )

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(go)
            await clock.advance(0)
            assert session.said == [TRANSFER_LINE]
            await clock.advance(10)  # the line's audio never comes back; stop waiting for it

    assert [summary.reason for summary in desk.summaries] == ["service_error"]
    assert records[0].outcome == "handed_off"


async def test_call_ends_at_time_limit(settings: Settings) -> None:
    clock = FakeClock()
    session = HangingSession([])
    desk = FrontDesk(session)
    orchestrator = make(session, settings, clock=clock)
    records: list[CallRecord] = []

    async def go() -> None:
        records.append(await orchestrator.run(caller_stays_on(), Speaker(), desk))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(go)
            await clock.advance(279)
            assert session.said == []
            await clock.advance(1)  # 20 s before the 300 s cap
            assert session.said == [TRANSFER_LINE]
            assert desk.summaries == []  # the line is still playing
            await clock.advance(10)

    [record] = records
    [summary] = desk.summaries
    assert summary.reason == "time_limit"
    assert record.outcome == "handed_off"
    assert record.started_at == START
    assert record.duration_seconds == 290
    assert (record.ended_at - record.started_at).total_seconds() == 290
    assert session.closed


async def test_call_hard_stops_at_max_call_seconds(settings: Settings) -> None:
    clock = FakeClock()
    session = HangingSession([AudioOut(b"\x01\x00")])
    desk = FrontDesk(session)
    orchestrator = make(session, settings, clock=clock)
    records: list[CallRecord] = []

    async def stuck(pcm16: bytes) -> None:
        await anyio.sleep_forever()  # the caller's connection stopped taking audio

    async def go() -> None:
        records.append(await orchestrator.run(caller_stays_on(), stuck, desk))

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as tg:
            tg.start_soon(go)
            await clock.advance(280)
            await clock.advance(10)  # the line times out; the queued audio cannot drain
            assert records == []
            await clock.advance(10)

    [record] = records
    assert record.outcome == "time_limit"
    assert record.duration_seconds == 300
    assert record.handoff is None
    assert desk.summaries == []
    assert session.closed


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
            call("c3", "transfer_to_front_desk", transfer),
        ]
    )
    desk = FrontDesk(session)

    record = await run_call(make(session, settings, tools), desk)

    assert [name for _, name, _ in tools.calls] == ["find_patient", "move_appointment"]
    assert session.function_results[-1] == ("c3", {"status": "transferring"})
    assert session.said == []  # the model told the caller itself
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


async def test_invalid_transfer_arguments_get_an_error_and_count_as_failures(
    settings: Settings,
) -> None:
    session = HangingSession(
        [
            call("c1", "transfer_to_front_desk", {"reason": "bored"}),
            call("c2", "transfer_to_front_desk", {}),
            AgentTranscript(TRANSFER_LINE),
        ]
    )
    desk = FrontDesk(session)

    await run_call(make(session, settings), desk)

    errors = [output["error"] for _, output in session.function_results]
    assert all(
        error.startswith("Invalid arguments for transfer_to_front_desk:") for error in errors
    )
    assert "reason" in errors[0]
    assert "bored" not in errors[0]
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
    transfer = {"reason": "asked_for_person", "summary": "Wants a person.", "urgency": "routine"}
    session = FakeVoiceSession(
        [
            call("c0", "register_patient", {"full_name": "Bo Chen", "phone": "+1-212-555-0101"}),
            call("c1", "cancel_appointment", {"appointment_id": 3}),
            call("c2", "cancel_appointment", {"appointment_id": 3, "confirm_token": "t"}),
            call("c3", "check_availability", AVAILABILITY),
            call("c4", "transfer_to_front_desk", transfer),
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


# --- Barge-in -----------------------------------------------------------------------------


async def test_barge_in_drops_pending_audio(settings: Settings) -> None:
    forwarding = anyio.Event()  # the first chunk is on its way to the caller
    barge_in_handled = anyio.Event()
    session = GatedSession(
        [
            AudioOut(b"a"),
            AudioOut(b"b"),
            AudioOut(b"c"),
            SpeechStarted(),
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


async def test_a_call_without_samples_has_no_latency_and_zero_cost(settings: Settings) -> None:
    session = FakeVoiceSession(
        [Usage(input_audio_tokens=10, output_audio_tokens=20, text_tokens=5)]
    )

    record = await run_call(make(session, settings), FrontDesk(session))

    assert record.latency_ms_p50 is None
    assert record.latency_ms_p95 is None
    assert record.cost_usd == Decimal("0.0000")  # no prices configured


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


# --- Ending and cleanup -------------------------------------------------------------------


async def test_caller_hanging_up_ends_the_call(settings: Settings) -> None:
    session = HangingSession([])
    desk = FrontDesk(session)

    record = await run_call(
        make(session, settings), desk, audio_in=caller_says(b"\x01\x00", b"\x02\x00")
    )

    assert session.audio_sent == [b"\x01\x00", b"\x02\x00"]
    assert record.outcome == "completed"
    assert desk.summaries == []
    assert session.closed


async def test_caller_hanging_up_during_a_handoff_skips_it(settings: Settings) -> None:
    session = HangingSession([SessionError("lost")])
    desk = FrontDesk(session)

    record = await run_call(make(session, settings), desk, audio_in=caller_says())

    assert record.outcome == "completed"
    assert desk.summaries == []


async def test_cancelled_call_still_closes_the_session(settings: Settings) -> None:
    session = HangingSession([])

    with anyio.move_on_after(0.05) as scope:
        await make(session, settings).run(caller_stays_on(), Speaker(), FrontDesk(session))

    assert scope.cancelled_caught
    assert session.closed


async def test_unexpected_failure_ends_the_call_as_an_error(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session = HangingSession([AudioOut(b"\x01\x00")])
    desk = FrontDesk(session)

    async def broken_line(pcm16: bytes) -> None:
        raise ConnectionResetError("caller socket for Ann Lee closed")

    record = await run_call(make(session, settings), desk, speaker=broken_line)  # type: ignore[arg-type]

    assert record.outcome == "error"
    assert desk.summaries == []
    assert session.closed
    assert "ConnectionResetError" in caplog.text
    assert "Ann Lee" not in caplog.text


async def test_handoff_callback_failure_is_an_error(settings: Settings) -> None:
    session = FakeVoiceSession([SessionError("lost")])

    async def unreachable(summary: HandoffSummary) -> None:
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
    session = HangingSession(
        [
            UserTranscript("This is Ann Lee, born March third.", final=True),
            call("c1", "find_patient", {"full_name": "Ann Lee", "date_of_birth": "1990-03-03"}),
            call("c2", "book_appointment", BOOKING),
            call("c3", "book_appointment", BOOKING),
            AgentTranscript(TRANSFER_LINE),
        ]
    )

    await run_call(make(session, settings, tools), FrontDesk(session))

    assert "repeated_failure" in caplog.text
    for private in ("Ann Lee", "1990-03-03", "identity-secret", "March"):
        assert private not in caplog.text


async def test_failing_event_stream_hands_off_as_service_error(settings: Settings) -> None:
    class Broken(FakeVoiceSession):
        async def events(self) -> AsyncIterator[VoiceEvent]:
            raise RuntimeError("The Voice Live session is not open.")
            yield AudioOut(b"")  # makes this an async generator

    session = Broken([])
    desk = FrontDesk(session)

    record = await run_call(make(session, settings), desk)

    assert desk.said_before_handoff == [TRANSFER_LINE]
    assert record.handoff_reason == "service_error"


async def test_failing_result_upload_hands_off_as_service_error(settings: Settings) -> None:
    class Unanswerable(FakeVoiceSession):
        async def send_function_result(self, call_id: str, output: dict[str, Any]) -> None:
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
