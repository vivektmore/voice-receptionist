"""Appointment operations behind the tools: availability, book, move and cancel.

Rules come from `scheduling`; this module loads bookings, applies them and formats results.
Appointment writes first take a Postgres transaction-level advisory lock (`SCHEDULE_LOCK`)
and only then read bookings, so concurrent writes are serialised and each sees the one
before it; with a handful of providers the contention is negligible.
"""

from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from receptionist import confirm, scheduling
from receptionist.clinic import CLINIC_TZ
from receptionist.config import Settings
from receptionist.db import Appointment, AppointmentTypeCode, Patient, Provider
from receptionist.errors import (
    AppointmentNotFound,
    IdempotencyConflict,
    PatientNotFound,
    RuleViolation,
    SlotUnavailable,
)
from receptionist.models import (
    AppointmentOut,
    AvailabilityRequest,
    BookRequest,
    CancelRequest,
    MoveRequest,
    Preview,
    SlotOut,
    normalize_name,
)

MAX_SLOTS = 5
FALLBACK_DAYS = 3
SCHEDULE_LOCK = 4_101
CANCEL_TARGET = "cancel"
TYPE_NAMES: dict[AppointmentTypeCode, str] = {
    "cleaning": "cleaning",
    "checkup": "checkup",
    "emergency_exam": "emergency exam",
}


def availability(session: Session, req: AvailabilityRequest, now: datetime) -> list[SlotOut]:
    """Up to five free slots on `req.day`, nearest first; if it has none, slots from the
    next three days that have any, never beyond the booking horizon."""
    today = now.astimezone(CLINIC_TZ).date()
    last_day = (now + scheduling.BOOKING_HORIZON).astimezone(CLINIC_TZ).date()
    roster = _roster(session)
    booked = _booked(session, _midnight(req.day), _midnight(last_day + timedelta(days=1)))
    wanted = normalize_name(req.provider_name or "").casefold()

    def on(day: date) -> list[scheduling.Slot]:
        # The full roster goes in (emergency holds depend on it); the name filters the output.
        slots = scheduling.free_slots(req.type_code, day, booked, roster, now)
        return [s for s in slots if wanted in normalize_name(s.provider_name).casefold()]

    slots = on(req.day)
    day, days_found = max(req.day + timedelta(days=1), today), 0
    while not slots and day <= last_day and days_found < FALLBACK_DAYS:
        found = on(day)
        if found:
            slots.extend(found)
            days_found += 1
        day += timedelta(days=1)
    return [
        SlotOut(
            starts_at=slot.start.astimezone(CLINIC_TZ),
            ends_at=slot.end.astimezone(CLINIC_TZ),
            provider_id=slot.provider_id,
            provider_name=slot.provider_name,
            summary=f"{when(slot.start)} with {slot.provider_name}",
        )
        for slot in slots[:MAX_SLOTS]
    ]


def book(session: Session, req: BookRequest, now: datetime) -> AppointmentOut:
    """Book a visit; a repeated idempotency key returns the appointment it booked."""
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
    provider_id = _provider_for(session, req.type_code, req.starts_at, now, wanted=req.provider_id)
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


def move(
    session: Session, settings: Settings, call_id: int | None, req: MoveRequest, now: datetime
) -> Preview | AppointmentOut:
    """Without a token, a preview of the move; with the preview's token, the move."""
    lock(session, SCHEDULE_LOCK)
    appointment = session.get(Appointment, req.appointment_id)
    if appointment is None or appointment.status != "booked":
        raise AppointmentNotFound
    if appointment.starts_at == req.new_starts_at:
        return appointment_out(session, appointment)  # already there: a retried move
    _require_changeable(appointment, now)
    provider_id = _provider_for(
        session,
        appointment.type_code,
        req.new_starts_at,
        now,
        prefer=appointment.provider_id,
        moving=appointment.id,
    )
    # The token binds the time and provider read back, so a confirm cannot land elsewhere.
    target = f"move:{req.new_starts_at.astimezone(UTC).isoformat()}:{provider_id}"
    if req.confirm_token is None:
        summary = (
            f"Move {_described(session, appointment)} from {when(appointment.starts_at)} "
            f"to {when(req.new_starts_at)}"
        )
        if provider_id != appointment.provider_id:
            summary += f" with {_provider_name(session, provider_id)}"
        token = confirm.issue(settings.access_key, appointment.id, target, call_id, now)
        return Preview(confirm_token=token, summary=summary)
    confirm.verify(settings.access_key, req.confirm_token, appointment.id, target, call_id, now)
    length = appointment.ends_at - appointment.starts_at
    appointment.starts_at, appointment.ends_at = req.new_starts_at, req.new_starts_at + length
    appointment.provider_id = provider_id
    session.flush()
    return appointment_out(session, appointment)


def cancel(
    session: Session, settings: Settings, call_id: int | None, req: CancelRequest, now: datetime
) -> Preview | AppointmentOut:
    """Without a token, a preview of the cancellation; with the preview's token, cancel."""
    lock(session, SCHEDULE_LOCK)
    appointment = session.get(Appointment, req.appointment_id)
    if appointment is None:
        raise AppointmentNotFound
    if appointment.status == "cancelled":
        return appointment_out(session, appointment)  # already cancelled: a retried cancel
    _require_changeable(appointment, now)
    if req.confirm_token is None:
        summary = f"Cancel {_described(session, appointment)} on {when(appointment.starts_at)}"
        token = confirm.issue(settings.access_key, appointment.id, CANCEL_TARGET, call_id, now)
        return Preview(confirm_token=token, summary=summary)
    confirm.verify(
        settings.access_key, req.confirm_token, appointment.id, CANCEL_TARGET, call_id, now
    )
    appointment.status = "cancelled"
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
    provider = _provider_name(session, appointment.provider_id)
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


def _provider_for(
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


def _require_changeable(appointment: Appointment, now: datetime) -> None:
    result = scheduling.can_change(appointment.starts_at, now)
    if result != "ok":
        raise RuleViolation(result)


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


def _described(session: Session, appointment: Appointment) -> str:
    """E.g. "Jane Doe's checkup with Dr. Ada Lowell", so the caller hears whose visit it is."""
    patient = session.get_one(Patient, appointment.patient_id)
    return (
        f"{patient.full_name}'s {TYPE_NAMES[appointment.type_code]} with "
        f"{_provider_name(session, appointment.provider_id)}"
    )


def _provider_name(session: Session, provider_id: int) -> str:
    return session.get_one(Provider, provider_id).name


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), CLINIC_TZ)
