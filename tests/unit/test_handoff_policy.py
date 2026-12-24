"""When the agent must hand the call to the front desk on its own."""

import pytest

from receptionist.config import HANDOFF_RING_GRACE_SECONDS
from receptionist.errors import PatientNotFound, RuleViolation, SlotUnavailable, WrongWeekday
from receptionist.handoff_policy import (
    RELAYED_OUTCOMES,
    CallState,
    counts_as_failure,
    handoff_deadline,
    should_force_handoff,
    time_limit_margin,
)


def state(**changes: object) -> CallState:
    fields: dict[str, object] = {
        "elapsed_seconds": 30.0,
        "max_call_seconds": 300,
        "handoff_ring_seconds": 20,
    }
    fields.update(changes)
    return CallState(**fields)  # type: ignore[arg-type]


def test_a_calm_call_keeps_going() -> None:
    assert should_force_handoff(state()) is None


def test_one_failure_is_not_enough() -> None:
    assert should_force_handoff(state(failures_by_tool={"book_appointment": 1})) is None


def test_failures_of_different_tools_do_not_add_up() -> None:
    failures = {"book_appointment": 1, "find_patient": 1}

    assert should_force_handoff(state(failures_by_tool=failures)) is None


def test_same_tool_failing_twice_hands_off() -> None:
    failures = {"find_patient": 1, "book_appointment": 2}

    assert should_force_handoff(state(failures_by_tool=failures)) == "repeated_failure"


def test_session_error_hands_off() -> None:
    assert should_force_handoff(state(session_error=True)) == "service_error"


def test_time_limit_hands_off_a_ring_its_grace_and_fifteen_seconds_before_the_cap() -> None:
    assert should_force_handoff(state(elapsed_seconds=259.9)) is None
    assert should_force_handoff(state(elapsed_seconds=260.0)) == "time_limit"


def test_a_longer_ring_hands_off_earlier() -> None:
    assert should_force_handoff(state(elapsed_seconds=239.9, handoff_ring_seconds=40)) is None
    assert should_force_handoff(state(elapsed_seconds=240, handoff_ring_seconds=40)) == (
        "time_limit"
    )


def test_the_margin_leaves_room_for_the_longest_ring_and_two_short_lines() -> None:
    # The ring, the app's grace for Call Automation's word on it, and 15 s for the lines.
    assert HANDOFF_RING_GRACE_SECONDS == 5
    assert time_limit_margin(20) == 40
    assert time_limit_margin(45) == 65


def test_service_error_outranks_the_other_reasons() -> None:
    worst = state(session_error=True, failures_by_tool={"find_patient": 2}, elapsed_seconds=299)

    assert should_force_handoff(worst) == "service_error"


def test_repeated_failure_outranks_the_time_limit() -> None:
    late = state(failures_by_tool={"find_patient": 2}, elapsed_seconds=290)

    assert should_force_handoff(late) == "repeated_failure"


@pytest.mark.parametrize(("max_call_seconds", "deadline"), [(300, 260), (60, 20), (30, 0)])
def test_handoff_deadline_never_goes_below_zero(max_call_seconds: int, deadline: int) -> None:
    assert handoff_deadline(max_call_seconds, handoff_ring_seconds=20) == deadline


@pytest.mark.parametrize("kind", sorted(RELAYED_OUTCOMES))
def test_outcomes_the_agent_relays_to_the_caller_are_not_failures(kind: str) -> None:
    assert not counts_as_failure(kind)


@pytest.mark.parametrize(
    "kind",
    [
        "InvalidArguments",
        "IdentityNotVerified",
        "InvalidConfirmToken",
        "AppointmentNotFound",
        "IdempotencyConflict",
        "UnknownTool",
        "Internal",
    ],
)
def test_other_errors_count_as_failures(kind: str) -> None:
    assert counts_as_failure(kind)


def test_relayed_outcomes_are_exactly_the_answers_the_agent_can_go_on_from() -> None:
    # Named after the error classes, as tool replies name their error kind.
    relayed = (SlotUnavailable, RuleViolation, PatientNotFound, WrongWeekday)

    assert frozenset(error.__name__ for error in relayed) == RELAYED_OUTCOMES
