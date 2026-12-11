"""Clinic tools against a real Postgres: one audit log row per call, also when it fails."""

from datetime import UTC, timedelta

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session
from tool_support import (
    DOB,
    NOW,
    TUESDAY,
    Clinic,
    add_appointment,
    audit_rows,
    availability,
    book,
    cancel,
    find,
    local,
    move,
    preview_token,
    run,
    verified,
)

from receptionist import tools
from receptionist.config import Settings
from receptionist.db import (
    Appointment,
    Call,
    Patient,
    session_scope,
)
from receptionist.errors import (
    PatientNotFound,
    RuleViolation,
    SlotUnavailable,
)
from receptionist.models import (
    AvailabilityRequest,
    BookRequest,
    FindPatientRequest,
    RegisterPatientRequest,
)


def test_every_tool_call_writes_audit_row(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    availability(engine, settings, AvailabilityRequest(type_code="checkup", day=TUESDAY))
    match = find(engine, settings, FindPatientRequest(full_name="Jane Doe", date_of_birth=DOB))
    register = RegisterPatientRequest(
        full_name="Lee Park", date_of_birth=DOB, phone="2125550111", idempotency_key="r1"
    )
    registered = run(engine, lambda s: tools.register_patient(s, settings, None, register))
    booked = book(engine, settings, clinic.patient_id, local(TUESDAY, 10), "b1")
    token = preview_token(move(engine, settings, booked.appointment_id, local(TUESDAY, 11)))
    move(engine, settings, booked.appointment_id, local(TUESDAY, 11), token=token)
    cancel(engine, settings, booked.appointment_id)
    with pytest.raises(SlotUnavailable):
        book(
            engine,
            settings,
            clinic.other_patient_id,
            local(TUESDAY, 11),
            "b2",
            provider_id=clinic.dentist_id,
        )

    rows = audit_rows(engine)

    assert [(row.tool, row.result_status) for row in rows] == [
        ("check_availability", "ok"),
        ("find_patient", "found"),
        ("register_patient", "ok"),
        ("book_appointment", "ok"),
        ("move_appointment", "preview"),
        ("move_appointment", "ok"),
        ("cancel_appointment", "preview"),
        ("book_appointment", "error:SlotUnavailable"),
    ]
    assert all(row.call_id is None for row in rows)
    secrets = [token, match.identity_token, registered.identity_token]
    for row in rows:
        assert not {"confirm_token", "identity_token"} & row.args.keys()
        assert not any(secret and secret in str(row.args) for secret in secrets)
        assert not {"full_name", "date_of_birth", "phone"} & row.args.keys()
    assert rows[1].args == {"phone_given": False, "patient_id": clinic.patient_id}
    assert rows[2].args == {
        "idempotency_key": "r1",
        "patient_id": registered.patient_id,
        "created": True,
    }
    assert rows[3].args["appointment_id"] == booked.appointment_id
    assert rows[5].args == {
        "patient_id": clinic.patient_id,
        "appointment_id": booked.appointment_id,
        "new_starts_at": local(TUESDAY, 11).astimezone(UTC).isoformat(),
        "confirmed": True,
        "idempotency_key": "move-1",
    }


def test_failed_tool_call_keeps_audit_row_and_rolls_back_its_writes(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    with session_scope(engine) as session:
        session.add(Call(channel="phone", started_at=NOW))
        session.flush()
        call_id = session.scalars(select(Call.id)).one()
    request = BookRequest(
        patient_id=clinic.patient_id,
        identity_token=verified(settings, clinic.patient_id, call_id=call_id),
        type_code="checkup",
        starts_at=local(TUESDAY, 18),
        idempotency_key="late",
    )

    with pytest.raises(RuleViolation):
        run(engine, lambda s: tools.book_appointment(s, settings, call_id, request, now=NOW))

    [row] = audit_rows(engine)
    assert (row.call_id, row.tool, row.result_status) == (
        call_id,
        "book_appointment",
        "error:RuleViolation",
    )
    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(Appointment)) == 0


def test_failed_operation_writes_are_undone_but_audit_row_kept(
    engine: Engine, clinic: Clinic
) -> None:
    def write_then_fail(session: Session) -> None:
        session.add(Patient(full_name="Half Written", date_of_birth=DOB, phone="+1-212-555-0100"))
        session.flush()
        raise PatientNotFound

    with pytest.raises(PatientNotFound):
        run(
            engine,
            lambda s: tools.audited(s, None, "some_tool", {}, lambda: write_then_fail(s)),
        )

    [row] = audit_rows(engine)
    assert (row.tool, row.result_status) == ("some_tool", "error:PatientNotFound")
    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(Patient)) == 2


def test_domain_errors_carry_a_safe_message(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, NOW + timedelta(hours=20))

    with pytest.raises(RuleViolation) as caught:
        cancel(engine, settings, appointment_id)

    assert caught.value.message == (
        "Appointments less than 24 hours away can only be changed by the front desk."
    )


def test_lookups_that_match_no_one_record_no_patient(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    find(engine, settings, FindPatientRequest(full_name="Nobody Here", date_of_birth=DOB))

    [row] = audit_rows(engine)
    assert (row.result_status, row.args) == ("not_found", {"phone_given": False})
