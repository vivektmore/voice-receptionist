import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, StaticPool, create_engine

from receptionist.config import Settings
from receptionist.server import build_app, create_app


@pytest.fixture
def reachable_database() -> Engine:
    return create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )


@pytest.fixture
def unreachable_database() -> Engine:
    return create_engine("sqlite:////no-such-directory/private-name.db")


def test_health_is_ok_when_the_database_answers(
    settings: Settings, reachable_database: Engine
) -> None:
    response = TestClient(create_app(settings, reachable_database)).get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "automation": "on"}


def test_health_shows_the_kill_switch(settings: Settings, reachable_database: Engine) -> None:
    paused = settings.model_copy(update={"automation_paused": True})
    response = TestClient(create_app(paused, reachable_database)).get("/health")

    assert response.json() == {"status": "ok", "automation": "paused"}


def test_pages_are_rate_limited_but_probes_are_not(
    settings: Settings, reachable_database: Engine
) -> None:
    client = TestClient(
        create_app(settings.model_copy(update={"rate_limit_per_minute": 2}), reachable_database)
    )
    assert [client.get("/calls").status_code for _ in range(2)] == [401, 401]
    blocked = client.get("/calls")
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert all(client.get(path).status_code == 200 for path in ("/live", "/health") * 3)


def test_health_is_503_without_details_when_the_database_is_down(
    settings: Settings, unreachable_database: Engine
) -> None:
    response = TestClient(create_app(settings, unreachable_database)).get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


def test_live_stays_ok_when_the_database_is_down(
    settings: Settings, unreachable_database: Engine
) -> None:
    # The platform restarts the app when this fails, which would cut off calls in progress.
    response = TestClient(create_app(settings, unreachable_database)).get("/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_build_app_loads_settings_from_environment(full_env: pytest.MonkeyPatch) -> None:
    app = build_app()

    assert app.state.settings.public_base_url == "https://receptionist.example.com"


def test_build_app_exits_when_settings_missing(clean_env: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit):
        build_app()


def test_app_starts_and_stops_with_its_own_engine(settings: Settings) -> None:
    # Entering the client runs the lifespan: the MCP session manager starts and stops.
    with TestClient(create_app(settings)) as client:
        response = client.get("/live")

    assert response.status_code == 200
