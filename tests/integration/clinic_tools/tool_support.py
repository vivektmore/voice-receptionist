"""Shared data and helpers for the clinic tool tests."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from receptionist import identity, tools
from receptionist.config import Settings
from receptionist.db import (
    Appointment,
    AppointmentTypeCode,
    AuditLog,
    Patient,
    session_scope,
)
from receptionist.models import (
    AppointmentOut,
    Availability,
    AvailabilityRequest,
    BookRequest,
    CancelRequest,
    FindPatientRequest,
    MoveRequest,
    PatientMatch,
    Preview,
    SlotOut,
)

TZ = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 4, 9, 0, tzinfo=TZ)  # a Monday morning
TUESDAY = date(2027, 1, 12)
WEDNESDAY = date(2027, 1, 13)
SATURDAY = date(2027, 1, 9)
DOB = date(1985, 6, 15)


def local(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), TZ)


@dataclass(frozen=True)
class Clinic:
    dentist_id: int  # lowest-id dentist: keeps the emergency holds
    second_dentist_id: int
    hygienist_id: int
    patient_id: int
    other_patient_id: int


def verified(
    settings: Settings, patient_id: int, *, call_id: int | None = None, now: datetime = NOW
) -> str:
    """An identity token for `patient_id`, as find_patient issues once name and birth date
    match."""
    return identity.issue(settings.access_key, patient_id, call_id, now)


def owner(engine: Engine, appointment_id: int) -> int:
    return appointment_row(engine, appointment_id).patient_id


def run[T](engine: Engine, tool: Callable[[Session], T]) -> T:
    """Run one tool call in its own unit of work, as the server does."""
    return tools.run_tool(engine, tool)


def add_appointment(engine: Engine, clinic: Clinic, start: datetime, **fields: object) -> int:
    with session_scope(engine) as session:
        appointment = Appointment(
            patient_id=clinic.patient_id,
            provider_id=clinic.second_dentist_id,
            type_code="checkup",
            starts_at=start,
            ends_at=start + timedelta(minutes=30),
            **fields,
        )
        session.add(appointment)
        session.flush()
        return appointment.id


def book(
    engine: Engine,
    settings: Settings,
    patient_id: int,
    start: datetime,
    key: str,
    *,
    type_code: AppointmentTypeCode = "checkup",
    provider_id: int | None = None,
) -> AppointmentOut:
    request = BookRequest(
        patient_id=patient_id,
        identity_token=verified(settings, patient_id),
        type_code=type_code,
        starts_at=start,
        provider_id=provider_id,
        idempotency_key=key,
    )
    return run(engine, lambda s: tools.book_appointment(s, settings, None, request, now=NOW))


def appointment_row(engine: Engine, appointment_id: int) -> Appointment:
    with session_scope(engine) as session:
        row = session.get(Appointment, appointment_id)
        assert row is not None
        return row


def audit_rows(engine: Engine) -> list[AuditLog]:
    with session_scope(engine) as session:
        return list(session.scalars(select(AuditLog).order_by(AuditLog.id)))


def availability(engine: Engine, settings: Settings, request: AvailabilityRequest) -> list[SlotOut]:
    return offered(engine, settings, request).slots


def offered(engine: Engine, settings: Settings, request: AvailabilityRequest) -> Availability:
    return run(engine, lambda s: tools.check_availability(s, settings, None, request, now=NOW))


def find(engine: Engine, settings: Settings, request: FindPatientRequest) -> PatientMatch:
    return run(engine, lambda s: tools.find_patient(s, settings, None, request, now=NOW))


def add_namesake(engine: Engine, phone: str) -> int:
    with session_scope(engine) as session:
        namesake = Patient(full_name="Jane Doe", date_of_birth=DOB, phone=phone)
        session.add(namesake)
        session.flush()
        return namesake.id


def move(
    engine: Engine,
    settings: Settings,
    appointment_id: int,
    new_start: datetime,
    *,
    token: str | None = None,
    now: datetime = NOW,
    call_id: int | None = None,
    patient_id: int | None = None,
) -> Preview | AppointmentOut:
    """Move as `patient_id`, verified in this call; by default the appointment's own patient."""
    patient_id = owner(engine, appointment_id) if patient_id is None else patient_id
    request = MoveRequest(
        patient_id=patient_id,
        identity_token=verified(settings, patient_id, call_id=call_id, now=now),
        appointment_id=appointment_id,
        new_starts_at=new_start,
        confirm_token=token,
        idempotency_key="move-1",
    )
    return run(engine, lambda s: tools.move_appointment(s, settings, call_id, request, now=now))


def cancel(
    engine: Engine,
    settings: Settings,
    appointment_id: int,
    *,
    token: str | None = None,
    now: datetime = NOW,
    patient_id: int | None = None,
) -> Preview | AppointmentOut:
    """Cancel as `patient_id`, verified; by default the appointment's own patient."""
    patient_id = owner(engine, appointment_id) if patient_id is None else patient_id
    request = CancelRequest(
        patient_id=patient_id,
        identity_token=verified(settings, patient_id, now=now),
        appointment_id=appointment_id,
        confirm_token=token,
        idempotency_key="cancel-1",
    )
    return run(engine, lambda s: tools.cancel_appointment(s, settings, None, request, now=now))


def preview_token(result: Preview | AppointmentOut) -> str:
    assert isinstance(result, Preview)
    return result.confirm_token
