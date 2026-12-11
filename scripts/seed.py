"""Fill the database with synthetic patients, providers and booked appointments.

Reads only DATABASE_URL from the environment, so it runs without the Azure settings.
Usage: `uv run python scripts/seed.py` (after `uv run alembic upgrade head`).
"""

import os
import random
import re
from datetime import UTC, date, datetime, time, timedelta

from faker import Faker
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from receptionist import scheduling
from receptionist.clinic import CLINIC_TZ, hours_on
from receptionist.db import (
    Appointment,
    AppointmentTypeCode,
    Patient,
    Provider,
    session_scope,
)

SEED = 20261211
PATIENT_COUNT = 40
APPOINTMENT_COUNT = 60
AREA_CODES = ("212", "347", "646", "718", "917")
# Emergency exams are for same/next-day callers, so the seed books none.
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
    session.add_all(_appointments(rng, today, providers, patients))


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
    rng: random.Random, today: date, providers: list[Provider], patients: list[Patient]
) -> list[Appointment]:
    """Book random free slots, using the same rules as the agent (hours, held slots)."""
    staff = [scheduling.Provider(id=p.id, name=p.name, role=p.role) for p in providers]
    tomorrow = today + timedelta(days=1)
    now = datetime.combine(tomorrow, time(0), CLINIC_TZ)  # book from tomorrow on
    days = [
        day
        for day in (tomorrow + timedelta(days=n) for n in range(scheduling.BOOKING_HORIZON.days))
        if hours_on(day) is not None
    ]
    booked: list[scheduling.Interval] = []
    patient_busy: dict[int, list[Span]] = {}
    appointments: list[Appointment] = []
    for _ in range(MAX_ATTEMPTS):
        code = rng.choice(SEEDED_TYPES)
        patient = rng.choice(patients)
        busy = patient_busy.setdefault(patient.id, [])
        options = [
            slot
            for slot in scheduling.free_slots(code, rng.choice(days), booked, staff, now)
            if not _overlaps((slot.start, slot.end), busy)
        ]
        if not options:
            continue
        slot = rng.choice(options)
        booked.append(scheduling.Interval(slot.provider_id, slot.start, slot.end))
        busy.append((slot.start, slot.end))
        appointments.append(
            Appointment(
                patient_id=patient.id,
                provider_id=slot.provider_id,
                type_code=code,
                starts_at=slot.start.astimezone(UTC),
                ends_at=slot.end.astimezone(UTC),
            )
        )
        if len(appointments) == APPOINTMENT_COUNT:
            return appointments
    raise RuntimeError("Could not place every seeded appointment without overlaps")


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
