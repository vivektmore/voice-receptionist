"""The clinic tools the agent calls: availability, patients and appointments.

Every tool has the shape `(session, settings, call_id, req) -> result` and runs inside the
caller's unit of work; `call_id` is None for calls that do not come from a phone or browser
call. `now` is a keyword for tests; it defaults to the current time. The work itself is in
`appointments` and `patients`, which apply the rules in `scheduling`.

Audit: each call writes exactly one `audit_log` row. The operation runs in a savepoint, so
when it raises a `DomainError` its own writes are undone, the row is still written with
status `error:<ErrorName>`, and the error is re-raised. Callers must commit despite domain
errors for that row to persist: `run_tool` does. Audit args hold ids, times and request keys,
never names, birth dates, phone numbers or confirm tokens.

Idempotency: a booking stores its key, and repeating it returns the same appointment. Move
and cancel are idempotent by state: repeating a confirmed move or cancel finds the change
already made and returns the appointment without writing. Registering an existing name and
birth date returns that patient.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from receptionist import appointments, patients
from receptionist.config import Settings
from receptionist.db import AuditLog, session_scope
from receptionist.errors import DomainError
from receptionist.models import (
    AppointmentOut,
    AvailabilityRequest,
    BookRequest,
    CancelRequest,
    FindPatientRequest,
    MoveRequest,
    PatientMatch,
    PatientOut,
    Preview,
    RegisterPatientRequest,
    SlotOut,
)


def run_tool[T](engine: Engine, tool: Callable[[Session], T]) -> T:
    """Run one tool call as one unit of work, keeping its audit row when it fails.

    A `DomainError` is re-raised only after the transaction has committed.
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
) -> list[SlotOut]:
    """Up to five free slots, nearest first; if the day has none, the next days' slots."""
    args = {"type_code": req.type_code, "day": req.day.isoformat(), "provider": req.provider_name}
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
        session, call_id, "find_patient", args, lambda: patients.find(session, req, _at(now))
    )


def register_patient(
    session: Session, settings: Settings, call_id: int | None, req: RegisterPatientRequest
) -> PatientOut:
    """Add a new patient; an existing name and birth date returns that patient."""
    args = {"idempotency_key": req.idempotency_key}
    return audited(
        session, call_id, "register_patient", args, lambda: patients.register(session, req)
    )


def book_appointment(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: BookRequest,
    *,
    now: datetime | None = None,
) -> AppointmentOut:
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
        lambda: appointments.book(session, req, _at(now)),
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
        lambda: appointments.move(session, settings, call_id, req, _at(now)),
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
        "appointment_id": req.appointment_id,
        "confirmed": req.confirm_token is not None,
        "idempotency_key": req.idempotency_key,
    }
    return audited(
        session,
        call_id,
        "cancel_appointment",
        args,
        lambda: appointments.cancel(session, settings, call_id, req, _at(now)),
    )


def audited[T](
    session: Session,
    call_id: int | None,
    tool: str,
    args: dict[str, Any],
    operation: Callable[[], T],
) -> T:
    """Run `operation` in a savepoint and write its one audit row, also when it fails."""
    try:
        with session.begin_nested():
            result = operation()
    except DomainError as exc:
        _audit(session, call_id, tool, args, f"error:{type(exc).__name__}")
        raise
    _audit(session, call_id, tool, args, _status(result))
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
