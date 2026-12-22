"""Process-wide logging setup, done once at the entry points."""

import io
import json
import logging
import logging.config
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from uvicorn.config import LOGGING_CONFIG

from receptionist import voice_session
from receptionist.calls_log import log_call
from receptionist.config import Settings
from receptionist.db import Call
from receptionist.log_setup import (
    JsonFormatter,
    RedactingFilter,
    configure_logging,
    redact_fields,
    redact_text,
)
from receptionist.server import build_app


def _sample_value(tag: str) -> str:
    return "-".join(("unit", "sample", tag))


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


def test_a_crashed_request_is_one_json_error_line(
    app_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    """The failure alert reads `level`, so uvicorn's crash line has to be JSON like the app's."""
    logging.config.dictConfig(LOGGING_CONFIG)
    configure_logging()

    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "10.0.0.1:5000", "GET", "/calls?key=owner-key", "1.1", 500
    )
    try:
        raise RuntimeError("a caller's words")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application\n")

    out, err = capsys.readouterr()
    access, crash = (json.loads(line) for line in (out + err).splitlines())
    assert "/calls" in access["message"] and "owner-key" not in access["message"]
    assert (crash["level"], crash["error"]) == ("ERROR", "RuntimeError")
    assert "a caller's words" not in err


def test_redact_text_strips_query_strings_secrets_and_pii() -> None:
    bearer_val = _sample_value("alpha")
    kv_val = _sample_value("beta")
    acs_val = _sample_value("gamma")
    kv_pair = "=".join(("password", kv_val))
    acs_pair = "=".join(("accesskey", acs_val))
    raw = (
        f'10.0.0.1:5000 - "GET /calls?k={kv_val}&email=jane@example.com HTTP/1.1" 200 '
        f"Authorization: Bearer {bearer_val} {kv_pair} {acs_pair} "
        "jane.doe@example.com 555-0142 +12125550142 +1 (555) 010-0123 Call 7 finished"
    )
    scrubbed = redact_text(raw)
    assert bearer_val not in scrubbed
    assert kv_val not in scrubbed
    assert acs_val not in scrubbed
    assert "jane@example.com" not in scrubbed
    assert "jane.doe@example.com" not in scrubbed
    assert "555-0142" not in scrubbed
    assert "2125550142" not in scrubbed
    assert "010-0123" not in scrubbed
    assert "GET /calls HTTP/1.1" in scrubbed
    assert "10.0.0.1:5000" in scrubbed
    assert "Call 7 finished" in scrubbed


def test_redact_fields_masks_sensitive_keys_and_nested_values() -> None:
    bearer_val = _sample_value("alpha")
    scrubbed = redact_fields(
        {
            "caller_name": "Bo Chen",
            "phone": "+12125550142",
            "email": "bo@example.com",
            "transcript": "My tooth hurts",
            "authorization": f"Bearer {bearer_val}",
            "call_id": 7,
            "latency_ms_p50": 500,
            "nested": {"note": "Call +1-212-555-0101", "items": ["a@example.com", 2]},
        }
    )
    assert scrubbed == {
        "caller_name": "[REDACTED]",
        "phone": "[REDACTED]",
        "email": "[REDACTED]",
        "transcript": "[REDACTED]",
        "authorization": "[REDACTED]",
        "call_id": 7,
        "latency_ms_p50": 500,
        "nested": {"note": "Call [REDACTED_PHONE]", "items": ["[REDACTED_EMAIL]", 2]},
    }


def test_app_and_server_loggers_redact_pii_and_secrets(app_logger: logging.Logger) -> None:
    configure_logging()
    configure_logging()

    [handler] = [h for h in app_logger.handlers if isinstance(h.formatter, JsonFormatter)]
    assert sum(isinstance(f, RedactingFilter) for f in handler.filters) == 1
    stream = io.StringIO()
    handler.setStream(stream)  # type: ignore[attr-defined]

    bearer_val = _sample_value("delta")
    logger = logging.getLogger("receptionist.calls_log")
    logger.info(
        "Caller %s (%s) sent Bearer %s",
        "bo@example.com",
        "+12125550142",
        bearer_val,
        extra={"fields": {"call_id": 9, "caller_name": "Bo Chen", "phone": "+12125550142"}},
    )

    [line] = [json.loads(raw) for raw in stream.getvalue().splitlines()]
    assert line["call_id"] == 9
    assert line["caller_name"] == "[REDACTED]"
    assert line["phone"] == "[REDACTED]"
    assert "bo@example.com" not in line["message"]
    assert "2125550142" not in line["message"]
    assert bearer_val not in line["message"]
    assert "[REDACTED_EMAIL]" in line["message"]
    assert "[REDACTED_PHONE]" in line["message"]


def test_a_failed_call_logs_the_fields_the_failure_alert_reads(app_logger: logging.Logger) -> None:
    # The alert's query in infra/main.tf looks for these names; renaming one would silence it.
    configure_logging()
    stream = io.StringIO()
    handler = app_logger.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(stream)

    log_call(Call(id=7, channel="browser", started_at=datetime.now(UTC), outcome="error"))
    logging.getLogger("receptionist.calling").error("Call 7: the call failed: RuntimeError")

    finished, error = (json.loads(line) for line in stream.getvalue().splitlines())
    assert (finished["event"], finished["outcome"]) == ("call_finished", "error")
    assert error["level"] == "ERROR"
