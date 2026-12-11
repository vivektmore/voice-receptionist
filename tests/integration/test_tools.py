"""Clinic tools against a real Postgres: rules, confirmation, idempotency and audit log."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from receptionist import tools
from receptionist.config import Settings
from receptionist.db import (
    Appointment,
    AppointmentTypeCode,
    AuditLog,
    Call,
    Patient,
    Provider,
    session_scope,
)
from receptionist.errors import (
    AppointmentNotFound,
    IdempotencyConflict,
    InvalidConfirmToken,
    PatientNotFound,
    RuleViolation,
    SlotUnavailable,
)
from receptionist.models import (
    AppointmentOut,
    AvailabilityRequest,
    BookRequest,
    CancelRequest,
    FindPatientRequest,
    MoveRequest,
    PatientMatch,
    Preview,
    RegisterPatientRequest,
    SlotOut,
)

TZ = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 4, 9, 0, tzinfo=TZ)  # a Monday morning
TUESDAY = date(2027, 1, 12)
WEDNESDAY = date(2027, 1, 13)
SATURDAY = date(2027, 1, 9)
DOB = date(1985, 6, 15)


def local(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), TZ)


@dataclass(frozen=True)
class Clinic:
    dentist_id: int  # lowest-id dentist: keeps the emergency holds
    second_dentist_id: int
    hygienist_id: int
    patient_id: int
    other_patient_id: int


@pytest.fixture
def settings() -> Settings:
    return Settings.model_construct(access_key=SecretStr("test-access-key"))


@pytest.fixture
def clinic(engine: Engine) -> Clinic:
    with session_scope(engine) as session:
        dentist = Provider(name="Dr. Ada Lowell", role="dentist")
        second = Provider(name="Dr. Ben Okafor", role="dentist")
        hygienist = Provider(name="Casey Hall", role="hygienist")
        patient = Patient(full_name="Jane Doe", date_of_birth=DOB, phone="+1-212-555-0142")
        other = Patient(
            full_name="Omar Reyes", date_of_birth=date(1970, 2, 3), phone="+1-718-555-0110"
        )
        session.add_all([dentist, second, hygienist, patient, other])
        session.flush()
        return Clinic(dentist.id, second.id, hygienist.id, patient.id, other.id)


def run[T](engine: Engine, tool: Callable[[Session], T]) -> T:
    """Run one tool call in its own unit of work, as the server does."""
    return tools.run_tool(engine, tool)


def add_appointment(engine: Engine, clinic: Clinic, start: datetime, **fields: object) -> int:
    with session_scope(engine) as session:
        appointment = Appointment(
            patient_id=clinic.patient_id,
            provider_id=clinic.second_dentist_id,
            type_code="checkup",
            starts_at=start,
            ends_at=start + timedelta(minutes=30),
            **fields,
        )
        session.add(appointment)
        session.flush()
        return appointment.id


def book(
    engine: Engine,
    settings: Settings,
    patient_id: int,
    start: datetime,
    key: str,
    *,
    type_code: AppointmentTypeCode = "checkup",
    provider_id: int | None = None,
) -> AppointmentOut:
    request = BookRequest(
        patient_id=patient_id,
        type_code=type_code,
        starts_at=start,
        provider_id=provider_id,
        idempotency_key=key,
    )
    return run(engine, lambda s: tools.book_appointment(s, settings, None, request, now=NOW))


def appointment_row(engine: Engine, appointment_id: int) -> Appointment:
    with session_scope(engine) as session:
        row = session.get(Appointment, appointment_id)
        assert row is not None
        return row


def audit_rows(engine: Engine) -> list[AuditLog]:
    with session_scope(engine) as session:
        return list(session.scalars(select(AuditLog).order_by(AuditLog.id)))


# --- book_appointment ---------------------------------------------------------------


def test_book_happy_path(engine: Engine, settings: Settings, clinic: Clinic) -> None:
    result = book(engine, settings, clinic.patient_id, local(TUESDAY, 10, 30), "book-1")

    assert result.status == "booked"
    assert result.type_code == "checkup"
    assert result.starts_at == local(TUESDAY, 10, 30)
    assert result.starts_at.tzinfo == TZ
    assert result.ends_at == local(TUESDAY, 11)
    assert result.provider_name == "Dr. Ada Lowell"  # first free dentist at that time
    assert result.summary == "Checkup with Dr. Ada Lowell on Tuesday, January 12 at 10:30 AM"
    row = appointment_row(engine, result.appointment_id)
    assert (row.patient_id, row.provider_id, row.status) == (
        clinic.patient_id,
        clinic.dentist_id,
        "booked",
    )
    assert row.idempotency_key == "book-1"


def test_book_same_idempotency_key_twice_creates_one(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    first = book(engine, settings, clinic.patient_id, local(TUESDAY, 10, 30), "retry-key")
    second = book(engine, settings, clinic.patient_id, local(TUESDAY, 10, 30), "retry-key")

    assert second == first
    with session_scope(engine) as session:
        assert session.scalar(select(func.count()).select_from(Appointment)) == 1


def test_book_reused_idempotency_key_for_other_booking_is_rejected(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    book(engine, settings, clinic.patient_id, local(TUESDAY, 10, 30), "same-key")

    with pytest.raises(IdempotencyConflict):
        book(engine, settings, clinic.other_patient_id, local(TUESDAY, 11), "same-key")


def test_book_taken_slot_raises_slot_unavailable(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    start = local(TUESDAY, 10, 30)
    book(engine, settings, clinic.patient_id, start, "a", provider_id=clinic.dentist_id)

    with pytest.raises(SlotUnavailable):
        book(engine, settings, clinic.other_patient_id, start, "b", provider_id=clinic.dentist_id)


def test_book_picks_next_free_dentist_until_none_left(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    start = local(TUESDAY, 10, 30)
    first = book(engine, settings, clinic.patient_id, start, "a")
    second = book(engine, settings, clinic.other_patient_id, start, "b")

    assert [first.provider_name, second.provider_name] == ["Dr. Ada Lowell", "Dr. Ben Okafor"]
    with pytest.raises(SlotUnavailable):
        book(engine, settings, clinic.patient_id, start, "c")


def test_book_emergency_hold_only_for_emergency_exam(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    held = local(TUESDAY, 8)
    checkup = book(engine, settings, clinic.patient_id, held, "a")
    emergency = book(
        engine, settings, clinic.other_patient_id, held, "b", type_code="emergency_exam"
    )

    assert checkup.provider_name == "Dr. Ben Okafor"
    assert emergency.provider_name == "Dr. Ada Lowell"


@pytest.mark.parametrize(
    ("start", "reason"),
    [
        (local(TUESDAY, 18), "outside_hours"),
        (local(SATURDAY, 10), "outside_hours"),
        (NOW - timedelta(days=1), "in_past"),
        (NOW + timedelta(weeks=9), "beyond_horizon"),
    ],
)
def test_book_outside_rules_raises_rule_violation(
    engine: Engine, settings: Settings, clinic: Clinic, start: datetime, reason: str
) -> None:
    with pytest.raises(RuleViolation) as caught:
        book(engine, settings, clinic.patient_id, start, "key")

    assert caught.value.reason == reason


def test_book_unknown_patient_raises_patient_not_found(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    with pytest.raises(PatientNotFound):
        book(engine, settings, 9999, local(TUESDAY, 10, 30), "key")


def test_book_rejects_naive_start() -> None:
    with pytest.raises(ValidationError):
        BookRequest(
            patient_id=1,
            type_code="checkup",
            starts_at=datetime(2027, 1, 12, 10, 30),  # naive: no time zone
            idempotency_key="key",
        )


# --- check_availability ---------------------------------------------------------------


def availability(engine: Engine, settings: Settings, request: AvailabilityRequest) -> list[SlotOut]:
    return run(engine, lambda s: tools.check_availability(s, settings, None, request, now=NOW))


def test_check_availability_returns_five_nearest_slots(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    add_appointment(engine, clinic, local(TUESDAY, 8, 30))  # second dentist busy at 08:30

    slots = availability(engine, settings, AvailabilityRequest(type_code="checkup", day=TUESDAY))

    assert [(slot.starts_at, slot.provider_name) for slot in slots] == [
        (local(TUESDAY, 8), "Dr. Ben Okafor"),  # Dr. Lowell keeps 08:00 for emergencies
        (local(TUESDAY, 8, 30), "Dr. Ada Lowell"),
        (local(TUESDAY, 9), "Dr. Ada Lowell"),
        (local(TUESDAY, 9), "Dr. Ben Okafor"),
        (local(TUESDAY, 9, 30), "Dr. Ada Lowell"),
    ]
    assert slots[0].summary == "Tuesday, January 12 at 8:00 AM with Dr. Ben Okafor"


def test_check_availability_on_closed_day_offers_next_open_days(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    slots = availability(engine, settings, AvailabilityRequest(type_code="cleaning", day=SATURDAY))

    monday = date(2027, 1, 11)
    assert [slot.starts_at for slot in slots] == [
        local(monday, 8),
        local(monday, 8, 30),
        local(monday, 9),
        local(monday, 9, 30),
        local(monday, 10),
    ]
    assert {slot.provider_name for slot in slots} == {"Casey Hall"}


def test_check_availability_filters_by_provider_name(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    request = AvailabilityRequest(type_code="checkup", day=TUESDAY, provider_name="  okafor ")

    slots = availability(engine, settings, request)

    assert len(slots) == 5
    assert {slot.provider_name for slot in slots} == {"Dr. Ben Okafor"}


def test_check_availability_never_offers_beyond_horizon(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    last_day = (NOW + timedelta(weeks=8)).date()

    slots = availability(engine, settings, AvailabilityRequest(type_code="checkup", day=last_day))

    assert slots
    assert all(slot.starts_at <= NOW + timedelta(weeks=8) for slot in slots)
    beyond = AvailabilityRequest(type_code="checkup", day=last_day + timedelta(days=1))
    assert availability(engine, settings, beyond) == []


# --- find_patient / register_patient ---------------------------------------------------


def find(engine: Engine, settings: Settings, request: FindPatientRequest) -> PatientMatch:
    return run(engine, lambda s: tools.find_patient(s, settings, None, request, now=NOW))


def add_namesake(engine: Engine, phone: str) -> int:
    with session_scope(engine) as session:
        namesake = Patient(full_name="Jane Doe", date_of_birth=DOB, phone=phone)
        session.add(namesake)
        session.flush()
        return namesake.id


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


def test_find_patient_wrong_date_of_birth_is_not_found(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    request = FindPatientRequest(full_name="Jane Doe", date_of_birth=date(1985, 6, 16))

    match = find(engine, settings, request)

    assert (match.status, match.patient_id, match.upcoming) == ("not_found", None, [])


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

    assert (patient.full_name, patient.phone) == ("Priya Natarajan", "+1-212-555-0177")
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
    assert patient.phone == "+1-212-555-0142"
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


@pytest.mark.parametrize("phone", ["555-0142", "+44 20 7946 0958", "call me", "+1-212-555-01422"])
def test_phone_must_be_a_us_number(phone: str) -> None:
    with pytest.raises(ValidationError):
        RegisterPatientRequest(
            full_name="Jane Doe", date_of_birth=DOB, phone=phone, idempotency_key="key"
        )


# --- move_appointment / cancel_appointment ---------------------------------------------


def move(
    engine: Engine,
    settings: Settings,
    appointment_id: int,
    new_start: datetime,
    *,
    token: str | None = None,
    now: datetime = NOW,
    call_id: int | None = None,
) -> Preview | AppointmentOut:
    request = MoveRequest(
        appointment_id=appointment_id,
        new_starts_at=new_start,
        confirm_token=token,
        idempotency_key="move-1",
    )
    return run(engine, lambda s: tools.move_appointment(s, settings, call_id, request, now=now))


def cancel(
    engine: Engine,
    settings: Settings,
    appointment_id: int,
    *,
    token: str | None = None,
    now: datetime = NOW,
) -> Preview | AppointmentOut:
    request = CancelRequest(
        appointment_id=appointment_id,
        confirm_token=token,
        idempotency_key="cancel-1",
    )
    return run(engine, lambda s: tools.cancel_appointment(s, settings, None, request, now=now))


def preview_token(result: Preview | AppointmentOut) -> str:
    assert isinstance(result, Preview)
    return result.confirm_token


def test_move_without_token_returns_preview_and_changes_nothing(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))

    result = move(engine, settings, appointment_id, local(WEDNESDAY, 14, 30))

    assert isinstance(result, Preview)
    assert result.confirm_token
    assert result.summary == (
        "Move Jane Doe's checkup with Dr. Ben Okafor from Tuesday, January 12 at 10:00 AM "
        "to Wednesday, January 13 at 2:30 PM"
    )
    assert appointment_row(engine, appointment_id).starts_at == local(TUESDAY, 10)


def test_move_with_token_moves(engine: Engine, settings: Settings, clinic: Clinic) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    target = local(WEDNESDAY, 14, 30)
    token = preview_token(move(engine, settings, appointment_id, target))

    result = move(
        engine, settings, appointment_id, target, token=token, now=NOW + timedelta(minutes=4)
    )

    assert isinstance(result, AppointmentOut)
    assert (result.starts_at, result.ends_at, result.status) == (
        target,
        target + timedelta(minutes=30),
        "booked",
    )
    row = appointment_row(engine, appointment_id)
    assert (row.starts_at, row.ends_at) == (target, target + timedelta(minutes=30))
    # A retried confirmed move finds the change already made and changes nothing more.
    assert move(engine, settings, appointment_id, target, token=token) == result


def test_move_keeps_same_provider_when_free_and_may_shift_within_own_slot(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    with session_scope(engine) as session:
        cleaning = Appointment(
            patient_id=clinic.patient_id,
            provider_id=clinic.hygienist_id,
            type_code="cleaning",
            starts_at=local(TUESDAY, 10),
            ends_at=local(TUESDAY, 11),
        )
        session.add(cleaning)
        session.flush()
        appointment_id = cleaning.id
    target = local(TUESDAY, 10, 30)  # overlaps the visit being moved, nothing else
    token = preview_token(move(engine, settings, appointment_id, target))

    result = move(engine, settings, appointment_id, target, token=token)

    assert isinstance(result, AppointmentOut)
    assert (result.starts_at, result.provider_name) == (target, "Casey Hall")


def test_move_to_taken_slot_raises_slot_unavailable(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    book(engine, settings, clinic.other_patient_id, local(WEDNESDAY, 9), "a")
    book(engine, settings, clinic.other_patient_id, local(WEDNESDAY, 9), "b")

    with pytest.raises(SlotUnavailable):
        move(engine, settings, appointment_id, local(WEDNESDAY, 9))


def test_move_token_for_other_target_rejected(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    token = preview_token(move(engine, settings, appointment_id, local(WEDNESDAY, 14, 30)))

    with pytest.raises(InvalidConfirmToken):
        move(engine, settings, appointment_id, local(WEDNESDAY, 15), token=token)
    assert appointment_row(engine, appointment_id).starts_at == local(TUESDAY, 10)


def test_move_token_rejected_when_provider_read_back_is_no_longer_free(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))  # with Dr. Okafor
    target = local(WEDNESDAY, 10)
    token = preview_token(move(engine, settings, appointment_id, target))  # keeps Dr. Okafor
    book(
        engine, settings, clinic.other_patient_id, target, "a", provider_id=clinic.second_dentist_id
    )

    with pytest.raises(InvalidConfirmToken):
        move(engine, settings, appointment_id, target, token=token)
    assert appointment_row(engine, appointment_id).starts_at == local(TUESDAY, 10)


def test_confirm_token_from_another_call_rejected(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    with session_scope(engine) as session:
        calls = [Call(channel="browser", started_at=NOW), Call(channel="browser", started_at=NOW)]
        session.add_all(calls)
        session.flush()
        first_call, second_call = (call.id for call in calls)
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    target = local(WEDNESDAY, 14, 30)
    token = preview_token(move(engine, settings, appointment_id, target, call_id=first_call))

    with pytest.raises(InvalidConfirmToken):
        move(engine, settings, appointment_id, target, token=token, call_id=second_call)


@pytest.mark.parametrize("token", ["", "garbage", "123.abc", "x.y.z"])
def test_malformed_confirm_token_rejected(
    engine: Engine, settings: Settings, clinic: Clinic, token: str
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))

    with pytest.raises(InvalidConfirmToken):
        cancel(engine, settings, appointment_id, token=token)


def test_expired_confirm_token_rejected(engine: Engine, settings: Settings, clinic: Clinic) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    token = preview_token(cancel(engine, settings, appointment_id))

    with pytest.raises(InvalidConfirmToken):
        cancel(engine, settings, appointment_id, token=token, now=NOW + timedelta(minutes=5))
    assert appointment_row(engine, appointment_id).status == "booked"


def test_cancel_with_token_cancels_and_retry_returns_same_result(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    preview = cancel(engine, settings, appointment_id)
    assert isinstance(preview, Preview)
    assert preview.summary == (
        "Cancel Jane Doe's checkup with Dr. Ben Okafor on Tuesday, January 12 at 10:00 AM"
    )

    result = cancel(engine, settings, appointment_id, token=preview.confirm_token)

    assert isinstance(result, AppointmentOut)
    assert result.status == "cancelled"
    assert appointment_row(engine, appointment_id).status == "cancelled"
    assert cancel(engine, settings, appointment_id, token=preview.confirm_token) == result


def test_cancel_within_24h_raises_rule_violation(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, NOW + timedelta(hours=20))

    with pytest.raises(RuleViolation) as caught:
        cancel(engine, settings, appointment_id)

    assert caught.value.reason == "within_24h"
    assert appointment_row(engine, appointment_id).status == "booked"


def test_move_unknown_or_cancelled_appointment_raises_not_found(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    cancelled = add_appointment(engine, clinic, local(TUESDAY, 10), status="cancelled")

    with pytest.raises(AppointmentNotFound):
        move(engine, settings, 9999, local(WEDNESDAY, 10))
    with pytest.raises(AppointmentNotFound):
        move(engine, settings, cancelled, local(WEDNESDAY, 10))
    with pytest.raises(AppointmentNotFound):
        cancel(engine, settings, 9999)


def test_move_preview_names_new_provider_when_own_is_busy(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))  # with Dr. Okafor
    target = local(WEDNESDAY, 10)
    book(
        engine, settings, clinic.other_patient_id, target, "a", provider_id=clinic.second_dentist_id
    )

    preview = move(engine, settings, appointment_id, target)

    assert isinstance(preview, Preview)
    assert preview.summary.endswith("to Wednesday, January 13 at 10:00 AM with Dr. Ada Lowell")
    result = move(engine, settings, appointment_id, target, token=preview.confirm_token)
    assert isinstance(result, AppointmentOut)
    assert result.provider_name == "Dr. Ada Lowell"


# --- audit log ----------------------------------------------------------------------


def test_every_tool_call_writes_audit_row(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    availability(engine, settings, AvailabilityRequest(type_code="checkup", day=TUESDAY))
    find(engine, settings, FindPatientRequest(full_name="Jane Doe", date_of_birth=DOB))
    register = RegisterPatientRequest(
        full_name="Lee Park", date_of_birth=DOB, phone="2125550111", idempotency_key="r1"
    )
    run(engine, lambda s: tools.register_patient(s, settings, None, register))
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
    for row in rows:
        assert "confirm_token" not in row.args
        assert token not in str(row.args)
        assert not {"full_name", "date_of_birth", "phone"} & row.args.keys()
    assert rows[5].args == {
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
