"""When the agent hands the call to the front desk without being asked: a pure decision.

The model asks for a handoff itself (`transfer_to_front_desk`) for emergencies, a caller who
wants a person, or a request it cannot help with. This module covers the cases where the
call orchestrator steps in instead: the voice service failed, the same tool keeps failing,
or the call is about to reach its time cap.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from receptionist.config import time_limit_margin
from receptionist.errors import PatientNotFound, RuleViolation, SlotUnavailable, WrongWeekday

type HandoffReason = Literal["repeated_failure", "service_error", "time_limit"]

FAILURES_BEFORE_HANDOFF = 2

# Tool errors that are answers to pass on to the caller, not failures: the time was taken, a
# rule forbids the change, no record matches, or the date was miscounted (the answer holds the
# right ones). The agent goes on from them, so they never count towards a repeated-failure
# handoff. Every other error kind (invalid arguments, an unverified caller, a bad confirm token,
# a missing appointment, an idempotency conflict, an unknown tool, an internal error) counts.
# Named from the classes, as tool replies name their error kind, so a rename stays in step.
RELAYED_OUTCOMES: frozenset[str] = frozenset(
    error.__name__ for error in (SlotUnavailable, RuleViolation, PatientNotFound, WrongWeekday)
)


@dataclass(frozen=True, slots=True)
class CallState:
    """What the policy looks at: time used against the cap (and the front desk's ring time,
    which the time-limit handoff must leave room for), tool failures per tool name, and
    whether the voice service reported an error."""

    elapsed_seconds: float
    max_call_seconds: int
    handoff_ring_seconds: int
    failures_by_tool: Mapping[str, int] = field(default_factory=dict)
    session_error: bool = False


def counts_as_failure(error_kind: str) -> bool:
    """Whether a tool error of this kind (an error class name, or `Internal`) counts."""
    return error_kind not in RELAYED_OUTCOMES


def handoff_deadline(max_call_seconds: int, handoff_ring_seconds: int) -> float:
    """Seconds into the call at which the time-limit handoff starts (never below 0)."""
    return float(max(0, max_call_seconds - time_limit_margin(handoff_ring_seconds)))


def should_force_handoff(state: CallState) -> HandoffReason | None:
    """The reason to hand off now, most serious first, or None to carry on."""
    if state.session_error:
        return "service_error"
    if any(count >= FAILURES_BEFORE_HANDOFF for count in state.failures_by_tool.values()):
        return "repeated_failure"
    deadline = handoff_deadline(state.max_call_seconds, state.handoff_ring_seconds)
    if state.elapsed_seconds >= deadline:
        return "time_limit"
    return None
