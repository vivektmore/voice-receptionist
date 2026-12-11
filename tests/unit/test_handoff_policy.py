"""When the agent must hand the call to the front desk on its own."""

import pytest

from receptionist.handoff_policy import (
    RELAYED_OUTCOMES,
    CallState,
    counts_as_failure,
    handoff_deadline,
    should_force_handoff,
)


def state(**changes: object) -> CallState:
    fields: dict[str, object] = {"elapsed_seconds": 30.0, "max_call_seconds": 300}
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


def test_time_limit_hands_off_twenty_seconds_before_the_cap() -> None:
    assert should_force_handoff(state(elapsed_seconds=279.9)) is None
    assert should_force_handoff(state(elapsed_seconds=280.0)) == "time_limit"


def test_service_error_outranks_the_other_reasons() -> None:
    worst = state(session_error=True, failures_by_tool={"find_patient": 2}, elapsed_seconds=299)

    assert should_force_handoff(worst) == "service_error"


def test_repeated_failure_outranks_the_time_limit() -> None:
    late = state(failures_by_tool={"find_patient": 2}, elapsed_seconds=290)

    assert should_force_handoff(late) == "repeated_failure"


@pytest.mark.parametrize(("max_call_seconds", "deadline"), [(300, 280), (60, 40), (15, 0)])
def test_handoff_deadline_never_goes_below_zero(max_call_seconds: int, deadline: int) -> None:
    assert handoff_deadline(max_call_seconds) == deadline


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


def test_relayed_outcomes_are_exactly_the_three_business_answers() -> None:
    assert frozenset({"SlotUnavailable", "RuleViolation", "PatientNotFound"}) == RELAYED_OUTCOMES
