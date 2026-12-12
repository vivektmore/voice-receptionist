"""The scripted conversations in `evals/scenarios` pass offline.

Offline runs drive the real `CallOrchestrator` with each scenario's scripted agent turns (a
`FakeVoiceSession`), a fake clock and a real Postgres (Testcontainers), and check the call
flow: tool order and results, the confirm step, the final database state, the handoff and
the fixed lines. They do not measure the model; live runs do.
"""

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine

from harness.database import eval_engine
from harness.offline import run_offline
from harness.scenario import SCENARIO_DIR, Scenario, load_scenarios

pytestmark = pytest.mark.anyio

EXPECTED_SCENARIOS = 18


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
