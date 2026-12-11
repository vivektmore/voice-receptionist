"""Fill the database with synthetic patients, providers and booked appointments.

Reads only DATABASE_URL from the environment, so it runs without the Azure settings.
Usage: `uv run python scripts/seed.py` (after `uv run alembic upgrade head`).
"""

import os
import random
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from faker import Faker
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from receptionist.db import (
    Appointment,
    AppointmentType,
    AppointmentTypeCode,
    Patient,
    Provider,
    session_scope,
)

SEED = 20261211
CLINIC_TZ = ZoneInfo("America/New_York")
PATIENT_COUNT = 40
APPOINTMENT_COUNT = 60
BOOKING_WINDOW = timedelta(weeks=8)
SLOT = timedelta(minutes=30)
# Local opening hours by weekday (Monday = 0); the clinic is closed at weekends.
OPENING_HOURS = {
    0: (time(8), time(17)),
    1: (time(8), time(17)),
    2: (time(8), time(17)),
    3: (time(8), time(17)),
    4: (time(8), time(14)),
}
AREA_CODES = ("212", "347", "646", "718", "917")
# Emergency exam slots are held for same/next-day callers, so the seed books none.
SEEDED_TYPES: tuple[AppointmentTypeCode, ...] = ("cleaning", "checkup")
MAX_ATTEMPTS = 10_000
TRUNCATE_SEEDED_TABLES = text("TRUNCATE appointments, patients, providers RESTART IDENTITY")

Span = tuple[datetime, datetime]


def seed(session: Session, today: date) -> None:
    """Replace providers, patients and appointments with the same synthetic set.

    Appointments fall on clinic days after `today`, up to eight weeks ahead.
    """
    fake = Faker("en_US")
    fake.seed_instance(SEED)
    rng = random.Random(SEED)  # noqa: S311 - reproducible synthetic data, not security

    session.execute(TRUNCATE_SEEDED_TABLES)
    providers = _providers(fake)
    patients = _patients(fake, rng)
    session.add_all([*providers, *patients])
    session.flush()

    types = {row.code: row for row in session.scalars(select(AppointmentType))}
    session.add_all(_appointments(rng, today, types, providers, patients))


def _providers(fake: Faker) -> list[Provider]:
    dentists = [
        Provider(name=f"Dr. {fake.first_name()} {fake.last_name()}", role="dentist")
        for _ in range(2)
    ]
    hygienist = Provider(name=f"{fake.first_name()} {fake.last_name()}", role="hygienist")
    return [*dentists, hygienist]


def _patients(fake: Faker, rng: random.Random) -> list[Patient]:
    line_numbers = rng.sample(range(100), PATIENT_COUNT)
    patients = []
    for index, line in enumerate(line_numbers):
        first, last = fake.first_name(), fake.last_name()
        patients.append(
            Patient(
                full_name=f"{first} {last}",
                date_of_birth=date(1940, 1, 1) + timedelta(days=rng.randrange(80 * 365)),
                phone=f"+1-{rng.choice(AREA_CODES)}-555-01{line:02d}",
                email=f"{_email_part(first)}.{_email_part(last)}{index}@example.com",
            )
        )
    return patients


def _email_part(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def _appointments(
    rng: random.Random,
    today: date,
    types: dict[AppointmentTypeCode, AppointmentType],
    providers: list[Provider],
    patients: list[Patient],
) -> list[Appointment]:
    days = [
        today + timedelta(days=offset)
        for offset in range(1, BOOKING_WINDOW.days + 1)
        if (today + timedelta(days=offset)).weekday() in OPENING_HOURS
    ]
    provider_busy: dict[int, list[Span]] = {}
    patient_busy: dict[int, list[Span]] = {}
    appointments: list[Appointment] = []
    for _ in range(MAX_ATTEMPTS):
        kind = types[rng.choice(SEEDED_TYPES)]
        provider = rng.choice([p for p in providers if p.role == kind.provider_role])
        patient = rng.choice(patients)
        span = _random_slot(rng, rng.choice(days), timedelta(minutes=kind.minutes))
        provider_spans = provider_busy.setdefault(provider.id, [])
        patient_spans = patient_busy.setdefault(patient.id, [])
        if _overlaps(span, provider_spans) or _overlaps(span, patient_spans):
            continue
        provider_spans.append(span)
        patient_spans.append(span)
        appointments.append(
            Appointment(
                patient_id=patient.id,
                provider_id=provider.id,
                type_code=kind.code,
                starts_at=span[0],
                ends_at=span[1],
            )
        )
        if len(appointments) == APPOINTMENT_COUNT:
            return appointments
    raise RuntimeError("Could not place every seeded appointment without overlaps")


def _random_slot(rng: random.Random, day: date, length: timedelta) -> Span:
    """A start on the half-hour grid such that the visit ends by closing time (UTC)."""
    opening, closing = OPENING_HOURS[day.weekday()]
    first = datetime.combine(day, opening, CLINIC_TZ)
    last = datetime.combine(day, closing, CLINIC_TZ) - length
    start = first + SLOT * rng.randrange((last - first) // SLOT + 1)
    return start.astimezone(UTC), (start + length).astimezone(UTC)


def _overlaps(span: Span, others: list[Span]) -> bool:
    return any(span[0] < end and start < span[1] for start, end in others)


def main() -> None:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("Missing required environment variable: DATABASE_URL")
    engine = create_engine(url)
    with session_scope(engine) as session:
        seed(session, datetime.now(CLINIC_TZ).date())
    engine.dispose()
    print(f"Seeded {PATIENT_COUNT} patients and {APPOINTMENT_COUNT} appointments.")


if __name__ == "__main__":
    main()
