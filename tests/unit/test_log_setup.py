"""Process-wide logging setup, done once at the entry points."""

import io
import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest

from receptionist import voice_session
from receptionist.config import Settings
from receptionist.log_setup import JsonFormatter, configure_logging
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


def test_the_apps_own_logs_are_json_lines(app_logger: logging.Logger) -> None:
    configure_logging()
    configure_logging()  # the entry points may both run in one process

    [handler] = [h for h in app_logger.handlers if isinstance(h.formatter, JsonFormatter)]
    assert app_logger.level == logging.INFO
    stream = io.StringIO()
    handler.setStream(stream)  # type: ignore[attr-defined]
    logger = logging.getLogger("receptionist.calls_log")
    logger.debug("not shown")
    logger.info("Call %s finished", 3, extra={"fields": {"call_id": 3, "cost_usd": None}})
    try:
        raise ValueError("a caller's words")
    except ValueError:
        logger.exception("Call %s: it failed", 3)

    finished, failed = (json.loads(line) for line in stream.getvalue().splitlines())
    assert finished.pop("time")
    assert finished == {
        "level": "INFO",
        "logger": "receptionist.calls_log",
        "message": "Call 3 finished",
        "call_id": 3,
        "cost_usd": None,
    }
    assert (failed["level"], failed["error"]) == ("ERROR", "ValueError")
    assert "a caller's words" not in stream.getvalue()


def test_the_apps_lines_are_written_once_even_under_a_root_handler(
    app_logger: logging.Logger,
) -> None:
    """A host (uvicorn, say) may log through the root logger too: the app's lines go out
    through the app's own handler only, not a second time through the root's."""
    root = logging.getLogger()
    host = logging.StreamHandler(io.StringIO())
    root.addHandler(host)
    try:
        configure_logging()
        [handler] = [h for h in app_logger.handlers if isinstance(h.formatter, JsonFormatter)]
        stream = io.StringIO()
        handler.setStream(stream)  # type: ignore[attr-defined]

        logging.getLogger("receptionist.calls_log").info("Call %s finished", 3)
    finally:
        root.removeHandler(host)

    assert app_logger.propagate is False
    assert len(stream.getvalue().splitlines()) == 1
    assert host.stream.getvalue() == ""


@pytest.mark.parametrize(
    ("logger_name", "message", "path"),
    [
        # uvicorn's access line: client, method, path with query, HTTP version, status
        ("uvicorn.access", '%s - "%s %s HTTP/%s" %d', "/?key=owner-access-key"),
        ("uvicorn.access", '%s - "%s %s HTTP/%s" %d', "/api/events/incoming?token=hook-secret"),
        (
            "uvicorn.access",
            '%s - "%s %s HTTP/%s" %d',
            "/api/events/callback?call=7&token=callback-token",
        ),
        # uvicorn's WebSocket line: client, path with query
        ("uvicorn.error", '%s - "WebSocket %s" [accepted]', "/media/7?token=media-token"),
    ],
)
def test_server_lines_never_carry_the_query_string(
    logger_name: str, message: str, path: str
) -> None:
    """Every secret the app takes in an address (the owner's key, the webhook secret, the
    callback and media tokens) is in its query string, so server lines drop it."""
    configure_logging()
    configure_logging()
    logger = logging.getLogger(logger_name)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger.addHandler(handler)
    try:
        if logger_name == "uvicorn.access":
            logger.warning(message, "10.0.0.1:5000", "GET", path, "1.1", 200)
        else:
            logger.warning(message, "10.0.0.1:5000", path)
    finally:
        logger.removeHandler(handler)

    line = stream.getvalue()
    assert path.partition("?")[0] in line
    assert "?" not in line
    assert path.partition("?")[2] not in line
