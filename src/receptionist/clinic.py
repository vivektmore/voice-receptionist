"""Clinic facts the agent may state: its name, opening hours, accepted insurance plans and
holidays.

The values live in `clinic.yaml` (shipped with the package) and are validated on import.
"""

from datetime import date, time
from enum import IntEnum
from importlib.resources import files
from typing import Self
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CLINIC_TZ = ZoneInfo("America/New_York")


class Weekday(IntEnum):
    """Day of the week, numbered like `date.weekday()`."""

    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class OpeningHours(_Frozen):
    opens: time
    closes: time

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.opens >= self.closes:
            raise ValueError("the clinic must open before it closes")
        # Appointments start on a half-hour grid, so hours must sit on it too.
        if any(t.minute % 30 or t.second or t.microsecond for t in (self.opens, self.closes)):
            raise ValueError("opening hours must be on the half hour")
        return self


class WeeklyHours(_Frozen):
    """Hours for every day of the week; `None` means closed all day."""

    monday: OpeningHours | None
    tuesday: OpeningHours | None
    wednesday: OpeningHours | None
    thursday: OpeningHours | None
    friday: OpeningHours | None
    saturday: OpeningHours | None
    sunday: OpeningHours | None


class ClinicConfig(_Frozen):
    name: str = Field(min_length=1)
    hours: WeeklyHours
    accepted_plans: list[str] = Field(min_length=1)
    holidays: dict[date, str] = {}

    @field_validator("accepted_plans")
    @classmethod
    def _unique(cls, plans: list[str]) -> list[str]:
        if len(set(plans)) != len(plans):
            raise ValueError("accepted plans must be unique")
        return plans


def parse_clinic(text: str) -> ClinicConfig:
    return ClinicConfig.model_validate(yaml.safe_load(text))


def load_clinic() -> ClinicConfig:
    """The clinic config shipped with the package."""
    return parse_clinic(files("receptionist").joinpath("clinic.yaml").read_text(encoding="utf-8"))


_CLINIC = load_clinic()

OPENING_HOURS: dict[Weekday, tuple[time, time] | None] = {
    day: (hours.opens, hours.closes)
    if (hours := getattr(_CLINIC.hours, day.name.lower())) is not None
    else None
    for day in Weekday
}
CLINIC_NAME: str = _CLINIC.name
ACCEPTED_PLANS: list[str] = list(_CLINIC.accepted_plans)
HOLIDAYS: dict[date, str] = dict(_CLINIC.holidays)


def hours_on(day: date) -> tuple[time, time] | None:
    """Opening and closing time on `day`, or `None` if the clinic is closed."""
    if day in HOLIDAYS:
        return None
    return OPENING_HOURS[Weekday(day.weekday())]
