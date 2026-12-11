"""Clinic tools against a real Postgres: changes need a caller verified by name and birth date.

find_patient (one match) and register_patient issue an identity token for that patient in
that call; book, move and cancel act only for the patient the token was issued for.
"""

from datetime import date, timedelta

import pytest
from sqlalchemy import Engine, func, select
from tool_support import (
    DOB,
    NOW,
    TUESDAY,
    WEDNESDAY,
    Clinic,
    add_appointment,
    add_namesake,
    appointment_row,
    audit_rows,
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
from receptionist.db import Appointment, Call, session_scope
from receptionist.errors import AppointmentNotFound, IdentityNotVerified
from receptionist.models import (
    AppointmentOut,
    BookRequest,
    CancelRequest,
    FindPatientRequest,
    MoveRequest,
    RegisterPatientRequest,
)


def new_call(engine: Engine) -> int:
    with session_scope(engine) as session:
        call = Call(channel="phone", started_at=NOW)
        session.add(call)
        session.flush()
        return call.id


def book_as(
    engine: Engine, settings: Settings, patient_id: int, token: str | None, call_id: int | None
) -> AppointmentOut:
    request = BookRequest(
        patient_id=patient_id,
        identity_token=token,
        type_code="checkup",
        starts_at=local(TUESDAY, 14),
        idempotency_key="identity-book",
    )
    return run(engine, lambda s: tools.book_appointment(s, settings, call_id, request, now=NOW))


def test_find_patient_issues_identity_token_usable_in_that_call_only(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    call_id, other_call = new_call(engine), new_call(engine)
    request = FindPatientRequest(full_name="Jane Doe", date_of_birth=DOB)
    match = run(engine, lambda s: tools.find_patient(s, settings, call_id, request, now=NOW))
    assert match.identity_token

    with pytest.raises(IdentityNotVerified):
        book_as(engine, settings, clinic.patient_id, match.identity_token, other_call)
    booked = book_as(engine, settings, clinic.patient_id, match.identity_token, call_id)

    assert booked.status == "booked"


def test_find_patient_without_exactly_one_match_issues_no_token(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    missing = FindPatientRequest(full_name="Jane Doe", date_of_birth=date(1985, 6, 16))
    assert find(engine, settings, missing).identity_token is None

    add_namesake(engine, "+1-917-555-0199")
    ambiguous = find(engine, settings, FindPatientRequest(full_name="Jane Doe", date_of_birth=DOB))
    assert (ambiguous.status, ambiguous.identity_token) == ("ambiguous", None)


@pytest.mark.parametrize("full_name", ["Priya Natarajan", "jane doe"])
def test_register_patient_issues_identity_token_for_new_or_existing_patient(
    engine: Engine, settings: Settings, clinic: Clinic, full_name: str
) -> None:
    birth = DOB if full_name == "jane doe" else date(1992, 3, 8)
    request = RegisterPatientRequest(
        full_name=full_name, date_of_birth=birth, phone="212-555-0177", idempotency_key="r"
    )
    patient = run(engine, lambda s: tools.register_patient(s, settings, None, request, now=NOW))

    booked = book_as(engine, settings, patient.patient_id, patient.identity_token, None)

    assert (booked.status, patient.created) == ("booked", full_name != "jane doe")


def bad_token(
    settings: Settings, clinic: Clinic, case: str, call_id: int, other_call: int
) -> str | None:
    """An identity token that must not let a change through for `clinic.patient_id`."""
    patient_id = clinic.patient_id
    tokens = {
        "missing": None,
        "empty": "",
        "garbage": "123.not-a-signature",
        "expired": verified(settings, patient_id, call_id=call_id, now=NOW - timedelta(minutes=10)),
        "other call": verified(settings, patient_id, call_id=other_call),
        "other patient": verified(settings, clinic.other_patient_id, call_id=call_id),
    }
    return tokens[case]


@pytest.mark.parametrize(
    "case", ["missing", "empty", "garbage", "expired", "other call", "other patient"]
)
@pytest.mark.parametrize("tool", ["book", "move", "cancel"])
def test_change_without_verified_identity_is_refused_and_changes_nothing(
    engine: Engine, settings: Settings, clinic: Clinic, tool: str, case: str
) -> None:
    call_id, other_call = new_call(engine), new_call(engine)
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    token = bad_token(settings, clinic, case, call_id, other_call)
    patient_id = clinic.patient_id
    requests = {
        "book": lambda s: tools.book_appointment(
            s,
            settings,
            call_id,
            BookRequest(
                patient_id=patient_id,
                identity_token=token,
                type_code="checkup",
                starts_at=local(WEDNESDAY, 14),
                idempotency_key="k",
            ),
            now=NOW,
        ),
        "move": lambda s: tools.move_appointment(
            s,
            settings,
            call_id,
            MoveRequest(
                patient_id=patient_id,
                identity_token=token,
                appointment_id=appointment_id,
                new_starts_at=local(WEDNESDAY, 14),
                idempotency_key="k",
            ),
            now=NOW,
        ),
        "cancel": lambda s: tools.cancel_appointment(
            s,
            settings,
            call_id,
            CancelRequest(
                patient_id=patient_id,
                identity_token=token,
                appointment_id=appointment_id,
                idempotency_key="k",
            ),
            now=NOW,
        ),
    }

    with pytest.raises(IdentityNotVerified) as caught:
        run(engine, requests[tool])

    assert "name and date of birth" in caught.value.message
    row = appointment_row(engine, appointment_id)
    assert (row.starts_at, row.status) == (local(TUESDAY, 10), "booked")
    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(Appointment)) == 1
    [audit] = audit_rows(engine)
    assert audit.result_status == "error:IdentityNotVerified"


def test_another_patients_appointment_is_not_found_and_unchanged(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))  # Jane Doe's
    cancelled = add_appointment(engine, clinic, local(TUESDAY, 11), status="cancelled")
    confirm = preview_token(cancel(engine, settings, appointment_id))  # issued to Jane Doe
    other = clinic.other_patient_id

    with pytest.raises(AppointmentNotFound):
        move(engine, settings, appointment_id, local(WEDNESDAY, 14), patient_id=other)
    with pytest.raises(AppointmentNotFound):
        cancel(engine, settings, appointment_id, patient_id=other)
    with pytest.raises(AppointmentNotFound):
        cancel(engine, settings, appointment_id, token=confirm, patient_id=other)
    with pytest.raises(AppointmentNotFound):
        cancel(engine, settings, cancelled, patient_id=other)

    row = appointment_row(engine, appointment_id)
    assert (row.starts_at, row.status) == (local(TUESDAY, 10), "booked")
