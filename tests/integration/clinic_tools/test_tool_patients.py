"""Clinic tools against a real Postgres: find_patient and register_patient."""

from datetime import date, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, func, select
from tool_support import (
    DOB,
    NOW,
    TUESDAY,
    WEDNESDAY,
    Clinic,
    add_appointment,
    add_namesake,
    book,
    find,
    local,
    run,
)

from receptionist import tools
from receptionist.config import Settings
from receptionist.db import (
    Patient,
    session_scope,
)
from receptionist.models import (
    FindPatientRequest,
    RegisterPatientRequest,
)
from receptionist.patients import SPELL_NEXT


def test_find_patient_matches_name_case_and_spacing_and_lists_upcoming(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    later = add_appointment(engine, clinic, local(WEDNESDAY, 10))
    sooner = add_appointment(engine, clinic, local(TUESDAY, 10))
    add_appointment(engine, clinic, local(TUESDAY, 11), status="cancelled")
    add_appointment(engine, clinic, NOW - timedelta(days=7))

    match = find(engine, settings, FindPatientRequest(full_name="  jane   DOE ", date_of_birth=DOB))

    assert match.status == "found"
    assert match.patient_id == clinic.patient_id
    assert [appointment.appointment_id for appointment in match.upcoming] == [sooner, later]
    assert match.next_step is not None  # a cancellation is previewed before any question
    assert "cancel_appointment now without confirm_token" in match.next_step


def test_find_patient_wrong_date_of_birth_is_not_found(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    request = FindPatientRequest(full_name="Jane Doe", date_of_birth=date(1985, 6, 16))

    match = find(engine, settings, request)

    assert (match.status, match.patient_id, match.upcoming) == ("not_found", None, [])
    assert match.next_step == SPELL_NEXT


def test_find_patient_ambiguous_without_phone(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    add_namesake(engine, "+1-917-555-0199")
    add_appointment(engine, clinic, local(TUESDAY, 10))

    match = find(engine, settings, FindPatientRequest(full_name="Jane Doe", date_of_birth=DOB))

    assert (match.status, match.patient_id, match.upcoming) == ("ambiguous", None, [])


def test_find_patient_ambiguous_resolved_by_phone(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    namesake = add_namesake(engine, "+1-917-555-0199")
    request = FindPatientRequest(full_name="Jane Doe", date_of_birth=DOB, phone="(917) 555-0199")

    match = find(engine, settings, request)

    assert (match.status, match.patient_id) == ("found", namesake)


def test_find_patient_ambiguous_when_phone_matches_neither(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    add_namesake(engine, "+1-917-555-0199")
    request = FindPatientRequest(full_name="Jane Doe", date_of_birth=DOB, phone="646-555-0101")

    assert find(engine, settings, request).status == "ambiguous"


def test_find_patient_ambiguous_when_phone_matches_several(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    add_namesake(engine, "+1-917-555-0199")
    add_namesake(engine, "+1-917-555-0199")
    request = FindPatientRequest(full_name="Jane Doe", date_of_birth=DOB, phone="917-555-0199")

    assert find(engine, settings, request).status == "ambiguous"


def test_register_new_patient_then_book_checkup(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    request = RegisterPatientRequest(
        full_name=" Priya  Natarajan ",
        date_of_birth=date(1992, 3, 8),
        phone="212.555.0177",
        idempotency_key="register-1",
    )

    patient = run(engine, lambda s: tools.register_patient(s, settings, None, request))
    booked = book(engine, settings, patient.patient_id, local(TUESDAY, 14), "book-new")

    assert (patient.full_name, patient.phone, patient.created) == (
        "Priya Natarajan",
        "+1-212-555-0177",
        True,
    )
    assert booked.type_code == "checkup"
    match = find(
        engine,
        settings,
        FindPatientRequest(full_name="priya natarajan", date_of_birth=date(1992, 3, 8)),
    )
    assert match.patient_id == patient.patient_id
    assert [a.appointment_id for a in match.upcoming] == [booked.appointment_id]


def test_register_existing_name_and_birth_date_returns_existing_patient(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    request = RegisterPatientRequest(
        full_name="JANE DOE", date_of_birth=DOB, phone="+1 917 555 0150", idempotency_key="r"
    )

    patient = run(engine, lambda s: tools.register_patient(s, settings, None, request))

    assert patient.patient_id == clinic.patient_id
    assert (patient.full_name, patient.created) == ("Jane Doe", False)
    assert patient.phone is None  # the number on file is never read back to a namesake
    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(Patient)) == 2


def test_register_among_namesakes_uses_phone_and_never_guesses(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    namesake = add_namesake(engine, "+1-917-555-0199")

    def register(phone: str) -> int:
        request = RegisterPatientRequest(
            full_name="Jane Doe", date_of_birth=DOB, phone=phone, idempotency_key=phone
        )
        return run(engine, lambda s: tools.register_patient(s, settings, None, request)).patient_id

    assert register("917-555-0199") == namesake
    assert register("646-555-0101") not in {clinic.patient_id, namesake}


@pytest.mark.parametrize(
    "phone",
    [
        "555-0142",
        "+44 20 7946 0958",
        "call me",
        "+1-212-555-01422",
        "+1-012-555-0142",  # area codes never start with 0 or 1
        "112-555-0142",
        "212-055-0142",  # nor do exchange codes
        "(212) 155-0142",
    ],
)
def test_phone_must_be_a_us_number(phone: str) -> None:
    with pytest.raises(ValidationError):
        RegisterPatientRequest(
            full_name="Jane Doe", date_of_birth=DOB, phone=phone, idempotency_key="key"
        )


@pytest.mark.parametrize("phone", ["2125550142", "1 (212) 555-0142", "+1.212.555.0142"])
def test_phone_accepts_any_us_number_form(phone: str) -> None:
    request = RegisterPatientRequest(
        full_name="Jane Doe", date_of_birth=DOB, phone=phone, idempotency_key="key"
    )

    assert request.phone == "+1-212-555-0142"


MARLOW = {"date_of_birth": date(1975, 2, 8), "phone": "+1-212-555-0133"}


@pytest.fixture
def marlow_id(engine: Engine, clinic: Clinic) -> int:
    with session_scope(engine) as session:
        patient = Patient(full_name="Owen Marlow", **MARLOW)
        session.add(patient)
        session.flush()
        return patient.id


def test_a_name_heard_in_another_spelling_is_found_with_the_phone_on_file(
    engine: Engine, settings: Settings, marlow_id: int
) -> None:
    request = FindPatientRequest(full_name="Owen Marlowe", **MARLOW)

    match = find(engine, settings, request)

    assert (match.status, match.patient_id) == ("found", marlow_id)


@pytest.mark.parametrize(
    "heard",
    [
        {"full_name": "Owen Marlowe", "date_of_birth": MARLOW["date_of_birth"]},  # no phone yet
        {"full_name": "Owen Marlowe", **MARLOW, "phone": "+1-212-555-0199"},
        {"full_name": "Owen Marlowe", **MARLOW, "date_of_birth": date(1975, 2, 9)},
        {"full_name": "Owen Barlow", **MARLOW},
        {"full_name": "Marlow", **MARLOW},
    ],
)
def test_another_spelling_is_not_enough_when_anything_else_differs(
    engine: Engine, settings: Settings, marlow_id: int, heard: dict[str, Any]
) -> None:
    match = find(engine, settings, FindPatientRequest(**heard))

    assert match.status == "not_found"
    assert match.patient_id is None
    assert match.identity_token is None
    # The same words whatever is on file, so the answer says nothing about who is a patient.
    assert match.next_step == SPELL_NEXT
    assert "spell" in SPELL_NEXT


def test_two_patients_whose_names_sound_the_same_are_never_guessed_between(
    engine: Engine, settings: Settings, marlow_id: int
) -> None:
    with session_scope(engine) as session:
        session.add(Patient(full_name="Owen Marlowe", **MARLOW))

    match = find(engine, settings, FindPatientRequest(full_name="Owen Marllow", **MARLOW))

    assert match.status == "ambiguous"
    assert match.patient_id is None


def test_registering_another_spelling_of_a_patient_returns_that_patient(
    engine: Engine, settings: Settings, marlow_id: int
) -> None:
    request = RegisterPatientRequest(full_name="Owen Marlowe", **MARLOW, idempotency_key="r1")

    patient = run(engine, lambda s: tools.register_patient(s, settings, None, request, now=NOW))

    assert (patient.patient_id, patient.created) == (marlow_id, False)
    assert patient.full_name == "Owen Marlow"
    assert patient.phone is None
    assert patient.next_step is not None
    assert "find_patient" in patient.next_step
