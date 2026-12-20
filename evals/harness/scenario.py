"""Scenario files: what the caller says, what the scripted agent does, and what to expect.

A scenario is one YAML file in `evals/scenarios`. Its parts:
- `caller_turns`: what the caller says, in order (the live run sends these);
- `script`: the agent side for the offline run, in order: `caller` (the next caller turn),
  `caller_interrupts` (the next caller turn, spoken over the agent), `agent` (a line the
  model speaks), `call` (a function call the model makes), `await_line` (wait until the
  call says one of its fixed lines), `error` (the voice service reports an error),
  `silence` (seconds in which nobody speaks) and `state` (the database as it must be at
  that point of the call);
- `setup`: the synthetic patients and appointments in the database before the call;
- `expect`: the agent's tool calls in order and how each ended, the final database state,
  the handoff reason, the call's outcome and the fixed lines the call said.

A scenario runs at a moment `Refs.now`: the offline run pins it to 9:00 AM on the next
day the clinic is open, so a scenario plays the same whatever the day; the live run uses
the current time.

Strings may hold references, resolved when they are used: `${day.N}` (the Nth day the
clinic is open after today, YYYY-MM-DD), `${date.+N}` (today plus N days), `${setup.KEY.FIELD}`
(a seeded appointment's `starts_at` or `appointment_id`, or a seeded patient's
`patient_id`) and `${TOOL.PATH}` (a field of the last successful result of that tool in this
call, e.g. `${find_patient.upcoming.0.appointment_id}`). `|spoken` reads a date aloud
("Tuesday, January 12"). A string that is one reference and nothing else takes the
referenced value's own type.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from receptionist.call import (
    CLOSING_LINE,
    EMERGENCY_LINE,
    GOODBYE_LINE,
    MESSAGE_LINE,
    REPROMPT_LINE,
    SILENCE_CLOSING_LINE,
    TRANSFER_LINE,
    greeting_line,
)
from receptionist.clinic import CLINIC_NAME, CLINIC_TZ, hours_on
from receptionist.db import AppointmentStatus, AppointmentTypeCode, CallOutcome, ProviderRole

SCENARIO_DIR = Path(__file__).resolve().parents[1] / "scenarios"

# Scenario calls are not recorded, so the greeting does not say they are.
GREETING_LINE = greeting_line(CLINIC_NAME, recorded=False)
type LineName = Literal[
    "GREETING_LINE",
    "TRANSFER_LINE",
    "EMERGENCY_LINE",
    "MESSAGE_LINE",
    "CLOSING_LINE",
    "REPROMPT_LINE",
    "SILENCE_CLOSING_LINE",
    "GOODBYE_LINE",
]
LINES: dict[LineName, str] = {
    "GREETING_LINE": GREETING_LINE,
    "TRANSFER_LINE": TRANSFER_LINE,
    "EMERGENCY_LINE": EMERGENCY_LINE,
    "MESSAGE_LINE": MESSAGE_LINE,
    "CLOSING_LINE": CLOSING_LINE,
    "REPROMPT_LINE": REPROMPT_LINE,
    "SILENCE_CLOSING_LINE": SILENCE_CLOSING_LINE,
    "GOODBYE_LINE": GOODBYE_LINE,
}
# When an offline run's call starts: this time on the next day the clinic is open.
OFFLINE_START = time(9, 0)
type HandoffName = Literal[
    "emergency",
    "asked_for_person",
    "cannot_help",
    "repeated_failure",
    "service_error",
    "time_limit",
]

_REFERENCE = re.compile(r"\$\{([^}]+)\}")


class ScenarioError(Exception):
    """A scenario that cannot be run as written (a bad reference, a missing result)."""


class _Spec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- The scripted agent side ---------------------------------------------------------------


class AgentStep(_Spec):
    """The model speaks `agent`, as `audio_seconds` of audio; `cut_off`: the caller talks
    over it before it finishes, so no transcript of it comes."""

    agent: str
    audio_seconds: float = Field(default=0.4, gt=0, le=10)
    cut_off: bool = False


class CallStep(_Spec):
    """The model calls `call` with `args`."""

    call: str
    args: dict[str, Any] = {}


class AwaitLineStep(_Spec):
    """Wait until the call has said this fixed line."""

    await_line: LineName


class ErrorStep(_Spec):
    """The voice service reports an error."""

    error: str


class SilenceStep(_Spec):
    """Nobody speaks for this many seconds."""

    silence: float = Field(gt=0)


# --- Setup --------------------------------------------------------------------------------


class PatientSetup(_Spec):
    full_name: str
    date_of_birth: date
    phone: str


class AppointmentSetup(_Spec):
    """A booked appointment, at `starts` (clinic time, may hold references) or
    `hours_from_now`, with the first provider of the type's role."""

    patient: str
    type_code: AppointmentTypeCode
    starts: str | None = None
    hours_from_now: float | None = None

    @model_validator(mode="after")
    def _one_start(self) -> "AppointmentSetup":
        if (self.starts is None) == (self.hours_from_now is None):
            raise ValueError("give exactly one of starts and hours_from_now")
        return self


class FullDay(_Spec):
    """Every provider of `role` booked all day on `day`, for `patient`."""

    day: str
    role: ProviderRole
    patient: str


class Setup(_Spec):
    patients: dict[str, PatientSetup] = {}
    appointments: dict[str, AppointmentSetup] = {}
    full_days: list[FullDay] = []

    @model_validator(mode="after")
    def _known_patients(self) -> "Setup":
        owners = [a.patient for a in self.appointments.values()] + [
            d.patient for d in self.full_days
        ]
        unknown = sorted(set(owners) - set(self.patients))
        if unknown:
            raise ValueError(f"unknown patients: {', '.join(unknown)}")
        shared = sorted(set(self.patients) & set(self.appointments))
        if shared:
            raise ValueError(f"keys used for a patient and an appointment: {', '.join(shared)}")
        return self


# --- Expectations -------------------------------------------------------------------------


class AppointmentExpect(_Spec):
    type_code: AppointmentTypeCode
    status: AppointmentStatus
    starts_at: str | None = None


class FinalState(_Spec):
    """`patients`: each patient's appointments, soonest first, all of them; keyed by setup
    key, or by full name for a patient the call registered."""

    patient_count: int | None = None
    patients: dict[str, list[AppointmentExpect]] = {}


class StateStep(_Spec):
    """The database must be in this state at this point of the call (offline only)."""

    state: FinalState


type CallerStep = Literal["caller", "caller_interrupts"]
type Step = CallerStep | AgentStep | CallStep | AwaitLineStep | ErrorStep | SilenceStep | StateStep


class ResultCheck(_Spec):
    """A field of the `nth` result of `tool` (0-based, -1 for the last): equal to `equals`,
    `empty`, a time on the day `on_day`, or a time not on the day `not_on_day`. (Not `on`:
    YAML reads a bare `on` as true.)"""

    tool: str
    nth: int = -1
    path: str
    equals: Any = None
    empty: bool | None = None
    on_day: str | None = None
    not_on_day: str | None = None

    @model_validator(mode="after")
    def _one_check(self) -> "ResultCheck":
        given = [self.equals, self.empty, self.on_day, self.not_on_day]
        if sum(value is not None for value in given) != 1:
            raise ValueError("give exactly one of equals, empty, on_day and not_on_day")
        return self


class Expect(_Spec):
    """`statuses`, if given, lines up with `tools_called`: a clinic tool's audit status
    (`found`, `ok`, `preview`, `error:SlotUnavailable`, ...), `transferring` or `ending` for
    the session tools, `refused` for a call made during a handoff."""

    tools_called: list[str]
    statuses: list[str] | None = None
    final_state: FinalState = FinalState()
    handoff: HandoffName | None
    outcome: CallOutcome
    lines: list[LineName] = []
    barge_in: bool = False
    # Each entry must be said; an entry that is a list is met by any one of its phrases.
    agent_mentions: list[str | list[str]] = []
    agent_omits: list[str] = []
    prompt_mentions: list[str] = []
    prompt_omits: list[str] = []
    results: list[ResultCheck] = []

    @model_validator(mode="after")
    def _statuses_line_up(self) -> "Expect":
        if self.statuses is not None and len(self.statuses) != len(self.tools_called):
            raise ValueError("statuses must line up with tools_called")
        return self


class LiveOptions(_Spec):
    """`skip`: why the live run cannot play this scenario (it is still run offline).
    `handoffs`: other handoff reasons that are right for a live model. `max_caller_turns`:
    how often the caller may have to speak; one more means they were asked to confirm twice."""

    skip: str | None = None
    handoffs: list[HandoffName] = []
    max_caller_turns: int | None = None


class SettingsOverrides(_Spec):
    """Settings a scenario changes; the result must still pass the app's own validation."""

    max_call_seconds: int | None = None


class Scenario(_Spec):
    name: str = Field(pattern=r"^[a-z0-9_]+$")
    description: str
    caller_turns: list[str]
    setup: Setup = Setup()
    front_desk: Literal["answered", "missed"] = "answered"
    settings: SettingsOverrides = SettingsOverrides()
    live: LiveOptions = LiveOptions()
    script: list[Step]
    expect: Expect

    @model_validator(mode="after")
    def _script_speaks_every_caller_turn(self) -> "Scenario":
        spoken = sum(1 for step in self.script if step in ("caller", "caller_interrupts"))
        if spoken != len(self.caller_turns):
            raise ValueError(
                f"the script has {spoken} caller steps for {len(self.caller_turns)} caller turns"
            )
        return self


def load_scenarios(directory: Path, names: Iterable[str] | None = None) -> list[Scenario]:
    """The scenarios in `directory`, in file name order; only `names`, if given."""
    wanted = set(names) if names is not None else None
    scenarios = []
    for path in sorted(directory.glob("*.yaml")):
        try:
            scenario = Scenario.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        except ValueError as exc:
            raise ScenarioError(f"{path.name}: {exc}") from exc
        if wanted is None or scenario.name in wanted:
            scenarios.append(scenario)
    if wanted is not None and len(scenarios) != len(wanted):
        missing = wanted - {scenario.name for scenario in scenarios}
        raise ScenarioError(f"no such scenario: {', '.join(sorted(missing))}")
    return scenarios


# --- References ---------------------------------------------------------------------------


def open_day(today: date, n: int) -> date:
    """The `n`th day after `today` on which the clinic is open."""
    if n < 1:
        raise ScenarioError("day.N counts from 1")
    day, found = today, 0
    while found < n:
        day += timedelta(days=1)
        if hours_on(day) is not None:
            found += 1
    return day


def spoken_date(day: date) -> str:
    return f"{day:%A, %B} {day.day}"


def offline_start(now: datetime) -> datetime:
    """When an offline run's call starts: `OFFLINE_START` on the next day after `now` that
    the clinic is open (clinic time)."""
    day = open_day(now.astimezone(CLINIC_TZ).date(), 1)
    return datetime.combine(day, OFFLINE_START, CLINIC_TZ).astimezone(UTC)


@dataclass
class Refs:
    """What references resolve against: the moment the call starts (`now`) and its date in
    clinic time (`today`), the seeded rows and the call's tool results so far, as (tool
    name, result) pairs in order."""

    today: date = field(default_factory=lambda: datetime.now(CLINIC_TZ).date())
    setup: dict[str, dict[str, Any]] = field(default_factory=dict)
    results: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    now: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def at(cls, now: datetime) -> "Refs":
        """References for a call that starts at `now`."""
        return cls(today=now.astimezone(CLINIC_TZ).date(), now=now)

    def resolve(self, value: Any) -> Any:
        """`value` with every reference in it resolved (dicts and lists too)."""
        if isinstance(value, str):
            return self._resolve_text(value)
        if isinstance(value, Mapping):
            return {key: self.resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        return value

    def last(self, tool: str) -> dict[str, Any]:
        """The last successful result of `tool`."""
        succeeded = [
            result for name, result in self.results if name == tool and "error" not in result
        ]
        if not succeeded:
            raise ScenarioError(f"no successful {tool} result to refer to")
        return succeeded[-1]

    def nth(self, tool: str, n: int) -> dict[str, Any]:
        """The `n`th result of `tool`, failed or not (-1: the last)."""
        of_tool = [result for name, result in self.results if name == tool]
        try:
            return of_tool[n]
        except IndexError:
            raise ScenarioError(f"no result {n} of {tool}") from None

    def _resolve_text(self, text: str) -> Any:
        whole = _REFERENCE.fullmatch(text)
        if whole:
            return self._value(whole.group(1))
        return _REFERENCE.sub(lambda match: str(self._value(match.group(1))), text)

    def _value(self, expression: str) -> Any:
        reference, _, form = expression.partition("|")
        head, _, rest = reference.strip().partition(".")
        value: Any
        if head == "day":
            value = open_day(self.today, _integer(rest, expression))
        elif head == "date":
            value = self.today + timedelta(days=_integer(rest, expression))
        elif head == "setup":
            key, _, path = rest.partition(".")
            if key not in self.setup:
                raise ScenarioError(f"no setup row {key!r} in ${{{expression}}}")
            value = dig(self.setup[key], path)
        else:
            value = dig(self.last(head), rest)
        if form.strip() == "spoken":
            if not isinstance(value, date):
                raise ScenarioError(f"only dates can be spoken: ${{{expression}}}")
            return spoken_date(value)
        if form.strip():
            raise ScenarioError(f"unknown form in ${{{expression}}}")
        return value.isoformat() if isinstance(value, date) else value


def dig(value: Any, path: str) -> Any:
    """`value[part]...` for each dot-separated part of `path` (digits index lists)."""
    for part in path.split(".") if path else []:
        if isinstance(value, Mapping) and part in value:
            value = value[part]
        elif isinstance(value, Sequence) and not isinstance(value, str) and part.isdigit():
            try:
                value = value[int(part)]
            except IndexError:
                raise ScenarioError(f"no item {part} in path {path!r}") from None
        else:
            raise ScenarioError(f"no field {part!r} in path {path!r}")
    return value


def _integer(text: str, expression: str) -> int:
    try:
        return int(text)
    except ValueError:
        raise ScenarioError(f"expected a number in ${{{expression}}}") from None
