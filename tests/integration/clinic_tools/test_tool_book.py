"""Clinic tools against a real Postgres: book_appointment rules, providers and idempotency."""

from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, func, select
from tool_support import (
    NOW,
    SATURDAY,
    TUESDAY,
    TZ,
    Clinic,
    appointment_row,
    book,
    local,
)

from receptionist.config import Settings
from receptionist.db import (
    Appointment,
    session_scope,
)
from receptionist.errors import (
    IdempotencyConflict,
    PatientNotFound,
    RuleViolation,
    SlotUnavailable,
)
from receptionist.models import (
    BookRequest,
)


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
