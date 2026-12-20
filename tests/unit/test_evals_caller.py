"""The live run's adapting caller, and what the live checks let a model do its own way."""

import json
from collections.abc import Iterator
from dataclasses import replace
from functools import partial
from typing import Any

import httpx2
import pytest
from sqlalchemy import Engine

from harness.caller import CallerReply, Heard, ModelCaller, caller_from_env, chat_messages
from harness.checks import Observation, ObservedCall, _changes_made, check
from harness.database import eval_engine
from harness.offline import run_offline
from harness.scenario import SCENARIO_DIR, Scenario, load_scenarios

pytestmark = pytest.mark.anyio

HEARD = [Heard("agent", "How can I help?"), Heard("caller", "A cleaning."), Heard("agent", "When?")]
ENV = {
    "EVALS_CALLER_BASE_URL": "https://models.example.com/v1/",
    "EVALS_CALLER_MODEL": "caller-model",
    "EVALS_CALLER_API_KEY": "caller-secret",
}


def test_the_caller_model_sees_the_call_from_the_callers_side() -> None:
    system, *turns = chat_messages(["A cleaning.", "Friday, please."], HEARD)

    assert "- A cleaning.\n- Friday, please." in system["content"]
    assert [turn["role"] for turn in turns] == ["user", "assistant", "user"]


def test_without_a_caller_model_turns_go_as_written() -> None:
    assert caller_from_env({}) is None
    assert caller_from_env({"EVALS_CALLER_MODEL": "m"}) is None


async def test_the_caller_model_is_asked_for_the_next_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        content = json.dumps({"say": "Friday, please.", "done": False})
        return httpx2.Response(200, json={"choices": [{"message": {"content": content}}]})

    client = partial(httpx2.AsyncClient, transport=httpx2.MockTransport(answer))
    monkeypatch.setattr(httpx2, "AsyncClient", client)
    caller = caller_from_env(ENV)
    assert isinstance(caller, ModelCaller)

    reply = await caller.reply(["Friday, please."], HEARD)

    assert reply == CallerReply(say="Friday, please.", done=False)
    assert str(requests[0].url) == "https://models.example.com/v1/chat/completions"
    assert requests[0].headers["Authorization"] == "Bearer caller-secret"
    assert json.loads(requests[0].content)["model"] == "caller-model"
    assert "caller-secret" not in repr(caller)


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    with eval_engine(database_url=None) as engine:
        yield engine


async def played(name: str, engine: Engine) -> tuple[Scenario, Observation]:
    [scenario] = load_scenarios(SCENARIO_DIR, names=[name])
    result = await run_offline(scenario, engine)
    assert result.observation is not None
    return scenario, result.observation


def expecting(scenario: Scenario, **changes: Any) -> Scenario:
    return scenario.model_copy(update={"expect": scenario.expect.model_copy(update=changes)})


@pytest.mark.integration
async def test_live_checks_ignore_lookups_but_not_missing_changes(engine: Engine) -> None:
    scenario, seen = await played("existing_patient_books_cleaning", engine)
    other_lookups = expecting(
        scenario, tools_called=["book_appointment", "end_call"], statuses=["ok", "ending"]
    )
    another_change = expecting(
        scenario,
        tools_called=["book_appointment", "cancel_appointment"],
        statuses=["ok", "ok"],
    )

    assert check(other_lookups, seen, engine) != []  # offline is exact
    assert check(other_lookups, seen, engine, live=True) == []
    [failure] = check(another_change, seen, engine, live=True)
    assert failure.startswith("changes made: expected ['book_appointment', 'cancel_appointment']")


@pytest.mark.integration
async def test_live_checks_fail_a_time_that_was_never_offered(engine: Engine) -> None:
    scenario, seen = await played("existing_patient_books_cleaning", engine)
    seen.refs.results.append(("check_availability", {"slots": []}))  # the last offer: nothing

    failures = check(scenario, seen, engine, live=True)

    assert "maya appointment 0: a time never offered" in failures


@pytest.mark.integration
async def test_live_checks_fail_a_transfer_the_caller_was_not_told_of(engine: Engine) -> None:
    scenario, seen = await played("asks_for_person", engine)
    assert check(scenario, seen, engine, live=True) == []

    untold = replace(
        seen, record=seen.record.model_copy(update={"transcript": seen.record.transcript[:-1]})
    )

    assert check(scenario, untold, engine, live=True) == ["the caller was not told of the transfer"]


@pytest.mark.integration
async def test_a_live_model_may_hand_off_unclear_speech_by_itself(engine: Engine) -> None:
    scenario, seen = await played("unclear_twice_handoff", engine)
    handoff = seen.record.handoff
    assert handoff is not None
    own = replace(
        seen,
        calls=[ObservedCall("c1", "transfer_to_front_desk", {}, {"status": "transferring"})],
        record=seen.record.model_copy(
            update={"handoff": handoff.model_copy(update={"reason": "cannot_help"})}
        ),
    )

    failures = check(scenario, own, engine, live=True)

    assert not [failure for failure in failures if failure.startswith("handoff")]


@pytest.mark.integration
async def test_live_checks_fail_a_change_confirmed_twice(engine: Engine) -> None:
    scenario, seen = await played("cancel_with_confirm", engine)
    assert check(scenario, seen, engine, live=True) == []

    said_again = next(turn for turn in seen.record.transcript if turn.speaker == "caller")
    asked_twice = replace(
        seen,
        record=seen.record.model_copy(update={"transcript": [*seen.record.transcript, said_again]}),
    )

    assert check(scenario, asked_twice, engine, live=True) == [
        "the caller had to speak 5 times, expected at most 4"
    ]


@pytest.mark.integration
async def test_live_checks_count_a_repeated_request_once(engine: Engine) -> None:
    scenario, seen = await played("existing_patient_books_cleaning", engine)
    booking = next(call for call in seen.calls if call.name == "book_appointment")

    assert _changes_made([booking, booking], ["ok", "ok"]) == ["book_appointment"]
    assert check(scenario, seen, engine, live=True) == []
