"""The live eval harness's parts that need no network: what it sends for each scenario, the
caller-turn event, latency, guarded scenario runs and the results file."""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import anyio
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine

from harness import live
from harness.database import OutsideHours
from harness.live import (
    LiveRow,
    LiveTextSession,
    LiveTurn,
    live_plan,
    live_settings,
    overall_latency,
    render_results,
    results_path,
    run_live,
    user_text_event,
)
from harness.scenario import GREETING_LINE, SCENARIO_DIR, Refs, load_scenarios, spoken_date
from receptionist.config import Settings
from receptionist.voice_session import (
    AgentTranscript,
    AudioOut,
    ResponseStarted,
    SpeechStarted,
    SpeechStopped,
    UserTranscript,
)

pytestmark = pytest.mark.anyio

TODAY = date(2027, 3, 1)  # a Monday


def plan_for(name: str) -> Any:
    [scenario] = load_scenarios(SCENARIO_DIR, names=[name])
    return live_plan(scenario, Refs(today=TODAY))


def test_caller_turns_go_in_order_with_their_references_resolved() -> None:
    plan = plan_for("existing_patient_books_cleaning")

    assert plan.skip is None
    assert [turn.text for turn in plan.turns][:2] == [
        "Hello, I'd like to schedule a cleaning.",
        "Maya Thornton, April 12th, 1988.",
    ]
    # day.4 from a Monday: Tuesday, Wednesday, Thursday, Friday.
    assert plan.turns[2] == LiveTurn(f"{spoken_date(date(2027, 3, 5))} if you have anything.")
    assert not any(turn.barge_in for turn in plan.turns)


def test_a_turn_spoken_over_the_agent_is_sent_as_a_barge_in() -> None:
    plan = plan_for("interrupts_mid_sentence")

    assert [turn.barge_in for turn in plan.turns] == [False, True, False, False, False]


def test_a_silent_caller_sends_nothing() -> None:
    assert plan_for("caller_silent_reprompt_then_end").turns == []


def test_a_scenario_that_needs_a_service_error_is_skipped() -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["service_error_transfer"])
    unflagged = scenario.model_copy(
        update={"live": scenario.live.model_copy(update={"skip": None})}
    )

    assert plan_for("service_error_transfer").skip
    assert live_plan(unflagged, Refs(today=TODAY)).skip == (
        "The script needs a service error, which a live session cannot make."
    )


def test_a_caller_turn_is_a_user_text_message() -> None:
    assert user_text_event("Hi there") == {
        "type": "conversation.item.create",
        "item": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Hi there"}],
        },
    }


class FakeConnection:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, event: Mapping[str, Any]) -> None:
        self.sent.append(dict(event))

    async def recv_bytes(self) -> bytes:
        await anyio.sleep_forever()
        return b""

    async def close(self) -> None:
        pass


async def test_a_barge_in_cancels_the_running_response_before_the_turn(
    settings: Settings,
) -> None:
    connection = FakeConnection()

    async def connect() -> FakeConnection:
        return connection

    session = LiveTextSession(settings, Refs(), connect=connect)
    await session.open()
    await session.send_text("First turn.")
    await session.send_text("Sorry, it's me again.", barge_in=True)

    kinds = [event["type"] for event in connection.sent]
    assert kinds == [
        "session.update",
        "conversation.item.create",
        "response.create",
        "response.cancel",  # the response asked for by the first turn is still running
        "conversation.item.create",
        "response.create",
    ]
    assert json.dumps(connection.sent[4]).count("Sorry, it's me again.") == 1


async def test_a_typed_barge_in_starts_and_ends_the_callers_speech(settings: Settings) -> None:
    # The call drops the agent's audio on the start, and times a later silence from the end.
    connection = FakeConnection()

    async def connect() -> FakeConnection:
        return connection

    session = LiveTextSession(settings, Refs(), connect=connect)
    await session.open()
    await session.send_text("Sorry, it's me again.", barge_in=True)

    assert list(session._injected) == [
        SpeechStarted(),
        SpeechStopped(),
        UserTranscript("Sorry, it's me again.", final=True),
    ]
    await session.close()


def rows() -> list[LiveRow]:
    return [
        LiveRow("books_a_visit", passed=True, latencies_ms=[900, 700], cost_usd=Decimal("0.0123")),
        LiveRow(
            "moves_a_visit",
            passed=False,
            failures=["tools called: expected [a | b], got []"],
            latencies_ms=[1500],
            cost_usd=Decimal("0.0100"),
        ),
        LiveRow("service_error", passed=True, skipped="Cannot be caused on demand."),
    ]


def test_latency_is_the_nearest_rank_percentile_over_every_turn_run() -> None:
    assert overall_latency(rows(), 50) == 900
    assert overall_latency(rows(), 95) == 1500
    assert overall_latency([LiveRow("none", passed=True)], 50) is None


def test_results_table_summarises_and_lists_every_scenario() -> None:
    text = render_results(date(2027, 3, 1), "gpt-realtime-mini", rows())

    assert text.startswith("# Live scenario results, 2027-03-01\n")
    assert "- Passed: 1 of 2 scenarios run (1 skipped)" in text
    assert "over 3 turns: p50 900 ms, p95 1500 ms" in text
    assert "- Cost: $0.0223 in all" in text
    assert "| books_a_visit | pass | 700 ms | 900 ms | 0.0123 |  |" in text
    assert (
        "| moves_a_visit | fail | 1500 ms | 1500 ms | 0.0100 | tools called: expected [a \\| b]"
        in text
    )
    assert "| service_error | skipped | - | - | - | Cannot be caused on demand. |" in text


def test_results_without_prices_say_so_instead_of_a_cost() -> None:
    text = render_results(date(2027, 3, 1), "m", [LiveRow("a", passed=True, latencies_ms=[5])])

    assert "- Cost: not priced (set the VOICE_LIVE_*_USD_PER_1M prices to record it)" in text
    assert "| a | pass | 5 ms | 5 ms | - |  |" in text


def test_long_notes_are_cut_to_fit_a_cell() -> None:
    row = LiveRow("a", passed=False, failures=["x" * 500])

    [line] = [line for line in render_results(TODAY, "m", [row]).splitlines() if "| a |" in line]

    assert line.endswith("… |")
    assert len(line) < 250


def test_results_file_is_named_by_date() -> None:
    assert results_path(Path("evals/results"), date(2027, 3, 1)) == Path(
        "evals/results/2027-03-01.md"
    )


class ScriptedConnection(FakeConnection):
    """A connection whose server messages the test releases one at a time."""

    def __init__(self) -> None:
        super().__init__()
        self._incoming, self._outgoing = anyio.create_memory_object_stream[bytes](16)

    def server(self, event: Mapping[str, Any]) -> None:
        self._incoming.send_nowait(json.dumps(event).encode())

    async def recv_bytes(self) -> bytes:
        return await self._outgoing.receive()

    async def close(self) -> None:
        self._incoming.close()
        self._outgoing.close()


def audio(response_id: str) -> dict[str, Any]:
    return {"type": "response.audio.delta", "response_id": response_id, "delta": "AAAA"}


def created(response_id: str) -> dict[str, Any]:
    return {"type": "response.created", "response": {"id": response_id}}


async def test_late_audio_of_a_cut_off_response_is_not_the_next_turns_latency(
    settings: Settings,
) -> None:
    connection = ScriptedConnection()

    async def connect() -> ScriptedConnection:
        return connection

    session = LiveTextSession(settings, Refs(), connect=connect)
    await session.open()
    events = aiter(session.events())

    async def next_audio() -> None:
        with anyio.fail_after(5):
            async for event in events:
                if isinstance(event, AudioOut):
                    return

    await session.send_text("First turn.")
    connection.server(created("r1"))
    connection.server(audio("r1"))
    await next_audio()
    assert len(session.latencies_ms) == 1

    await session.send_text("Sorry, it's me again.", barge_in=True)
    connection.server(audio("r1"))  # the cut-off response's audio, arriving late
    await next_audio()
    assert len(session.latencies_ms) == 1  # not counted as the new turn's first audio

    connection.server(created("r2"))
    connection.server(audio("r2"))
    await next_audio()
    assert len(session.latencies_ms) == 2
    await events.aclose()
    await session.close()


async def test_a_response_that_starts_while_the_turn_is_being_sent_is_the_turns(
    settings: Settings,
) -> None:
    # The service may answer `response.create` before the send returns to the harness.
    session: LiveTextSession

    class QuickConnection(FakeConnection):
        async def send(self, event: Mapping[str, Any]) -> None:
            await super().send(event)
            if event["type"] == "response.create":
                session._note(ResponseStarted())

    connection = QuickConnection()

    async def connect() -> QuickConnection:
        return connection

    session = LiveTextSession(settings, Refs(), connect=connect)
    await session.open()
    await session.send_text("First turn.")
    session._note(AudioOut(b"\x00\x00"))

    assert len(session.latencies_ms) == 1
    await session.close()


async def test_late_output_of_a_cut_off_response_is_not_the_turns_answer(
    settings: Settings,
) -> None:
    connection = FakeConnection()

    async def connect() -> FakeConnection:
        return connection

    session = LiveTextSession(settings, Refs(), connect=connect)
    await session.open()
    await session.send_text("Sorry, it's me again.", barge_in=True)

    session._note(AudioOut(b"\x00\x00"))  # the cut-off response's, arriving late
    session._note(AgentTranscript("Of course, I'd be happy to"))
    assert (session._speaking, session._replied) == (False, False)

    session._note(ResponseStarted())
    session._note(AudioOut(b"\x00\x00"))
    session._note(AgentTranscript("Thank you, Maya."))
    assert (session._speaking, session._replied) == (True, True)
    await session.close()


async def test_the_first_turn_waits_for_the_greeting(settings: Settings) -> None:
    # The call greets the caller before any turn: the agent has answered once the greeting
    # has been said and the line has gone quiet.
    session = LiveTextSession(settings, Refs())
    session._last_event_at = 0.0  # long quiet

    with anyio.move_on_after(0.3) as waited:
        await session.agent_answered()
    assert waited.cancelled_caught  # nothing said yet: still waiting

    session._note(AgentTranscript(GREETING_LINE))
    session._last_event_at = 0.0
    with anyio.fail_after(1):
        await session.agent_answered()


def test_scenario_settings_go_through_the_apps_validation(settings: Settings) -> None:
    assert live_settings(settings, {"max_call_seconds": 60}).max_call_seconds == 60
    with pytest.raises(ValidationError, match="max_call_seconds"):
        live_settings(settings, {"max_call_seconds": 30})  # no room for the handoff


async def test_a_scenario_that_fails_to_run_is_a_failed_row(settings: Settings) -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["hours_question"])
    # Nothing listens on port 1: preparing the database fails.
    unreachable = create_engine("postgresql+psycopg://evals@127.0.0.1:1/evals")

    row = await run_live(scenario, unreachable, settings)

    assert row == LiveRow(
        "hours_question", passed=False, failures=["the run failed: OperationalError"]
    )


async def test_a_scenario_that_runs_out_of_time_is_a_failed_row(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["hours_question"])

    async def stuck(*args: Any) -> LiveRow:
        raise TimeoutError

    monkeypatch.setattr(live, "_run_live", stuck)

    row = await run_live(scenario, create_engine("sqlite://"), settings)

    assert row.failures == ["the run failed: it ran out of time"]
    assert not row.passed


async def test_a_visit_that_would_fall_outside_opening_hours_now_is_skipped(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["move_within_24h_handoff"])

    def outside(*args: Any) -> int:
        raise OutsideHours("appointment 'maya_soon' would start outside opening hours")

    monkeypatch.setattr(live, "prepare", outside)

    row = await run_live(scenario, create_engine("sqlite://"), settings)

    assert row.passed
    assert row.skipped == (
        "Not at this time of day: appointment 'maya_soon' would start outside opening hours."
    )


async def test_the_live_run_writes_its_results_even_if_it_stops_part_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    import run  # evals/run.py

    calls = 0

    async def flaky(scenario: Any, engine: Any, settings: Any, caller: Any) -> LiveRow:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return LiveRow(scenario.name, passed=True, latencies_ms=[800])

    @contextmanager
    def no_database(url: str | None) -> Iterator[Any]:
        yield None

    monkeypatch.setattr(run, "run_live", flaky)
    monkeypatch.setattr(run, "eval_engine", no_database)
    monkeypatch.setattr(run, "load_settings", lambda: settings)
    scenarios = load_scenarios(SCENARIO_DIR, names=["hours_question", "accepted_insurance"])

    with pytest.raises(KeyboardInterrupt):
        await run.live(scenarios, None, tmp_path)

    [written] = list(tmp_path.glob("*.md"))
    text = written.read_text(encoding="utf-8")
    assert "| hours_question | pass |" in text
    assert "accepted_insurance" not in text
