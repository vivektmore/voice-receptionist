"""Judging a finished call against its scenario's expectations; shared by both runs.

A check never stops at the first problem: it returns every failure it finds, each as one
line that says what was expected and what happened.
"""

import re
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import Engine

from harness.database import appointments_of, audit_statuses, patient_ids
from harness.scenario import LINES, FinalState, LineName, Refs, Scenario, ScenarioError, dig
from receptionist.call import TAKE_A_MESSAGE, TRANSFERRING, CallRecord
from receptionist.clinic import CLINIC_TZ, load_clinic
from receptionist.prompts import render_system_prompt
from receptionist.voice_session import END_CALL_TOOL, TRANSFER_TOOL

_SESSION_TOOLS = frozenset({TRANSFER_TOOL, END_CALL_TOOL})
# Tools that change the clinic's records: a live call is judged on these, not on lookups.
_WRITES = frozenset(
    {"register_patient", "book_appointment", "move_appointment", "cancel_appointment"}
)
# Lines the call says only when the model did not speak first; either way is right live.
_STAND_INS: frozenset[LineName | str] = frozenset({"TRANSFER_LINE", "GOODBYE_LINE"})
_FIRST_SLOT = "${check_availability.slots.0.starts_at}"
_REFUSALS = frozenset({TRANSFERRING, TAKE_A_MESSAGE})


@dataclass
class ObservedCall:
    """A function call the agent made, and the result the call sent back."""

    call_id: str
    name: str
    arguments: dict[str, Any]
    result: dict[str, Any] | None = None


@dataclass
class Observation:
    """What one call did. Offline-only measures are None on a live run."""

    call_id: int
    record: CallRecord
    calls: list[ObservedCall]
    said: list[str]
    refs: Refs
    rings: int = 0  # times the front desk was rung
    barge_ins: int | None = None
    audio_made: int | None = None
    audio_played: int | None = None
    conflicts: list[str] | None = None
    notes: list[str] = field(default_factory=list)


def check(
    scenario: Scenario, seen: Observation, engine: Engine, *, live: bool = False
) -> list[str]:
    """Every way the call differs from what the scenario expects.

    A live model is free in how it gets there, so `live` judges results: the changes that
    went through (not which lookups came before, or how the call was ended), any slot that
    was offered (not only the first), and that a transferred caller was told so (by the model
    or by the call's own line). Everything else is checked as offline.
    """
    expect = scenario.expect
    failures: list[str] = list(seen.notes)
    names = [call.name for call in seen.calls]
    if not live and names != expect.tools_called:
        failures.append(f"tools called: expected {expect.tools_called}, got {names}")
    statuses, audit_problem = _statuses(seen, engine)
    if audit_problem:
        failures.append(audit_problem)
    if live:
        wanted_writes = _writes(expect.tools_called, expect.statuses or [])
        writes = _changes_made(seen.calls, statuses)
        if writes != wanted_writes:
            failures.append(f"changes made: expected {wanted_writes}, got {writes}")
        turns = sum(turn.speaker == "caller" for turn in seen.record.transcript)
        most = scenario.live.max_caller_turns
        if most is not None and turns > most:
            failures.append(f"the caller had to speak {turns} times, expected at most {most}")
    elif expect.statuses is not None and statuses != expect.statuses:
        failures.append(f"tool statuses: expected {expect.statuses}, got {statuses}")
    also_right = scenario.live.handoffs if live else []
    if seen.record.handoff_reason not in (expect.handoff, *also_right):
        failures.append(f"handoff: expected {expect.handoff}, got {seen.record.handoff_reason}")
    rings = 1 if expect.handoff is not None else 0
    if seen.rings != rings:
        failures.append(f"front desk rung: expected {rings} times, got {seen.rings}")
    if seen.record.outcome != expect.outcome:
        failures.append(f"outcome: expected {expect.outcome}, got {seen.record.outcome}")
    lines = said_lines(seen.said)
    wanted_lines: list[LineName | str] = list(expect.lines)
    if live:
        lines = [line for line in lines if line not in _STAND_INS]
        wanted_lines = [line for line in wanted_lines if line not in _STAND_INS]
        if seen.record.outcome == "handed_off" and not _told(seen.record):
            failures.append("the caller was not told of the transfer")
    if lines != wanted_lines:
        failures.append(f"fixed lines: expected {wanted_lines}, got {lines}")
    failures.extend(state_failures(expect.final_state, scenario, seen.refs, engine, live=live))
    failures.extend(_results(scenario, seen.refs))
    agent_words = " ".join(turn.text for turn in seen.record.transcript if turn.speaker == "agent")
    for wanted in expect.agent_mentions:
        phrases = [wanted] if isinstance(wanted, str) else wanted
        if not any(said_phrase(phrase, agent_words) for phrase in phrases):
            failures.append(f"the agent never said {_any_of(phrases)}")
    for phrase in expect.agent_omits:
        if said_phrase(phrase, agent_words):
            failures.append(f"the agent said {phrase!r}")
    prompt = render_system_prompt(load_clinic(), seen.refs.today)
    failures.extend(f"the prompt lacks {p!r}" for p in expect.prompt_mentions if p not in prompt)
    failures.extend(f"the prompt holds {p!r}" for p in expect.prompt_omits if p in prompt)
    failures.extend(_barge_in(expect.barge_in, seen))
    if seen.conflicts:
        failures.append(f"responses asked for while one was running: {seen.conflicts}")
    return failures


def _writes(names: list[str], statuses: list[str]) -> list[str]:
    """The tools that changed something, in order."""
    pairs = zip(names, statuses, strict=False)
    return [name for name, status in pairs if name in _WRITES and status == "ok"]


def _changes_made(calls: list[ObservedCall], statuses: list[str]) -> list[str]:
    """`_writes` of the agent's calls. A retry that returned the same result again (the
    tools' idempotency keys) changed nothing more, so it is left out."""
    made: list[tuple[str, dict[str, Any] | None]] = []
    for call, status in zip(calls, statuses, strict=False):
        change = (call.name, call.result)
        if call.name in _WRITES and status == "ok" and change not in made:
            made.append(change)
    return [name for name, _ in made]


def _told(record: CallRecord) -> bool:
    """The agent's side said something after the caller's last words."""
    return bool(record.transcript) and record.transcript[-1].speaker == "agent"


def said_phrase(phrase: str, words: str) -> bool:
    """`phrase` is in `words` as whole words, ignoring case and the apostrophe's form:
    "2 PM" is not in "12 PM", and "don't" matches a curly apostrophe too."""
    pattern = rf"(?<!\w){re.escape(_plain(phrase))}(?!\w)"
    return re.search(pattern, _plain(words)) is not None


def _plain(text: str) -> str:
    return text.replace("\u2019", "'").casefold()


def said_lines(said: list[str]) -> list[LineName | str]:
    """The fixed lines the call said, by name; anything else as itself."""
    names: list[LineName | str] = []
    for text in said:
        rest = text
        while rest:
            name = next((n for n, line in LINES.items() if rest.startswith(line)), None)
            if name is None:
                names.append(rest)
                break
            names.append(name)
            rest = rest[len(LINES[name]) :].lstrip()
    return names


def _statuses(seen: Observation, engine: Engine) -> tuple[list[str], str | None]:
    """How each call ended (see `Expect.statuses`), and a problem if the audit trail does
    not hold exactly the clinic tool calls the agent made, in order."""
    audit = deque(audit_statuses(engine, seen.call_id))
    statuses: list[str] = []
    problem: str | None = None
    for call in seen.calls:
        result = call.result or {}
        if result.get("error") in _REFUSALS:
            statuses.append("refused")
        elif call.name in _SESSION_TOOLS:
            status = result.get("status")
            statuses.append(status if isinstance(status, str) else "error")
        elif audit and audit[0][0] == call.name[:64]:
            statuses.append(audit.popleft()[1])
        else:
            statuses.append("not audited")
            problem = problem or f"{call.name} was not audited under the call"
    if audit and problem is None:
        problem = f"audited calls the agent did not make: {list(audit)}"
    return statuses, problem


def _any_of(phrases: list[str]) -> str:
    return repr(phrases[0]) if len(phrases) == 1 else f"any of {phrases!r}"


def state_failures(
    final: FinalState, scenario: Scenario, refs: Refs, engine: Engine, *, live: bool = False
) -> list[str]:
    """Every way the database differs from `final`. Live, where `final` has the first slot
    offered, any slot of the last offer is right."""
    failures = []
    if final.patient_count is not None:
        count = len(patient_ids(engine))
        if count != final.patient_count:
            failures.append(f"patients: expected {final.patient_count}, got {count}")
    for key, expected in final.patients.items():
        try:
            patient_id = _patient(key, scenario, refs, engine)
            actual = appointments_of(engine, patient_id)
            if len(actual) != len(expected):
                failures.append(f"{key}: expected {len(expected)} appointments, got {len(actual)}")
                continue
            for index, (want, got) in enumerate(zip(expected, actual, strict=True)):
                wanted: dict[str, Any] = {"type_code": want.type_code, "status": want.status}
                if live and want.starts_at == _FIRST_SLOT:
                    offered = [_moment(s["starts_at"]) for s in _offered(refs)]
                    if got["starts_at"] not in offered:
                        failures.append(f"{key} appointment {index}: a time never offered")
                elif want.starts_at is not None:
                    wanted["starts_at"] = _moment(refs.resolve(want.starts_at))
                for name, value in wanted.items():
                    if got[name] != value:
                        failures.append(
                            f"{key} appointment {index} {name}: expected {value}, got {got[name]}"
                        )
        except ScenarioError as exc:
            failures.append(f"{key}: {exc}")
    return failures


def _offered(refs: Refs) -> list[dict[str, Any]]:
    slots: list[dict[str, Any]] = refs.last("check_availability")["slots"]
    return slots


def _patient(key: str, scenario: Scenario, refs: Refs, engine: Engine) -> int:
    if key in scenario.setup.patients:
        return int(refs.setup[key]["patient_id"])
    found = patient_ids(engine, key)
    if len(found) != 1:
        raise ScenarioError(f"expected one patient named {key!r}, found {len(found)}")
    return found[0]


def _results(scenario: Scenario, refs: Refs) -> list[str]:
    failures = []
    for result_check in scenario.expect.results:
        label = f"{result_check.tool}[{result_check.nth}].{result_check.path}"
        try:
            value = dig(refs.nth(result_check.tool, result_check.nth), result_check.path)
            if result_check.equals is not None:
                wanted = refs.resolve(result_check.equals)
                if value != wanted:
                    failures.append(f"{label}: expected {_short(wanted)}, got {_short(value)}")
            elif result_check.empty is not None:
                if (not value) != result_check.empty:
                    failures.append(
                        f"{label}: expected empty={result_check.empty}, got {_short(value)}"
                    )
            elif result_check.on_day is not None:
                day = str(refs.resolve(result_check.on_day))
                if _moment(value).astimezone(CLINIC_TZ).date().isoformat() != day:
                    failures.append(f"{label}: expected a time on {day}, got {value}")
            else:
                day = str(refs.resolve(result_check.not_on_day))
                if _moment(value).astimezone(CLINIC_TZ).date().isoformat() == day:
                    failures.append(f"{label}: expected a day other than {day}, got {value}")
        except ScenarioError as exc:
            failures.append(f"{label}: {exc}")
    return failures


def _barge_in(expected: bool, seen: Observation) -> list[str]:
    """With a barge-in, the agent's audio stops and the rest of it is dropped; without
    one, the caller hears all of it."""
    if seen.barge_ins is None or seen.audio_made is None or seen.audio_played is None:
        return []  # not measured (live runs send no caller audio)
    dropped = seen.audio_made - seen.audio_played
    if expected and not (seen.barge_ins and dropped):
        return [f"the barge-in did not cut the agent off (dropped {dropped} bytes of audio)"]
    if not expected and dropped:
        return [f"{dropped} bytes of agent audio were never played"]
    return []


def _short(value: Any, limit: int = 120) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _moment(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        raise ScenarioError(f"expected a time, got the date {value}")
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        raise ScenarioError(f"expected a time, got {value!r}") from None
