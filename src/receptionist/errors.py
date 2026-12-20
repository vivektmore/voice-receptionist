"""Domain errors raised by the clinic tools.

Each carries a `message` that is safe to show the agent (no internals, no personal data);
the server maps these to tool errors in one place.
"""

from receptionist.scheduling import RuleResult

_RULE_MESSAGES: dict[RuleResult, str] = {
    "outside_hours": "That time is outside clinic hours.",
    "beyond_horizon": "Appointments can be booked at most eight weeks ahead.",
    "in_past": "That time has already passed.",
    "day_passed": "That date has already passed. The caller means one to come: check its year.",
    "within_24h": "Appointments less than 24 hours away can only be changed by the front desk.",
    "unavailable": "That time is not available.",
}


class DomainError(Exception):
    """A tool call that the clinic's rules or data do not allow."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class SlotUnavailable(DomainError):
    def __init__(self) -> None:
        super().__init__(_RULE_MESSAGES["unavailable"])


class RuleViolation(DomainError):
    def __init__(self, reason: RuleResult) -> None:
        super().__init__(_RULE_MESSAGES.get(reason, "That change is not allowed."))
        self.reason = reason


class PatientNotFound(DomainError):
    def __init__(self) -> None:
        super().__init__("No patient record matches.")


class AppointmentNotFound(DomainError):
    def __init__(self) -> None:
        super().__init__("No booked appointment matches.")


class IdentityNotVerified(DomainError):
    def __init__(self) -> None:
        super().__init__(
            "The caller is not verified for this patient; confirm their full name and date of "
            "birth with find_patient first."
        )


class InvalidConfirmToken(DomainError):
    def __init__(self) -> None:
        super().__init__(
            "The confirmation is invalid or has expired; ask the caller to confirm again."
        )


class IdempotencyConflict(DomainError):
    def __init__(self) -> None:
        super().__init__("That request key was already used for a different booking.")


class InvalidArguments(DomainError):
    """A tool call whose arguments do not fit its schema; `message` names the fields at fault
    and never repeats the values given."""


class UnknownTool(DomainError):
    def __init__(self, name: str) -> None:
        super().__init__(f"Unknown tool: {name}")
