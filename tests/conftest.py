from pathlib import Path

import pytest

from receptionist.config import Settings

REQUIRED_ENV = {
    "DATABASE_URL": "postgresql+psycopg://receptionist:receptionist@localhost:5432/receptionist",
    "ACCESS_KEY": "test-access-key-test-access-key-test",
    "ACS_CONNECTION_STRING": "endpoint=https://acs.example.com/;accesskey=test-acs-secret",
    "VOICE_LIVE_ENDPOINT": "https://voice-live.example.com",
    "VOICE_LIVE_API_KEY": "test-voice-live-secret",
    "VOICE_LIVE_MODEL": "gpt-realtime-mini",
    "VOICE_LIVE_VOICE": "en-US-AvaNeural",
    "PUBLIC_BASE_URL": "https://receptionist.example.com",
}


@pytest.fixture
def required_env() -> dict[str, str]:
    return dict(REQUIRED_ENV)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """Isolate a test from the developer's shell environment and any local .env file."""
    for field_name in Settings.model_fields:
        monkeypatch.delenv(field_name.upper(), raising=False)
    monkeypatch.chdir(tmp_path)
    return monkeypatch


@pytest.fixture
def full_env(clean_env: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name, value in REQUIRED_ENV.items():
        clean_env.setenv(name, value)
    return clean_env


@pytest.fixture
def settings(full_env: pytest.MonkeyPatch) -> Settings:
    return Settings()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
