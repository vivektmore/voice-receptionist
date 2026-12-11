import pytest
from fastapi.testclient import TestClient

from receptionist.config import Settings
from receptionist.server import build_app, create_app


def test_health_returns_ok(settings: Settings) -> None:
    client = TestClient(create_app(settings))

    response = client.get("/health")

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
        response = client.get("/health")

    assert response.status_code == 200
