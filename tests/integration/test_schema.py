from datetime import UTC, date, datetime, timedelta

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from receptionist.db import (
    Appointment,
    AppointmentType,
    AuditLog,
    Base,
    Call,
    Patient,
    Provider,
    session_scope,
)
from receptionist.scheduling import APPOINTMENT_TYPES

TABLES = {
    "providers",
    "appointment_types",
    "patients",
    "appointments",
    "calls",
    "audit_log",
    "acs_identities",
}
START = datetime(2027, 1, 5, 14, 0, tzinfo=UTC)


def add_booking_parties(engine: Engine) -> tuple[int, int]:
    with session_scope(engine) as session:
        provider = Provider(name="Dr. Ada Quill", role="dentist")
        patient = Patient(
            full_name="Rory Vance",
            date_of_birth=date(1990, 4, 2),
            phone="+1-212-555-0101",
            email="rory.vance@example.com",
        )
        session.add_all([provider, patient])
        session.flush()
        return provider.id, patient.id


def checkup(provider_id: int, patient_id: int, key: str | None = None) -> Appointment:
    return Appointment(
        patient_id=patient_id,
        provider_id=provider_id,
        type_code="checkup",
        starts_at=START,
        ends_at=START + timedelta(minutes=30),
        idempotency_key=key,
    )


def test_migrations_create_tables(engine: Engine) -> None:
    assert set(inspect(engine).get_table_names()) >= TABLES


def test_appointment_types_seeded_by_migration(engine: Engine) -> None:
    with session_scope(engine) as session:
        rows = session.scalars(select(AppointmentType).order_by(AppointmentType.code)).all()

    assert [(row.code, row.minutes, row.provider_role) for row in rows] == [
        ("checkup", 30, "dentist"),
        ("cleaning", 60, "hygienist"),
        ("emergency_exam", 30, "dentist"),
    ]


def test_scheduling_rules_match_appointment_types_table(engine: Engine) -> None:
    with session_scope(engine) as session:
        rows = session.scalars(select(AppointmentType)).all()

    assert {row.code: (timedelta(minutes=row.minutes), row.provider_role) for row in rows} == {
        code: (rule.length, rule.provider_role) for code, rule in APPOINTMENT_TYPES.items()
    }


def test_orm_models_match_migrated_schema(engine: Engine) -> None:
    with engine.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)

    assert differences == []


def test_migration_downgrades_to_empty_and_upgrades_again(
    engine: Engine, alembic_cfg: Config
) -> None:
    command.downgrade(alembic_cfg, "base")
    assert TABLES.isdisjoint(inspect(engine).get_table_names())

    command.upgrade(alembic_cfg, "head")
    assert set(inspect(engine).get_table_names()) >= TABLES


def test_session_scope_commits_on_success(engine: Engine) -> None:
    with session_scope(engine) as session:
        session.add(Provider(name="Dr. Ada Quill", role="dentist"))

    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(Provider)) == 1


def test_session_scope_rolls_back_on_error(engine: Engine) -> None:
    with pytest.raises(RuntimeError), session_scope(engine) as session:
        session.add(Provider(name="Dr. Ada Quill", role="dentist"))
        session.flush()
        raise RuntimeError("tool failed")

    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(Provider)) == 0


def test_session_scope_objects_stay_readable_after_commit(engine: Engine) -> None:
    with session_scope(engine) as session:
        provider = Provider(name="Dr. Ada Quill", role="dentist")
        session.add(provider)

    assert provider.name == "Dr. Ada Quill"
    assert provider.id is not None


def test_idempotency_key_rejects_a_second_booking_with_the_same_key(engine: Engine) -> None:
    provider_id, patient_id = add_booking_parties(engine)
    with session_scope(engine) as session:
        session.add(checkup(provider_id, patient_id, key="call-1:book"))

    with pytest.raises(IntegrityError), session_scope(engine) as session:
        session.add(checkup(provider_id, patient_id, key="call-1:book"))


def test_idempotency_key_is_optional(engine: Engine) -> None:
    provider_id, patient_id = add_booking_parties(engine)

    with session_scope(engine) as session:
        session.add_all([checkup(provider_id, patient_id), checkup(provider_id, patient_id)])
        session.flush()
        stored = session.scalars(select(Appointment)).all()

    assert [appointment.status for appointment in stored] == ["booked", "booked"]


def test_appointment_status_outside_allowed_values_is_rejected(engine: Engine) -> None:
    provider_id, patient_id = add_booking_parties(engine)
    appointment = checkup(provider_id, patient_id)
    appointment.status = "no_show"  # type: ignore[assignment]

    with pytest.raises(IntegrityError), session_scope(engine) as session:
        session.add(appointment)


def test_appointment_must_end_after_it_starts(engine: Engine) -> None:
    provider_id, patient_id = add_booking_parties(engine)
    appointment = checkup(provider_id, patient_id)
    appointment.ends_at = appointment.starts_at

    with pytest.raises(IntegrityError), session_scope(engine) as session:
        session.add(appointment)


def test_provider_role_outside_allowed_values_is_rejected(engine: Engine) -> None:
    with pytest.raises(IntegrityError), session_scope(engine) as session:
        session.add(Provider(name="Sam Lee", role="receptionist"))  # type: ignore[arg-type]


def test_audit_log_entry_without_a_call_is_stored(engine: Engine) -> None:
    with session_scope(engine) as session:
        session.add(
            AuditLog(tool="find_patient", args={"full_name": "Rory Vance"}, result_status="ok")
        )

    with session_scope(engine) as session:
        entry = session.scalars(select(AuditLog)).one()

    assert entry.call_id is None
    assert entry.args == {"full_name": "Rory Vance"}
    assert entry.at is not None


def test_call_stores_transcript_cost_and_handoff(engine: Engine) -> None:
    with session_scope(engine) as session:
        call = Call(
            channel="browser",
            started_at=START,
            transcript=[{"role": "caller", "text": "Hi, I need a cleaning."}],
            cost_usd="0.4210",
            handoff_summary={"reason": "billing question"},
            handoff_status="missed",
        )
        session.add(call)
        session.flush()
        session.add(
            AuditLog(call_id=call.id, tool="check_availability", args={}, result_status="ok")
        )

    with session_scope(engine) as session:
        stored = session.scalars(select(Call)).one()

    assert stored.transcript == [{"role": "caller", "text": "Hi, I need a cleaning."}]
    assert str(stored.cost_usd) == "0.4210"
    assert stored.handoff_status == "missed"
    assert stored.ended_at is None


def test_a_call_may_end_with_a_silent_caller(engine: Engine) -> None:
    with session_scope(engine) as session:
        session.add(Call(channel="phone", started_at=START, outcome="caller_silent"))

    with session_scope(engine) as session:
        assert session.scalars(select(Call.outcome)).one() == "caller_silent"


def test_call_outcome_outside_allowed_values_is_rejected(engine: Engine) -> None:
    with pytest.raises(IntegrityError), session_scope(engine) as session:
        session.add(Call(channel="phone", started_at=START, outcome="hung_up"))  # type: ignore[arg-type]


def test_downgrading_past_the_silent_caller_outcome_keeps_its_calls_as_completed(
    engine: Engine, alembic_cfg: Config
) -> None:
    with session_scope(engine) as session:
        session.add(Call(channel="phone", started_at=START, outcome="caller_silent"))

    try:
        command.downgrade(alembic_cfg, "0003")
        with session_scope(engine) as session:
            assert session.scalars(select(Call.outcome)).one() == "completed"
        # In SQL, because `Call` names columns that a later revision adds.
        insert = text(
            "INSERT INTO calls (channel, started_at, outcome) VALUES ('phone', :at, :outcome)"
        )
        with session_scope(engine) as session:
            session.execute(insert, {"at": START, "outcome": "completed"})
        with pytest.raises(IntegrityError), session_scope(engine) as session:
            session.execute(insert, {"at": START, "outcome": "caller_silent"})
    finally:
        command.upgrade(alembic_cfg, "head")

    with session_scope(engine) as session:
        session.add(Call(channel="phone", started_at=START, outcome="caller_silent"))
