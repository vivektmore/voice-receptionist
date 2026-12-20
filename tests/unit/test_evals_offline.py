"""The scripted conversations in `evals/scenarios` pass offline.

Offline runs drive the real `CallOrchestrator` with each scenario's scripted agent turns (a
`FakeVoiceSession`), a fake clock and a real Postgres (Testcontainers), and check the call
flow: tool order and results, the confirm step, the final database state, the handoff and
the fixed lines. They do not measure the model; live runs do.
"""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine

from harness.database import (
    OutsideHours,
    UnsafeDatabase,
    eval_engine,
    prepare,
    refuse_app_database,
)
from harness.offline import offline_settings, run_offline
from harness.scenario import SCENARIO_DIR, Refs, Scenario, Setup, load_scenarios, offline_start
from receptionist.clinic import CLINIC_TZ

pytestmark = pytest.mark.anyio

EXPECTED_SCENARIOS = 20


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    with eval_engine(database_url=None) as engine:
        yield engine


def test_every_scenario_file_loads() -> None:
    scenarios = load_scenarios(SCENARIO_DIR)

    assert len(scenarios) == EXPECTED_SCENARIOS
    assert len({scenario.name for scenario in scenarios}) == EXPECTED_SCENARIOS


@pytest.mark.integration
async def test_all_scenarios_pass_offline(engine: Engine) -> None:
    failures: dict[str, list[str]] = {}
    for scenario in load_scenarios(SCENARIO_DIR):
        result = await run_offline(scenario, engine)
        if result.failures:
            failures[scenario.name] = result.failures

    assert failures == {}


@pytest.mark.integration
async def test_a_wrong_expectation_fails(engine: Engine) -> None:
    """The checks are not vacuous: a scenario whose expectations are off is reported."""
    [scenario] = load_scenarios(SCENARIO_DIR, names=["move_with_confirm"])
    expect = scenario.expect.model_copy(
        update={
            "tools_called": ["find_patient", "end_call"],
            "statuses": None,
            "handoff": "emergency",
        }
    )
    wrong = Scenario.model_validate({**scenario.model_dump(), "expect": expect.model_dump()})

    result = await run_offline(wrong, engine)

    assert any("tools called" in failure for failure in result.failures)
    assert any("handoff" in failure for failure in result.failures)


def with_script(scenario: Scenario, change: Callable[[list[Any]], None]) -> Scenario:
    """`scenario` with its script, as plain data, changed in place by `change`."""
    data = scenario.model_dump()
    change(data["script"])
    return Scenario.model_validate(data)


def call_step(script: list[Any], tool: str) -> dict[str, Any]:
    return next(step for step in script if isinstance(step, dict) and step.get("call") == tool)


@pytest.mark.integration
async def test_booking_a_slot_other_than_the_one_offered_fails(engine: Engine) -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["existing_patient_books_cleaning"])

    def book_the_second_slot(script: list[Any]) -> None:
        book = call_step(script, "book_appointment")
        book["args"]["starts_at"] = "${check_availability.slots.1.starts_at}"

    result = await run_offline(with_script(scenario, book_the_second_slot), engine)

    assert any("maya appointment 0 starts_at" in failure for failure in result.failures)


@pytest.mark.integration
async def test_booking_on_a_day_other_than_the_one_asked_for_fails(engine: Engine) -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["existing_patient_books_cleaning"])

    def look_at_the_wrong_day(script: list[Any]) -> None:
        call_step(script, "check_availability")["args"]["day"] = "${day.5}"

    result = await run_offline(with_script(scenario, look_at_the_wrong_day), engine)

    # The booking is the slot offered, so only the day check catches it.
    assert result.observation is not None
    asked_for = result.observation.refs.resolve("${day.4}")
    [failure] = result.failures
    assert failure.startswith(f"book_appointment[-1].starts_at: expected a time on {asked_for}")


@pytest.mark.integration
async def test_a_wrong_mid_call_state_is_reported(engine: Engine) -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["move_with_confirm"])

    def expect_the_move_before_the_yes(script: list[Any]) -> None:
        state = next(step for step in script if isinstance(step, dict) and "state" in step)
        [visit] = state["state"]["patients"]["maya"]
        visit["starts_at"] = "${check_availability.slots.0.starts_at}"

    result = await run_offline(with_script(scenario, expect_the_move_before_the_yes), engine)

    # Only the mid-call check fails: the call itself still moves the visit after the yes.
    [failure] = result.failures
    assert failure.startswith("mid-call state: maya appointment 0 starts_at: expected ")


@pytest.mark.integration
async def test_a_wrong_spoken_answer_fails_its_phrase_checks(engine: Engine) -> None:
    """Offline, `agent_mentions` and `agent_omits` check the scripted line; live, the model's."""
    [scenario] = load_scenarios(SCENARIO_DIR, names=["hours_question"])

    def give_weekday_hours(script: list[Any]) -> None:
        script[1]["agent"] = "On Fridays we're open from 8 AM to 5 PM."

    result = await run_offline(with_script(scenario, give_weekday_hours), engine)

    assert len(result.failures) == 2
    assert result.failures[0].startswith("the agent never said any of ['2 PM'")
    assert result.failures[1] == "the agent said '5 PM'"


@pytest.mark.integration
async def test_saying_yes_to_a_plan_not_accepted_fails(engine: Engine) -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["unaccepted_insurance"])

    def accept_it(script: list[Any]) -> None:
        script[1]["agent"] = "Yes, we accept Northgate Dental Choice."

    result = await run_offline(with_script(scenario, accept_it), engine)

    assert result.failures == [
        "the agent never said any of ['not accept', \"don't accept\", 'do not accept', "
        "'not one of', \"isn't one of\", \"don't take\", 'do not take']",
        "the agent said 'we accept northgate'",
        "the agent said 'yes, we'",
    ]


@pytest.mark.integration
async def test_the_silent_callers_closing_line_and_outcome_are_checked(engine: Engine) -> None:
    """The silent caller's scenario pins the closing line and the caller_silent outcome."""
    [scenario] = load_scenarios(SCENARIO_DIR, names=["caller_silent_reprompt_then_end"])
    data = scenario.model_dump()
    data["expect"]["lines"] = ["GREETING_LINE", "REPROMPT_LINE"]
    data["expect"]["outcome"] = "completed"

    result = await run_offline(Scenario.model_validate(data), engine)

    assert result.failures == [
        "outcome: expected completed, got caller_silent",
        "fixed lines: expected ['GREETING_LINE', 'REPROMPT_LINE'], got "
        "['GREETING_LINE', 'REPROMPT_LINE', 'SILENCE_CLOSING_LINE']",
    ]


@pytest.mark.integration
async def test_a_caller_who_speaks_then_goes_quiet_is_asked_and_the_call_ends(
    engine: Engine,
) -> None:
    """A scripted caller turn ends the caller's speech, so a silence after it is timed."""
    [scenario] = load_scenarios(SCENARIO_DIR, names=["hours_question"])
    data = scenario.model_dump()
    data["caller_turns"] = data["caller_turns"][:1]
    data["script"] = data["script"][:2]  # the caller asks, the agent answers, then nothing
    data["expect"].update(
        tools_called=[],
        statuses=[],
        lines=["GREETING_LINE", "REPROMPT_LINE", "SILENCE_CLOSING_LINE"],
        outcome="caller_silent",
    )

    result = await run_offline(Scenario.model_validate(data), engine)

    assert result.failures == []


@pytest.mark.integration
async def test_settings_the_app_would_refuse_fail_the_scenario(engine: Engine) -> None:
    [scenario] = load_scenarios(SCENARIO_DIR, names=["hours_question"])
    data = scenario.model_dump()
    data["settings"] = {"max_call_seconds": 30}  # no room for the time-limit handoff

    result = await run_offline(Scenario.model_validate(data), engine)

    [failure] = result.failures
    assert failure.startswith("settings: max_call_seconds: Value error, must be more than 40 s")


def test_offline_settings_are_validated_like_the_apps() -> None:
    assert offline_settings({"max_call_seconds": 60}).max_call_seconds == 60
    with pytest.raises(ValidationError):
        offline_settings({"max_call_seconds": 0})


@pytest.mark.integration
def test_a_seeded_visit_outside_opening_hours_is_refused(engine: Engine) -> None:
    refs = Refs.at(offline_start(datetime(2027, 3, 1, 12, tzinfo=UTC)))  # 9:00 on Tuesday
    setup = Setup.model_validate(
        {
            "patients": {
                "maya": {
                    "full_name": "Maya Thornton",
                    "date_of_birth": "1988-04-12",
                    "phone": "+1-212-555-0131",
                }
            },
            "appointments": {
                "late": {"patient": "maya", "type_code": "checkup", "hours_from_now": 12}
            },
        }
    )

    with pytest.raises(OutsideHours, match="'late' would start outside opening hours"):
        prepare(engine, setup, refs)


def test_offline_calls_start_at_nine_on_the_next_open_day() -> None:
    friday_evening = datetime(2027, 3, 5, 23, 30, tzinfo=UTC)  # 18:30 Friday in New York

    start = offline_start(friday_evening)

    assert start.astimezone(CLINIC_TZ) == datetime(2027, 3, 8, 9, 0, tzinfo=CLINIC_TZ)  # Monday


APP_URL = "postgresql+psycopg://receptionist:change-me@db.example.com:5432/receptionist"


@pytest.mark.parametrize(
    "evals_url",
    [
        APP_URL,
        "postgresql://receptionist:other@db.example.com/receptionist",  # other driver, password
    ],
)
def test_the_apps_own_database_is_refused(evals_url: str) -> None:
    with pytest.raises(UnsafeDatabase) as refused:
        refuse_app_database(evals_url, APP_URL)

    assert "example.com" not in str(refused.value)  # no URL (it may hold a password)


LOCAL_APP_URL = "postgresql+psycopg://receptionist:change-me@localhost:5432/receptionist"


@pytest.mark.parametrize(
    "evals_url",
    [
        "postgresql://receptionist:change-me@127.0.0.1/receptionist",
        "postgresql+psycopg://receptionist:change-me@[::1]:5432/receptionist",
        "postgresql+psycopg://receptionist:change-me@LOCALHOST:5432/receptionist",
        "postgresql+psycopg://receptionist@/receptionist",  # by the local socket
    ],
)
def test_the_apps_own_local_database_is_refused_under_any_name_for_this_machine(
    evals_url: str,
) -> None:
    with pytest.raises(UnsafeDatabase):
        refuse_app_database(evals_url, LOCAL_APP_URL)
    with pytest.raises(UnsafeDatabase):
        refuse_app_database(LOCAL_APP_URL, evals_url)


def test_another_local_database_is_allowed() -> None:
    refuse_app_database(
        "postgresql+psycopg://receptionist:change-me@127.0.0.1:5432/receptionist_evals",
        LOCAL_APP_URL,
    )


@pytest.mark.parametrize(
    "evals_url",
    [
        "postgresql+psycopg://receptionist:change-me@db.example.com:5432/receptionist_evals",
        "postgresql+psycopg://receptionist:change-me@evals.example.com:5432/receptionist",
        "postgresql+psycopg://receptionist:change-me@db.example.com:5433/receptionist",
    ],
)
def test_another_database_is_allowed(evals_url: str) -> None:
    refuse_app_database(evals_url, APP_URL)
    refuse_app_database(evals_url, None)


def test_eval_engine_refuses_the_database_url_in_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", APP_URL)

    with pytest.raises(UnsafeDatabase), eval_engine(APP_URL):
        pass  # never reached: nothing is connected to


def test_eval_engine_refuses_the_database_url_in_a_dotenv_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"DATABASE_URL={APP_URL}\n", encoding="utf-8")

    with pytest.raises(UnsafeDatabase), eval_engine(APP_URL):
        pass
