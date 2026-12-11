"""Clinic tools against a real Postgres: move and cancel, with preview and confirm token."""

from datetime import timedelta

import pytest
from sqlalchemy import Engine
from tool_support import (
    NOW,
    TUESDAY,
    WEDNESDAY,
    Clinic,
    add_appointment,
    appointment_row,
    book,
    cancel,
    local,
    move,
    preview_token,
)

from receptionist.config import Settings
from receptionist.db import (
    Appointment,
    Call,
    session_scope,
)
from receptionist.errors import (
    AppointmentNotFound,
    InvalidConfirmToken,
    RuleViolation,
    SlotUnavailable,
)
from receptionist.models import (
    AppointmentOut,
    Preview,
)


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
        move(engine, settings, 9999, local(WEDNESDAY, 10), patient_id=clinic.patient_id)
    with pytest.raises(AppointmentNotFound):
        move(engine, settings, cancelled, local(WEDNESDAY, 10))
    with pytest.raises(AppointmentNotFound):
        cancel(engine, settings, 9999, patient_id=clinic.patient_id)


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


def test_move_token_rejected_after_appointment_moved_elsewhere(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    target = local(WEDNESDAY, 14, 30)
    stale = preview_token(move(engine, settings, appointment_id, target))
    elsewhere = local(WEDNESDAY, 9)
    move(
        engine,
        settings,
        appointment_id,
        elsewhere,
        token=preview_token(move(engine, settings, appointment_id, elsewhere)),
    )

    with pytest.raises(InvalidConfirmToken):
        move(engine, settings, appointment_id, target, token=stale)
    assert appointment_row(engine, appointment_id).starts_at == elsewhere


def test_cancel_token_rejected_after_appointment_moved(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    appointment_id = add_appointment(engine, clinic, local(TUESDAY, 10))
    stale = preview_token(cancel(engine, settings, appointment_id))
    elsewhere = local(WEDNESDAY, 9)
    move(
        engine,
        settings,
        appointment_id,
        elsewhere,
        token=preview_token(move(engine, settings, appointment_id, elsewhere)),
    )

    with pytest.raises(InvalidConfirmToken):
        cancel(engine, settings, appointment_id, token=stale)
    assert appointment_row(engine, appointment_id).status == "booked"
