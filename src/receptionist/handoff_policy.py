"""When the agent hands the call to the front desk without being asked: a pure decision.

The model asks for a handoff itself (`transfer_to_front_desk`) for emergencies, a caller who
wants a person, or a request it cannot help with. This module covers the cases where the
call orchestrator steps in instead: the voice service failed, the same tool keeps failing,
or the call is about to reach its time cap.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

type HandoffReason = Literal["repeated_failure", "service_error", "time_limit"]

# Hand off this long before the hard cap, so the transfer line and the handoff fit in.
TIME_LIMIT_MARGIN_SECONDS = 20
FAILURES_BEFORE_HANDOFF = 2

# Tool errors that are answers to pass on to the caller, not failures: the time was taken, a
# rule forbids the change, or no record matches. The agent relays them and offers something
# else, so they never count towards a repeated-failure handoff. Every other error kind
# (invalid arguments, an unverified caller, a bad confirm token, a missing appointment, an
# idempotency conflict, an unknown tool, an internal error) counts.
RELAYED_OUTCOMES: frozenset[str] = frozenset(
    {"SlotUnavailable", "RuleViolation", "PatientNotFound"}
)


@dataclass(frozen=True, slots=True)
class CallState:
    """What the policy looks at: time used, tool failures per tool name, and whether the
    voice service reported an error."""

    elapsed_seconds: float
    max_call_seconds: int
    failures_by_tool: Mapping[str, int] = field(default_factory=dict)
    session_error: bool = False


def counts_as_failure(error_kind: str) -> bool:
    """Whether a tool error of this kind (an error class name, or `Internal`) counts."""
    return error_kind not in RELAYED_OUTCOMES


def handoff_deadline(max_call_seconds: int) -> float:
    """Seconds into the call at which the time-limit handoff starts."""
    return float(max(0, max_call_seconds - TIME_LIMIT_MARGIN_SECONDS))


def should_force_handoff(state: CallState) -> HandoffReason | None:
    """The reason to hand off now, most serious first, or None to carry on."""
    if state.session_error:
        return "service_error"
    if any(count >= FAILURES_BEFORE_HANDOFF for count in state.failures_by_tool.values()):
        return "repeated_failure"
    if state.elapsed_seconds >= handoff_deadline(state.max_call_seconds):
        return "time_limit"
    return None
