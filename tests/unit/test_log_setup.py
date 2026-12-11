"""Process-wide logging setup, done once at the entry points."""

import logging
from collections.abc import Iterator
from typing import Any

import pytest

from receptionist import voice_session
from receptionist.config import Settings
from receptionist.log_setup import configure_logging
from receptionist.server import build_app


@pytest.fixture
def sdk_logger() -> Iterator[logging.Logger]:
    sdk = logging.getLogger("azure.ai.voicelive")
    level = sdk.level
    sdk.setLevel(logging.DEBUG)
    yield sdk
    sdk.setLevel(level)


def test_the_voice_sdk_never_logs_message_contents(sdk_logger: logging.Logger) -> None:
    configure_logging()

    assert sdk_logger.level == logging.INFO


def test_the_app_factory_configures_logging(
    full_env: pytest.MonkeyPatch, sdk_logger: logging.Logger
) -> None:
    build_app()

    assert sdk_logger.level == logging.INFO


def test_the_smoke_entry_configures_logging(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, sdk_logger: logging.Logger
) -> None:
    async def passing_smoke(_session: Any) -> int:
        return 0

    monkeypatch.setattr(voice_session, "load_settings", lambda: settings)
    monkeypatch.setattr(voice_session, "smoke", passing_smoke)

    with pytest.raises(SystemExit):
        voice_session.main(["--smoke"])

    assert sdk_logger.level == logging.INFO


@pytest.mark.anyio
async def test_opening_a_connection_leaves_logging_alone(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, sdk_logger: logging.Logger
) -> None:
    class Manager:
        async def __aenter__(self) -> object:
            return object()

    monkeypatch.setattr(voice_session, "connect", lambda **_kwargs: Manager())

    await voice_session.sdk_connector(settings)()

    assert sdk_logger.level == logging.DEBUG
