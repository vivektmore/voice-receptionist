"""The database a scenario runs against: migrated, emptied and seeded for each scenario.

`eval_engine` uses the database at the URL it is given (every row in its clinic tables is
deleted, so never point it at one whose data matters), or, without one, starts a throwaway
Postgres with Testcontainers (Docker needed).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, select, text

from harness.scenario import Refs, ScenarioError, Setup
from receptionist import scheduling
from receptionist.clinic import CLINIC_TZ, hours_on
from receptionist.db import (
    Appointment,
    AppointmentTypeCode,
    AuditLog,
    Call,
    Patient,
    Provider,
    session_scope,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
POSTGRES_IMAGE = "postgres:16-alpine"
RESET = text(
    "TRUNCATE audit_log, calls, appointments, patients, providers, acs_identities "
    "RESTART IDENTITY CASCADE"
)
# The clinic's synthetic staff in every scenario: the first dentist keeps the emergency holds.
ROSTER = (
    ("Dr. Helen Okafor", "dentist"),
    ("Dr. Marcus Bell", "dentist"),
    ("Rosa Lindgren", "hygienist"),
)
FULL_DAY_TYPE: dict[str, AppointmentTypeCode] = {"dentist": "checkup", "hygienist": "cleaning"}


@contextmanager
def eval_engine(database_url: str | None) -> Iterator[Engine]:
    """An engine on a migrated database: `database_url`'s, or a throwaway container's."""
    if database_url:
        yield from _migrated(database_url)
        return
    from testcontainers.community.postgres import PostgresContainer  # a dev dependency

    with PostgresContainer(POSTGRES_IMAGE, driver="psycopg") as postgres:
        yield from _migrated(postgres.get_connection_url())


def _migrated(url: str) -> Iterator[Engine]:
    engine = create_engine(url, pool_pre_ping=True)
    try:
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        config.attributes["engine"] = engine
        command.upgrade(config, "head")
        yield engine
    finally:
        engine.dispose()


def prepare(engine: Engine, setup: Setup, refs: Refs) -> int:
    """Empty the database, add the roster and the scenario's rows, and open the call's row;
    returns the call id. Seeded ids and times go into `refs.setup`."""
    now = datetime.now(UTC)
    with engine.begin() as connection:
        connection.execute(RESET)
    with session_scope(engine) as session:
        providers = [Provider(name=name, role=role) for name, role in ROSTER]
        session.add_all(providers)
        patients = {
            key: Patient(full_name=p.full_name, date_of_birth=p.date_of_birth, phone=p.phone)
            for key, p in setup.patients.items()
        }
        session.add_all(patients.values())
        session.flush()
        for key, patient in patients.items():
            refs.setup[key] = {"patient_id": patient.id}

        def first_of(role: str) -> Provider:
            return next(p for p in providers if p.role == role)

        for key, spec in setup.appointments.items():
            rule = scheduling.APPOINTMENT_TYPES[spec.type_code]
            starts_at = _start(spec.starts, spec.hours_from_now, refs, now)
            appointment = Appointment(
                patient_id=patients[spec.patient].id,
                provider_id=first_of(rule.provider_role).id,
                type_code=spec.type_code,
                starts_at=starts_at,
                ends_at=starts_at + rule.length,
            )
            session.add(appointment)
            session.flush()
            refs.setup[key] = {
                "appointment_id": appointment.id,
                "starts_at": starts_at.astimezone(CLINIC_TZ).isoformat(),
            }
        for full in setup.full_days:
            day = datetime.fromisoformat(str(refs.resolve(full.day))).date()
            hours = hours_on(day)
            if hours is None:
                raise ScenarioError(f"the clinic is closed on {day}")
            code = FULL_DAY_TYPE[full.role]
            length = scheduling.APPOINTMENT_TYPES[code].length
            for provider in (p for p in providers if p.role == full.role):
                start = datetime.combine(day, hours[0], CLINIC_TZ)
                while start + length <= datetime.combine(day, hours[1], CLINIC_TZ):
                    session.add(
                        Appointment(
                            patient_id=patients[full.patient].id,
                            provider_id=provider.id,
                            type_code=code,
                            starts_at=start,
                            ends_at=start + length,
                        )
                    )
                    start += length
        call = Call(channel="browser", started_at=now)
        session.add(call)
        session.flush()
        return call.id


def _start(starts: str | None, hours_from_now: float | None, refs: Refs, now: datetime) -> datetime:
    if hours_from_now is not None:
        moment = now + timedelta(hours=hours_from_now)
        return moment.replace(second=0, microsecond=0)
    moment = datetime.fromisoformat(str(refs.resolve(starts)))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CLINIC_TZ)
    return moment


def appointments_of(engine: Engine, patient_id: int) -> list[dict[str, Any]]:
    """A patient's appointments, soonest first."""
    with session_scope(engine) as session:
        rows = session.scalars(
            select(Appointment)
            .where(Appointment.patient_id == patient_id)
            .order_by(Appointment.starts_at)
        )
        return [
            {"type_code": row.type_code, "status": row.status, "starts_at": row.starts_at}
            for row in rows
        ]


def patient_ids(engine: Engine, full_name: str | None = None) -> list[int]:
    """Every patient's id, or those with exactly this full name."""
    with session_scope(engine) as session:
        query = select(Patient.id).order_by(Patient.id)
        if full_name is not None:
            query = query.where(Patient.full_name == full_name)
        return list(session.scalars(query))


def audit_statuses(engine: Engine, call_id: int) -> list[tuple[str, str]]:
    """The call's audited tool calls, in order: (tool, result status)."""
    with session_scope(engine) as session:
        rows = session.execute(
            select(AuditLog.tool, AuditLog.result_status)
            .where(AuditLog.call_id == call_id)
            .order_by(AuditLog.id)
        )
        return [(tool, status) for tool, status in rows]
