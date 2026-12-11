import importlib.util
import itertools
import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import ModuleType
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, func, select

from receptionist.clinic import HOLIDAYS
from receptionist.db import Appointment, AppointmentType, Patient, Provider, session_scope

SEED_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "seed.py"
CLINIC_TZ = ZoneInfo("America/New_York")
TODAY = date(2026, 12, 11)
PHONE = re.compile(r"^\+1-\d{3}-555-01\d{2}$")
# Weekday -> (opening, closing) local time; the clinic is closed at weekends.
OPENING_HOURS = {
    0: (time(8), time(17)),
    1: (time(8), time(17)),
    2: (time(8), time(17)),
    3: (time(8), time(17)),
    4: (time(8), time(14)),
}


@pytest.fixture(scope="module")
def seed_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("seed", SEED_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def seeded(engine: Engine, seed_module: ModuleType) -> Engine:
    with session_scope(engine) as session:
        seed_module.seed(session, TODAY)
    return engine


def counts(engine: Engine) -> tuple[int, int, int]:
    with session_scope(engine) as session:
        return (
            session.scalar(select(func.count()).select_from(Provider)) or 0,
            session.scalar(select(func.count()).select_from(Patient)) or 0,
            session.scalar(select(func.count()).select_from(Appointment)) or 0,
        )


def test_seed_creates_two_dentists_and_one_hygienist(seeded: Engine) -> None:
    with session_scope(seeded) as session:
        providers = session.scalars(select(Provider)).all()

    assert Counter(provider.role for provider in providers) == {"dentist": 2, "hygienist": 1}
    for provider in providers:
        assert provider.name.startswith("Dr. ") == (provider.role == "dentist")


def test_seed_creates_forty_patients_with_fictional_contact_details(seeded: Engine) -> None:
    with session_scope(seeded) as session:
        patients = session.scalars(select(Patient)).all()

    assert len(patients) == 40
    assert all(PHONE.match(patient.phone) for patient in patients)
    assert len({patient.phone[-4:] for patient in patients}) == 40
    assert all(patient.email and patient.email.endswith("@example.com") for patient in patients)


def test_seed_books_about_sixty_appointments_in_the_next_eight_weeks(seeded: Engine) -> None:
    with session_scope(seeded) as session:
        appointments = session.scalars(select(Appointment)).all()

    assert 55 <= len(appointments) <= 65
    assert all(appointment.status == "booked" for appointment in appointments)
    for appointment in appointments:
        local_day = appointment.starts_at.astimezone(CLINIC_TZ).date()
        assert TODAY < local_day <= TODAY + timedelta(weeks=8)


def test_seeded_appointments_fall_inside_opening_hours_on_the_half_hour(seeded: Engine) -> None:
    with session_scope(seeded) as session:
        appointments = session.scalars(select(Appointment)).all()

    for appointment in appointments:
        start = appointment.starts_at.astimezone(CLINIC_TZ)
        end = appointment.ends_at.astimezone(CLINIC_TZ)
        opening, closing = OPENING_HOURS[start.weekday()]
        assert start.date() == end.date()
        assert opening <= start.time() and end.time() <= closing
        assert start.minute in (0, 30) and start.second == 0


def test_seeded_appointments_match_their_type_and_never_overlap(seeded: Engine) -> None:
    with session_scope(seeded) as session:
        types = {row.code: row for row in session.scalars(select(AppointmentType))}
        roles = {row.id: row.role for row in session.scalars(select(Provider))}
        appointments = session.scalars(select(Appointment)).all()

    by_provider: dict[int, list[tuple[datetime, datetime]]] = {}
    by_patient: dict[int, list[tuple[datetime, datetime]]] = {}
    for appointment in appointments:
        kind = types[appointment.type_code]
        span = (appointment.starts_at, appointment.ends_at)
        assert appointment.ends_at - appointment.starts_at == timedelta(minutes=kind.minutes)
        assert roles[appointment.provider_id] == kind.provider_role
        by_provider.setdefault(appointment.provider_id, []).append(span)
        by_patient.setdefault(appointment.patient_id, []).append(span)

    for spans in [*by_provider.values(), *by_patient.values()]:
        ordered = sorted(spans)
        assert all(
            prev_end <= next_start for (_, prev_end), (next_start, _) in itertools.pairwise(ordered)
        )


def test_seed_keeps_emergency_slots_and_holidays_free(seeded: Engine) -> None:
    with session_scope(seeded) as session:
        first_dentist = session.scalar(
            select(func.min(Provider.id)).where(Provider.role == "dentist")
        )
        appointments = session.scalars(select(Appointment)).all()

    for appointment in appointments:
        start = appointment.starts_at.astimezone(CLINIC_TZ)
        end = appointment.ends_at.astimezone(CLINIC_TZ)
        assert start.date() not in HOLIDAYS
        if appointment.provider_id == first_dentist:
            for held in (time(8), time(13)):
                held_start = datetime.combine(start.date(), held, CLINIC_TZ)
                assert end <= held_start or held_start + timedelta(minutes=30) <= start


def test_seed_twice_leaves_the_same_data(seeded: Engine, seed_module: ModuleType) -> None:
    def snapshot() -> list[tuple[object, ...]]:
        with session_scope(seeded) as session:
            rows = session.execute(
                select(Patient.id, Patient.full_name, Appointment.starts_at, Provider.name)
                .join(Appointment, Appointment.patient_id == Patient.id)
                .join(Provider, Provider.id == Appointment.provider_id)
                .order_by(Appointment.starts_at, Provider.name)
            ).all()
        return [tuple(row) for row in rows]

    first_counts, first = counts(seeded), snapshot()
    with session_scope(seeded) as session:
        seed_module.seed(session, TODAY)

    assert counts(seeded) == first_counts
    assert snapshot() == first
