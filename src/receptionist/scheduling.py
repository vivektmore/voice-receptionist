"""Booking rules as pure functions: which slots are free and which changes are allowed.

All datetimes must be timezone-aware; clinic hours are judged in clinic time (`CLINIC_TZ`).
Callers load bookings and providers from the database and pass them in.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal

from receptionist.clinic import CLINIC_TZ, hours_on
from receptionist.db import AppointmentTypeCode, ProviderRole

RuleResult = Literal["ok", "outside_hours", "beyond_horizon", "in_past", "within_24h"]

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
    """Bookable slots for `type_code` on `day`, ordered by start time, then provider id."""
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
    """Whether an appointment may start at `slot_start`, judged at `now`."""
    _require_aware(slot_start, now)
    if slot_start <= now:
        return "in_past"
    if slot_start > now + BOOKING_HORIZON:
        return "beyond_horizon"
    local = slot_start.astimezone(CLINIC_TZ)
    hours = hours_on(local.date())
    if hours is None or not hours[0] <= local.time() < hours[1]:
        return "outside_hours"
    return "ok"


def can_change(appointment_start: datetime, now: datetime) -> RuleResult:
    """Whether the agent may move or cancel an appointment; inside 24 hours a person must."""
    _require_aware(appointment_start, now)
    if appointment_start <= now:
        return "in_past"
    if appointment_start - now < CHANGE_NOTICE:
        return "within_24h"
    return "ok"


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
