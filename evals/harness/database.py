"""The database a scenario runs against: migrated, emptied and seeded for each scenario.

`eval_engine` uses the database at the URL it is given (every row in its clinic tables is
deleted, so never point it at one whose data matters, and it refuses the app's own
`DATABASE_URL`), or, without one, starts a throwaway Postgres with Testcontainers (Docker
needed).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL, Engine, create_engine, make_url, select, text
from sqlalchemy.exc import ArgumentError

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


class AppDatabase(BaseSettings):
    """The app's own `DATABASE_URL`, from the environment or a `.env` file (the repository's
    or the working directory's)."""

    model_config = SettingsConfigDict(
        env_file=(REPO_ROOT / ".env", ".env"), env_ignore_empty=True, extra="ignore"
    )

    database_url: str | None = None


class UnsafeDatabase(Exception):
    """The eval database would be the app's own, whose tables a run empties."""


def refuse_app_database(database_url: str, app_url: str | None) -> None:
    """Refuse `database_url` if it names the same database as `app_url`. The message holds
    no URL, which may hold a password."""
    if app_url and _same_database(database_url, app_url):
        raise UnsafeDatabase(
            "EVALS_DATABASE_URL names the app's own database (DATABASE_URL), and a run empties "
            "its tables; point it at a separate database."
        )


# Names for this machine's own server: a URL without a host also reaches it (by its socket).
_THIS_MACHINE = frozenset({"", "localhost", "127.0.0.1", "::1", "[::1]"})


def _same_database(first: str, second: str) -> bool:
    """Same server, port, user and database, whatever the driver or password; every name
    for this machine counts as the same server."""
    try:
        a, b = make_url(first), make_url(second)
    except ArgumentError:
        return first.strip() == second.strip()
    return _server(a) == _server(b)


def _server(url: URL) -> tuple[str, int, str, str]:
    host = (url.host or "").lower()
    if host in _THIS_MACHINE:
        host = "localhost"
    return (host, url.port or 5432, url.username or "", url.database or "")


@contextmanager
def eval_engine(database_url: str | None) -> Iterator[Engine]:
    """An engine on a migrated database: `database_url`'s (never the app's own), or a
    throwaway container's."""
    if database_url:
        refuse_app_database(database_url, AppDatabase().database_url)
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


class OutsideHours(ScenarioError):
    """A seeded appointment would fall outside opening hours at this time of day."""


def prepare(engine: Engine, setup: Setup, refs: Refs) -> int:
    """Empty the database, add the roster and the scenario's rows, and open the call's row
    (started at `refs.now`); returns the call id. Seeded ids and times go into `refs.setup`.
    Raises `OutsideHours` for an appointment that would not fit in opening hours."""
    now = refs.now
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
            if not _in_hours(starts_at, rule.length):
                raise OutsideHours(f"appointment {key!r} would start outside opening hours")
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


def _in_hours(starts_at: datetime, length: timedelta) -> bool:
    local = starts_at.astimezone(CLINIC_TZ)
    hours = hours_on(local.date())
    if hours is None:
        return False
    opens = datetime.combine(local.date(), hours[0], CLINIC_TZ)
    closes = datetime.combine(local.date(), hours[1], CLINIC_TZ)
    return opens <= local and local + length <= closes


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
