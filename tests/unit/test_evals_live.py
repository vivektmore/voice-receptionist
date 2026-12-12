"""The live eval harness's parts that need no network: what it sends for each scenario, the
caller-turn event, and the results file."""

import json
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import anyio
import pytest

from harness.live import (
    LiveRow,
    LiveTextSession,
    LiveTurn,
    live_plan,
    overall_latency,
    render_results,
    results_path,
    user_text_event,
)
from harness.scenario import SCENARIO_DIR, Refs, load_scenarios, spoken_date
from receptionist.config import Settings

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
    assert plan_for("caller_silent").turns == []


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
