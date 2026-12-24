"""Clinic tools against a real Postgres: check_availability, nearest free slots first."""

from datetime import date, timedelta

import pytest
from sqlalchemy import Engine
from tool_support import (
    NOW,
    SATURDAY,
    TUESDAY,
    Clinic,
    add_appointment,
    availability,
    local,
    offered,
)

from receptionist.config import Settings
from receptionist.errors import RuleViolation, WrongWeekday
from receptionist.handoff_policy import counts_as_failure
from receptionist.models import (
    AvailabilityRequest,
)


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


def test_check_availability_refuses_a_day_that_has_passed(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    """A live model gave "February 28" this year's date in December; it was offered the next
    open days as if the caller had asked for a date to come."""
    yesterday = NOW.date() - timedelta(days=1)

    with pytest.raises(RuleViolation, match=r"already passed.*check its year"):
        availability(engine, settings, AvailabilityRequest(type_code="checkup", day=yesterday))


def test_slots_on_another_day_come_with_a_note_saying_so(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    on_the_day = AvailabilityRequest(type_code="checkup", day=TUESDAY, weekday="tuesday")
    closed = AvailabilityRequest(type_code="checkup", day=SATURDAY)

    assert offered(engine, settings, on_the_day).note is None
    note = offered(engine, settings, closed).note
    assert note is not None
    assert "no free times on Saturday, January 9" in note


def test_a_date_that_is_not_the_day_of_the_week_asked_for_is_refused_with_the_right_one(
    engine: Engine, settings: Settings, clinic: Clinic
) -> None:
    miscounted = AvailabilityRequest(type_code="checkup", day=TUESDAY, weekday="wednesday")
    with pytest.raises(WrongWeekday) as refused:
        availability(engine, settings, miscounted)
    assert refused.value.message == (
        "2027-01-12 is a Tuesday, not a Wednesday. The nearest Wednesday is 2027-01-06 or "
        "2027-01-13. Call check_availability again with the date the caller means."
    )
    assert not counts_as_failure("WrongWeekday")

    # Never a day that has gone by, or today, which the caller would call today.
    miscounted = AvailabilityRequest(
        type_code="checkup", day=NOW.date() + timedelta(days=2), weekday="monday"
    )
    with pytest.raises(WrongWeekday, match="The nearest Monday is 2027-01-11\\."):
        availability(engine, settings, miscounted)
