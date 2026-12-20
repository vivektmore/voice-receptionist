"""Booking rules as pure functions: which slots are free and which changes are allowed.

All datetimes must be timezone-aware; clinic hours are judged in clinic time (`CLINIC_TZ`).
Callers load bookings and providers from the database and pass them in.
Every booking must pass `check_slot`, the single gate that applies all booking rules.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal

from receptionist.clinic import CLINIC_TZ, hours_on
from receptionist.db import AppointmentTypeCode, ProviderRole

RuleResult = Literal[
    "ok", "outside_hours", "beyond_horizon", "in_past", "within_24h", "unavailable", "day_passed"
]

BOOKING_HORIZON = timedelta(weeks=8)
CHANGE_NOTICE = timedelta(hours=24)
SLOT_GRID = timedelta(minutes=30)
EMERGENCY_HOLD_TIMES = (time(8), time(13))
EMERGENCY_TYPE: AppointmentTypeCode = "emergency_exam"


@dataclass(frozen=True)
class AppointmentRule:
    length: timedelta
    provider_role: ProviderRole


APPOINTMENT_TYPES: dict[AppointmentTypeCode, AppointmentRule] = {
    "cleaning": AppointmentRule(timedelta(minutes=60), "hygienist"),
    "checkup": AppointmentRule(timedelta(minutes=30), "dentist"),
    "emergency_exam": AppointmentRule(timedelta(minutes=30), "dentist"),
}


@dataclass(frozen=True)
class Provider:
    id: int
    name: str
    role: ProviderRole


@dataclass(frozen=True)
class Interval:
    """Time a provider is already booked."""

    provider_id: int
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime
    provider_id: int
    provider_name: str


def free_slots(
    type_code: str, day: date, booked: list[Interval], providers: list[Provider], now: datetime
) -> list[Slot]:
    """Bookable slots for `type_code` on `day`, ordered by start time, then provider id.

    `providers` must be the full roster, not only the staff for this type: the dentist who
    keeps the emergency holds is the lowest-id dentist in it.
    """
    _require_aware(now)
    rule = _rule(type_code)
    hours = hours_on(day)
    if hours is None:
        return []
    staff = sorted((p for p in providers if p.role == rule.provider_role), key=lambda p: p.id)
    taken = booked if type_code == EMERGENCY_TYPE else [*booked, *_held(day, providers)]
    start = datetime.combine(day, hours[0], CLINIC_TZ)
    closing = datetime.combine(day, hours[1], CLINIC_TZ)
    slots: list[Slot] = []
    while start + rule.length <= closing:
        end = start + rule.length
        if can_book(start, now) == "ok":
            slots.extend(
                Slot(start, end, provider.id, provider.name)
                for provider in staff
                if not _overlaps(provider.id, start, end, taken)
            )
        start += SLOT_GRID
    return slots


def can_book(slot_start: datetime, now: datetime) -> RuleResult:
    """Whether a slot on the clinic grid may start at `slot_start`, judged at `now`.

    The start must be in the future, within the booking horizon, on the 30-minute grid from
    opening, and leave one grid step before closing. This does not know the visit length,
    the provider or what is already booked, so it does not check that a longer visit ends by
    closing or that the slot is free or held for emergencies: bookings must go through
    `check_slot`.
    """
    _require_aware(slot_start, now)
    if slot_start <= now:
        return "in_past"
    if slot_start > now + BOOKING_HORIZON:
        return "beyond_horizon"
    return "ok" if _visit_fits(slot_start, SLOT_GRID) else "outside_hours"


def check_slot(
    type_code: str,
    start: datetime,
    booked: list[Interval],
    providers: list[Provider],
    now: datetime,
    *,
    provider_id: int | None = None,
) -> RuleResult:
    """Whether a `type_code` visit may be booked at `start`: the gate for every booking.

    Returns the `can_book` reason when that fails, "outside_hours" when the visit would end
    after closing, "unavailable" when no eligible provider (or not `provider_id`, if given)
    is free then, including the emergency holds, and "ok" otherwise. `providers` must be
    the full roster, as for `free_slots`. Raises ValueError for an unknown type or a naive
    datetime.
    """
    _require_aware(start, now)
    rule = _rule(type_code)
    reason = can_book(start, now)
    if reason != "ok":
        return reason
    if not _visit_fits(start, rule.length):
        return "outside_hours"
    day = start.astimezone(CLINIC_TZ).date()
    free = free_slots(type_code, day, booked, providers, now)
    if any(slot.start == start and provider_id in (None, slot.provider_id) for slot in free):
        return "ok"
    return "unavailable"


def can_change(appointment_start: datetime, now: datetime) -> RuleResult:
    """Whether the agent may move or cancel an appointment; inside 24 hours a person must."""
    _require_aware(appointment_start, now)
    if appointment_start <= now:
        return "in_past"
    if appointment_start - now < CHANGE_NOTICE:
        return "within_24h"
    return "ok"


def _visit_fits(start: datetime, length: timedelta) -> bool:
    """Whether `start` is on the grid from opening and a visit of `length` ends by closing."""
    local = start.astimezone(CLINIC_TZ)
    hours = hours_on(local.date())
    if hours is None:
        return False
    opening = datetime.combine(local.date(), hours[0], CLINIC_TZ)
    closing = datetime.combine(local.date(), hours[1], CLINIC_TZ)
    return (
        opening <= local
        and local + length <= closing
        and (local - opening) % SLOT_GRID == (timedelta(0))
    )


def _rule(type_code: str) -> AppointmentRule:
    for code, rule in APPOINTMENT_TYPES.items():
        if code == type_code:
            return rule
    raise ValueError(f"Unknown appointment type: {type_code!r}")


def _held(day: date, providers: list[Provider]) -> list[Interval]:
    """The lowest-id dentist keeps 08:00 and 13:00 free each day for emergency exams only."""
    dentists = [p.id for p in providers if p.role == "dentist"]
    if not dentists:
        return []
    length = APPOINTMENT_TYPES[EMERGENCY_TYPE].length
    return [
        Interval(min(dentists), start, start + length)
        for start in (datetime.combine(day, at, CLINIC_TZ) for at in EMERGENCY_HOLD_TIMES)
    ]


def _overlaps(provider_id: int, start: datetime, end: datetime, taken: list[Interval]) -> bool:
    return any(
        busy.provider_id == provider_id and start < busy.end and busy.start < end for busy in taken
    )


def _require_aware(*moments: datetime) -> None:
    if any(moment.utcoffset() is None for moment in moments):
        raise ValueError("datetimes must carry a timezone")
