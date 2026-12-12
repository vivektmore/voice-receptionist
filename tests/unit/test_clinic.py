from datetime import date, time
from importlib.resources import files

import pytest
from pydantic import ValidationError

from receptionist.clinic import (
    ACCEPTED_PLANS,
    CLINIC_NAME,
    HOLIDAYS,
    OPENING_HOURS,
    Weekday,
    hours_on,
    parse_clinic,
)

VALID_CONFIG = """
name: Test Clinic
hours:
  monday: {opens: "08:00", closes: "17:00"}
  tuesday: {opens: "08:00", closes: "17:00"}
  wednesday: {opens: "08:00", closes: "17:00"}
  thursday: {opens: "08:00", closes: "17:00"}
  friday: {opens: "08:00", closes: "14:00"}
  saturday: null
  sunday: null
accepted_plans: [Plan A, Plan B]
holidays:
  2026-12-25: Christmas Day
"""


def test_opening_hours_are_weekdays_with_short_friday() -> None:
    weekday = (time(8), time(17))
    assert {
        Weekday.MONDAY: weekday,
        Weekday.TUESDAY: weekday,
        Weekday.WEDNESDAY: weekday,
        Weekday.THURSDAY: weekday,
        Weekday.FRIDAY: (time(8), time(14)),
        Weekday.SATURDAY: None,
        Weekday.SUNDAY: None,
    } == OPENING_HOURS


def test_the_clinic_is_named_in_its_config() -> None:
    assert CLINIC_NAME == "Swanvik Dental Studio"
    assert parse_clinic(VALID_CONFIG).name == "Test Clinic"


def test_six_distinct_accepted_plans() -> None:
    assert len(ACCEPTED_PLANS) == 6
    assert len(set(ACCEPTED_PLANS)) == 6
    assert "Swanvik Dental PPO" in ACCEPTED_PLANS


def test_holidays_cover_2026_and_2027() -> None:
    assert date(2026, 12, 25) in HOLIDAYS
    assert date(2027, 1, 1) in HOLIDAYS
    assert all(day.year in (2026, 2027) for day in HOLIDAYS)


def test_hours_on_is_none_at_weekends_and_on_holidays() -> None:
    assert hours_on(date(2026, 12, 14)) == (time(8), time(17))
    assert hours_on(date(2026, 12, 18)) == (time(8), time(14))
    assert hours_on(date(2026, 12, 19)) is None
    assert hours_on(date(2026, 12, 20)) is None
    assert hours_on(date(2026, 12, 25)) is None


def test_clinic_config_ships_as_package_data() -> None:
    assert files("receptionist").joinpath("clinic.yaml").is_file()


def test_parse_clinic_reads_a_valid_config() -> None:
    config = parse_clinic(VALID_CONFIG)

    assert config.hours.friday is not None
    assert config.hours.friday.closes == time(14)
    assert config.hours.sunday is None
    assert config.holidays == {date(2026, 12, 25): "Christmas Day"}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('closes: "14:00"', 'closes: "07:00"'),
        ('closes: "14:00"', 'closes: "13:45"'),
        ("  sunday: null\n", ""),
        ("accepted_plans: [Plan A, Plan B]", "accepted_plans: []"),
        ("accepted_plans: [Plan A, Plan B]", "accepted_plans: [Plan A, Plan A]"),
    ],
    ids=["closes-before-opening", "off-the-half-hour", "missing-day", "no-plans", "duplicate"],
)
def test_parse_clinic_rejects_an_invalid_config(old: str, new: str) -> None:
    assert old in VALID_CONFIG
    with pytest.raises(ValidationError):
        parse_clinic(VALID_CONFIG.replace(old, new))
