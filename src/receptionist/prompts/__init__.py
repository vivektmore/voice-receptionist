"""The voice agent's system prompt, rendered from `system.md` and the clinic config only.

Nothing a caller says goes into the system prompt: its only inputs are the clinic config and
today's date, so caller speech reaches the model as conversation, never as instructions.
"""

from datetime import date, datetime, time, timedelta
from importlib.resources import files
from string import Template

from receptionist.clinic import CLINIC_TZ, ClinicConfig, Weekday

CLOSURE_HORIZON_DAYS = 60
CALENDAR_DAYS = 14


def render_system_prompt(clinic: ClinicConfig, today: date | None = None) -> str:
    """The system prompt for `clinic`; `today` defaults to the current date in clinic time."""
    today = today or datetime.now(CLINIC_TZ).date()
    template = Template(
        files("receptionist").joinpath("prompts/system.md").read_text(encoding="utf-8")
    )
    return template.substitute(
        clinic_name=clinic.name,
        today=_long_date(today),
        calendar=_calendar(clinic, today),
        hours=_hours(clinic),
        accepted_plans="\n".join(f"- {plan}" for plan in clinic.accepted_plans),
        closures=_closures(clinic, today),
    )


def _calendar(clinic: ClinicConfig, today: date) -> str:
    """The coming two weeks, a day a line: models look a date up far better than they count."""
    lines = []
    for ahead in range(CALENDAR_DAYS + 1):
        day = today + timedelta(days=ahead)
        notes = [{0: "today", 1: "tomorrow"}.get(ahead, "")]
        if day in clinic.holidays:
            notes.append(f"closed, {clinic.holidays[day]}")
        elif getattr(clinic.hours, Weekday(day.weekday()).name.lower()) is None:
            notes.append("closed")
        note = "; ".join(filter(None, notes))
        lines.append(f"- {day:%A} {day.isoformat()}" + (f" ({note})" if note else ""))
    return "\n".join(lines)


def _hours(clinic: ClinicConfig) -> str:
    lines = []
    for day in Weekday:
        name = day.name.capitalize()
        hours = getattr(clinic.hours, day.name.lower())
        if hours is None:
            lines.append(f"- {name}: closed")
        else:
            lines.append(f"- {name}: {_clock(hours.opens)} to {_clock(hours.closes)}")
    return "\n".join(lines)


def _closures(clinic: ClinicConfig, today: date) -> str:
    horizon = today + timedelta(days=CLOSURE_HORIZON_DAYS)
    upcoming = sorted(
        (day, name) for day, name in clinic.holidays.items() if today <= day <= horizon
    )
    if not upcoming:
        return f"- No closures in the next {CLOSURE_HORIZON_DAYS} days."
    return "\n".join(f"- {_long_date(day)}: {name}" for day, name in upcoming)


def _long_date(day: date) -> str:
    return f"{day:%A, %B} {day.day}, {day.year}"


def _clock(moment: time) -> str:
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"
