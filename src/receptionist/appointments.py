"""Appointment operations behind the tools: availability and booking, plus the shared
helpers that `changes` (move and cancel) uses.

Rules come from `scheduling`; this module loads bookings, applies them and formats results.
Appointment writes first take a Postgres transaction-level advisory lock (`SCHEDULE_LOCK`)
and only then read bookings, so concurrent writes are serialised and each sees the one
before it; with a handful of providers the contention is negligible.
"""

from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from receptionist import identity, scheduling
from receptionist.clinic import CLINIC_TZ
from receptionist.config import Settings
from receptionist.db import Appointment, AppointmentTypeCode, Patient, Provider
from receptionist.errors import (
    WEEKDAYS,
    IdempotencyConflict,
    PatientNotFound,
    RuleViolation,
    SlotUnavailable,
    WrongWeekday,
)
from receptionist.models import (
    AppointmentOut,
    Availability,
    AvailabilityRequest,
    BookRequest,
    SlotOut,
    normalize_name,
)

MAX_SLOTS = 5
FALLBACK_DAYS = 3
NOT_THAT_DAY = (
    "There are no free times on {day}, the day asked for. Say that first; then offer the slots "
    "with their day, or another day."
)
SCHEDULE_LOCK = 4_101
TYPE_NAMES: dict[AppointmentTypeCode, str] = {
    "cleaning": "cleaning",
    "checkup": "checkup",
    "emergency_exam": "emergency exam",
}


def availability(session: Session, req: AvailabilityRequest, now: datetime) -> Availability:
    """Up to five free slots on `req.day`, nearest first; if it has none, slots from the
    next three days that have any, never beyond the booking horizon, and a note saying so."""
    today = now.astimezone(CLINIC_TZ).date()
    if req.weekday is not None and WEEKDAYS[req.day.weekday()] != req.weekday:
        raise WrongWeekday(req.day, req.weekday, today)
    if req.day < today:
        raise RuleViolation("day_passed")
    last_day = (now + scheduling.BOOKING_HORIZON).astimezone(CLINIC_TZ).date()
    roster = _roster(session)
    booked = _booked(session, _midnight(req.day), _midnight(last_day + timedelta(days=1)))
    wanted = normalize_name(req.provider_name or "").casefold()

    def on(day: date) -> list[scheduling.Slot]:
        # The full roster goes in (emergency holds depend on it); the name filters the output.
        slots = scheduling.free_slots(req.type_code, day, booked, roster, now)
        return [s for s in slots if wanted in normalize_name(s.provider_name).casefold()]

    slots = on(req.day)
    note = None if slots else NOT_THAT_DAY.format(day=f"{req.day:%A, %B} {req.day.day}")
    day, days_found = max(req.day + timedelta(days=1), today), 0
    while not slots and day <= last_day and days_found < FALLBACK_DAYS:
        found = on(day)
        if found:
            slots.extend(found)
            days_found += 1
        day += timedelta(days=1)
    return Availability(
        slots=[
            SlotOut(
                starts_at=slot.start.astimezone(CLINIC_TZ),
                ends_at=slot.end.astimezone(CLINIC_TZ),
                provider_id=slot.provider_id,
                provider_name=slot.provider_name,
                summary=f"{when(slot.start)} with {slot.provider_name}",
            )
            for slot in slots[:MAX_SLOTS]
        ],
        note=note,
    )


def book(
    session: Session, settings: Settings, call_id: int | None, req: BookRequest, now: datetime
) -> AppointmentOut:
    """Book a visit for a verified caller; a repeated idempotency key returns the appointment
    it booked."""
    identity.verify(settings.access_key, req.identity_token, req.patient_id, call_id, now)
    lock(session, SCHEDULE_LOCK)
    earlier = session.scalar(
        select(Appointment).where(Appointment.idempotency_key == req.idempotency_key)
    )
    if earlier is not None:
        if (earlier.patient_id, earlier.type_code, earlier.starts_at) != (
            req.patient_id,
            req.type_code,
            req.starts_at,
        ):
            raise IdempotencyConflict
        return appointment_out(session, earlier)
    if session.get(Patient, req.patient_id) is None:
        raise PatientNotFound
    provider_id = provider_for(session, req.type_code, req.starts_at, now, wanted=req.provider_id)
    appointment = Appointment(
        patient_id=req.patient_id,
        provider_id=provider_id,
        type_code=req.type_code,
        starts_at=req.starts_at,
        ends_at=req.starts_at + scheduling.APPOINTMENT_TYPES[req.type_code].length,
        idempotency_key=req.idempotency_key,
    )
    session.add(appointment)
    session.flush()
    return appointment_out(session, appointment)


def upcoming(session: Session, patient_id: int, now: datetime) -> list[AppointmentOut]:
    """A patient's booked appointments after `now`, soonest first."""
    rows = session.scalars(
        select(Appointment)
        .where(
            Appointment.patient_id == patient_id,
            Appointment.status == "booked",
            Appointment.starts_at > now,
        )
        .order_by(Appointment.starts_at)
    )
    return [appointment_out(session, appointment) for appointment in rows]


def appointment_out(session: Session, appointment: Appointment) -> AppointmentOut:
    provider = provider_name(session, appointment.provider_id)
    summary = (
        f"{TYPE_NAMES[appointment.type_code].capitalize()} with {provider} "
        f"on {when(appointment.starts_at)}"
    )
    if appointment.status == "cancelled":
        summary += " (cancelled)"
    return AppointmentOut(
        appointment_id=appointment.id,
        type_code=appointment.type_code,
        starts_at=appointment.starts_at.astimezone(CLINIC_TZ),
        ends_at=appointment.ends_at.astimezone(CLINIC_TZ),
        provider_name=provider,
        status=appointment.status,
        summary=summary,
    )


def when(moment: datetime) -> str:
    """Clinic-local time to read aloud, e.g. 'Tuesday, January 12 at 10:30 AM'."""
    local = moment.astimezone(CLINIC_TZ)
    return f"{local:%A, %B} {local.day} at {local:%I:%M %p}".replace(" at 0", " at ")


def lock(session: Session, key: int) -> None:
    """Hold a Postgres advisory lock until the transaction ends."""
    session.execute(select(func.pg_advisory_xact_lock(key)))


def provider_for(
    session: Session,
    type_code: AppointmentTypeCode,
    start: datetime,
    now: datetime,
    *,
    wanted: int | None = None,
    prefer: int | None = None,
    moving: int | None = None,
) -> int:
    """The provider for a visit at `start`, gated by `scheduling.check_slot`: `wanted` if
    given, else `prefer` if free, else the first free one. Appointment `moving` is left out
    of the bookings, so it may move into time it holds itself."""
    roster = _roster(session)
    day = start.astimezone(CLINIC_TZ).date()
    booked = _booked(session, _midnight(day), _midnight(day + timedelta(days=1)), excluding=moving)
    result = scheduling.check_slot(type_code, start, booked, roster, now, provider_id=wanted)
    if result == "unavailable":
        raise SlotUnavailable
    if result != "ok":
        raise RuleViolation(result)
    if wanted is not None:
        return wanted
    free = [
        slot.provider_id
        for slot in scheduling.free_slots(type_code, day, booked, roster, now)
        if slot.start == start
    ]
    return prefer if prefer in free else free[0]


def _roster(session: Session) -> list[scheduling.Provider]:
    return [
        scheduling.Provider(p.id, p.name, p.role)
        for p in session.scalars(select(Provider).order_by(Provider.id))
    ]


def _booked(
    session: Session, start: datetime, end: datetime, *, excluding: int | None = None
) -> list[scheduling.Interval]:
    """Booked time overlapping [start, end), leaving out appointment `excluding`."""
    query = select(Appointment).where(
        Appointment.status == "booked", Appointment.starts_at < end, Appointment.ends_at > start
    )
    if excluding is not None:
        query = query.where(Appointment.id != excluding)
    return [
        scheduling.Interval(a.provider_id, a.starts_at, a.ends_at) for a in session.scalars(query)
    ]


def provider_name(session: Session, provider_id: int) -> str:
    return session.get_one(Provider, provider_id).name


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), CLINIC_TZ)
