"""The clinic tools the agent calls: availability, patients and appointments.

Every tool has the shape `(session, settings, call_id, req) -> result` and runs inside the
caller's unit of work; `call_id` is None for calls that do not come from a phone or browser
call. `now` is a keyword for tests; it defaults to the current time. The work itself is in
`appointments`, `changes` and `patients`, which apply the rules in `scheduling`.

Identity: a caller is matched by full name and birth date before any booking or change.
`find_patient` (exactly one match) and `register_patient` return an identity token for that
patient in this call; book, move and cancel require it with the same patient_id, and treat
another patient's appointment as not found. Caller ID never stands in for it.

Audit: each call writes exactly one `audit_log` row. The operation runs in a savepoint, so
when it raises a `DomainError` its own writes are undone, the row is still written with
status `error:<ErrorName>`, and the error is re-raised. Callers must commit despite domain
errors for that row to persist: `run_tool` does. Any other exception rolls back the whole unit
of work, its row included; the caller then writes one `error:Internal` row with
`record_failure`. Audit args hold ids (including the patient
matched or registered and the appointment booked), times and request keys, never names,
birth dates, phone numbers, identity tokens or confirm tokens.

Idempotency: a booking stores its key, and repeating it returns the same appointment. Move
and cancel are idempotent by state: repeating a confirmed move or cancel finds the change
already made and returns the appointment without writing. Registering an existing name and
birth date returns that patient.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from receptionist import appointments, changes, patients
from receptionist.config import Settings
from receptionist.db import AuditLog, session_scope
from receptionist.errors import DomainError
from receptionist.models import (
    AppointmentOut,
    Availability,
    AvailabilityRequest,
    BookRequest,
    CancelRequest,
    FindPatientRequest,
    MoveRequest,
    PatientMatch,
    PatientOut,
    Preview,
    RegisterPatientRequest,
)


def run_tool[T](engine: Engine, tool: Callable[[Session], T]) -> T:
    """Run one tool call as one unit of work, keeping its audit row when it fails.

    A `DomainError` is re-raised only after the transaction has committed. Callers (the MCP
    server, the call orchestrator) must call every tool through this, or a failed call's
    audit row is rolled back with it. With `call_id` None (MCP), identity and confirm tokens
    are not tied to a phone call: one issued in any such session is accepted in another until
    it expires.
    """
    with session_scope(engine) as session:
        try:
            return tool(session)
        except DomainError as exc:
            failure = exc
    raise failure


def check_availability(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: AvailabilityRequest,
    *,
    now: datetime | None = None,
) -> Availability:
    """Up to five free slots, nearest first; if the day has none, the next days' slots."""
    args = {
        "type_code": req.type_code,
        "day": req.day.isoformat(),
        "weekday": req.weekday,
        "provider": req.provider_name,
    }
    return audited(
        session,
        call_id,
        "check_availability",
        args,
        lambda: appointments.availability(session, req, _at(now)),
    )


def find_patient(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: FindPatientRequest,
    *,
    now: datetime | None = None,
) -> PatientMatch:
    """Match on full name and birth date; a phone number only tells namesakes apart."""
    args = {"phone_given": req.phone is not None}
    return audited(
        session,
        call_id,
        "find_patient",
        args,
        lambda: patients.find(session, settings, call_id, req, _at(now)),
        outcome=lambda match: {} if match.patient_id is None else {"patient_id": match.patient_id},
    )


def register_patient(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: RegisterPatientRequest,
    *,
    now: datetime | None = None,
) -> PatientOut:
    """Add a new patient; an existing name and birth date returns that patient."""
    args = {"idempotency_key": req.idempotency_key}
    return audited(
        session,
        call_id,
        "register_patient",
        args,
        lambda: patients.register(session, settings, call_id, req, _at(now)),
        outcome=lambda patient: {"patient_id": patient.patient_id, "created": patient.created},
    )


def book_appointment(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: BookRequest,
    *,
    now: datetime | None = None,
) -> AppointmentOut:
    """Book a visit for the patient the identity token was issued for."""
    args = {
        "patient_id": req.patient_id,
        "type_code": req.type_code,
        "starts_at": _iso(req.starts_at),
        "provider_id": req.provider_id,
        "idempotency_key": req.idempotency_key,
    }
    return audited(
        session,
        call_id,
        "book_appointment",
        args,
        lambda: appointments.book(session, settings, call_id, req, _at(now)),
        outcome=lambda booked: {"appointment_id": booked.appointment_id},
    )


def move_appointment(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: MoveRequest,
    *,
    now: datetime | None = None,
) -> Preview | AppointmentOut:
    """Without a token: a preview to read back. With the preview's token: the move."""
    args = {
        "patient_id": req.patient_id,
        "appointment_id": req.appointment_id,
        "new_starts_at": _iso(req.new_starts_at),
        "confirmed": req.confirm_token is not None,
        "idempotency_key": req.idempotency_key,
    }
    return audited(
        session,
        call_id,
        "move_appointment",
        args,
        lambda: changes.move(session, settings, call_id, req, _at(now)),
    )


def cancel_appointment(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: CancelRequest,
    *,
    now: datetime | None = None,
) -> Preview | AppointmentOut:
    """Without a token: a preview to read back. With the preview's token: the cancellation."""
    args = {
        "patient_id": req.patient_id,
        "appointment_id": req.appointment_id,
        "confirmed": req.confirm_token is not None,
        "idempotency_key": req.idempotency_key,
    }
    return audited(
        session,
        call_id,
        "cancel_appointment",
        args,
        lambda: changes.cancel(session, settings, call_id, req, _at(now)),
    )


def call_key(session: Session, call_id: int, tool: str, arguments: dict[str, Any]) -> str:
    """The idempotency key of a request made on a call: the same for the same request, so an
    agent that repeats itself changes nothing twice. A move or cancellation in between makes it
    a new one: the caller may want the time they gave up back."""
    changes_made = session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.call_id == call_id,
            AuditLog.tool.in_(("move_appointment", "cancel_appointment")),
            AuditLog.result_status == "ok",
        )
    )
    asked = {name: value for name, value in arguments.items() if not name.endswith("_token")}
    request = json.dumps([tool, changes_made, asked], sort_keys=True, default=str)
    return f"call-{call_id}-{hashlib.sha256(request.encode()).hexdigest()[:32]}"


# The width of `audit_log.tool`; an unknown tool's name is cut to fit.
_TOOL_COLUMN = 64


def reject_unknown_tool(session: Session, call_id: int | None, tool: str) -> None:
    """Write the audit row for a call to a tool that does not exist. Records only the name
    asked for (cut to fit), never the arguments given."""
    _audit(session, call_id, tool[:_TOOL_COLUMN], {}, "error:UnknownTool")


def record_failure(engine: Engine, call_id: int | None, tool: str) -> None:
    """Write the audit row for a call that failed unexpectedly, in a unit of work of its own,
    after the call's own unit of work (and its row) rolled back. Records no arguments."""
    with session_scope(engine) as session:
        _audit(session, call_id, tool[:_TOOL_COLUMN], {}, "error:Internal")


def reject_arguments(session: Session, call_id: int | None, tool: str, fields: list[str]) -> None:
    """Write the audit row for a call whose arguments failed validation, so that every call
    has one. Records the names of the fields at fault, never their values."""
    _audit(session, call_id, tool, {"invalid_fields": fields}, "error:InvalidArguments")


def audited[T](
    session: Session,
    call_id: int | None,
    tool: str,
    args: dict[str, Any],
    operation: Callable[[], T],
    *,
    outcome: Callable[[T], dict[str, Any]] | None = None,
) -> T:
    """Run `operation` in a savepoint and write its one audit row, also when it fails.

    `outcome` adds ids from a successful result to the row's args (never personal data).
    """
    try:
        with session.begin_nested():
            result = operation()
    except DomainError as exc:
        _audit(session, call_id, tool, args, f"error:{type(exc).__name__}")
        raise
    recorded = args if outcome is None else {**args, **outcome(result)}
    _audit(session, call_id, tool, recorded, _status(result))
    return result


def _audit(
    session: Session, call_id: int | None, tool: str, args: dict[str, Any], status: str
) -> None:
    session.add(AuditLog(call_id=call_id, tool=tool, args=args, result_status=status))
    session.flush()


def _status(result: object) -> str:
    if isinstance(result, Preview):
        return "preview"
    if isinstance(result, PatientMatch):
        return result.status
    return "ok"


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _at(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)
