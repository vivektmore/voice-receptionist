"""Process-wide logging settings, applied once by each entry point.

The app's own loggers (`receptionist.*`) write one JSON object per line to standard error:
`time`, `level`, `logger` and `message`, plus any fields a log call hands over as
`extra={"fields": {...}}` (the calls log's line for each finished call). They do not
propagate to the root logger, so a host's own handler never writes them twice. The Azure SDKs'
loggers are left at Python's default, warnings and up, so request URLs never reach the log.
uvicorn's request and error lines are written the same way.
Both the app's handler and uvicorn's server loggers scrub URL query strings, secrets, and PII
(emails, phone numbers, and sensitive structured fields) before emitting.
"""

import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, TextIO

APP_LOGGER = "receptionist"

_REDACTED = "[REDACTED]"
_SENSITIVE_FIELD_KEYS = {
    "api_key",
    "authorization",
    "body",
    "caller_name",
    "caller_need",
    "date_of_birth",
    "dob",
    "email",
    "full_name",
    "name",
    "password",
    "phone",
    "phone_number",
    "secret",
    "token",
    "transcript",
}
_QUERY_PATTERN = re.compile(r"(/[^\s\"'?#]*)\?[^\s\"'#]+")
_AUTH_SCHEME_PATTERN = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_SENSITIVE_KV_PATTERN = re.compile(
    r"(?i)\b(authorization|api[_-]?key|access[_-]?key|password|secret)(\s*[:=]\s*)"
    r"(?!bearer\b|basic\b)[^\s,;\"']+"
)
_EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_PATTERN = re.compile(
    r"(?<![\d.])"
    r"(?:\+\d{7,15}"
    r"|(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)[\s.-]?|\d{3}[\s.-])\d{3}[\s.-]\d{4}"
    r"|\+\d{1,3}(?:[\s-]\d{2,4}){2,4}"
    r"|\b\d{3}-\d{4}\b)"
    r"(?![\d.])"
)


def redact_text(text: str) -> str:
    """Strip URL query strings and mask secrets, emails, and phone numbers."""
    text = _QUERY_PATTERN.sub(r"\1", text)
    text = _AUTH_SCHEME_PATTERN.sub(rf"\1 {_REDACTED}", text)
    text = _SENSITIVE_KV_PATTERN.sub(rf"\1\2{_REDACTED}", text)
    text = _EMAIL_PATTERN.sub("[REDACTED_EMAIL]", text)
    return _PHONE_PATTERN.sub("[REDACTED_PHONE]", text)


def _redact_value(value: object) -> object:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return redact_fields(value)
    if isinstance(value, list | tuple):
        return [_redact_value(item) for item in value]
    return value


def _redact_field(name: str, value: object) -> object:
    if name.lower() in _SENSITIVE_FIELD_KEYS:
        return _REDACTED
    return _redact_value(value)


def redact_fields(fields: Mapping[object, object]) -> dict[str, object]:
    """Recursively mask sensitive keys and PII/secret patterns in structured log fields."""
    return {str(key): _redact_field(str(key), value) for key, value in fields.items()}


class RedactingFilter(logging.Filter):
    """Scrub URL query strings, secrets, and PII from log messages and structured fields."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_text(record.getMessage())
        record.args = None
        fields = record.__dict__.get("fields")
        if isinstance(fields, Mapping):
            record.__dict__["fields"] = redact_fields(fields)
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per record. An exception is named by its type only: its message or
    traceback could carry a caller's words."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        fields = record.__dict__.get("fields")
        if isinstance(fields, Mapping):
            entry.update(redact_fields(fields))
        if record.exc_info and record.exc_info[0] is not None:
            entry["error"] = record.exc_info[0].__name__
        return json.dumps(entry, default=str)


class _AppHandler(logging.StreamHandler[TextIO]):
    """The app's own handler, so that configuring twice adds it once."""


# uvicorn names each request's path with its query string, in the access line and in its
# WebSocket lines. Every secret the app takes in an address is in that query string: the
# owner's `?key=`, the Event Grid webhook secret and the callback and media tokens.
SERVER_LOGGERS = ("uvicorn.access", "uvicorn.error")


def configure_logging() -> None:
    """Keep the Voice Live SDK at INFO: at DEBUG it logs every received message, caller audio
    and transcripts included. Send the app's own INFO and up to standard error as JSON."""
    logging.getLogger("azure.ai.voicelive").setLevel(logging.INFO)
    app = logging.getLogger(APP_LOGGER)
    if not any(isinstance(handler, _AppHandler) for handler in app.handlers):
        handler = _AppHandler()
        handler.addFilter(RedactingFilter())
        handler.setFormatter(JsonFormatter())
        app.addHandler(handler)
    app.setLevel(logging.INFO)
    # The app's handler writes its lines; a host's root handler (uvicorn's, say) must not
    # write them a second time.
    app.propagate = False
    # The server's lines go out through a JSON handler too. uvicorn's own would print a crashed
    # request as plain text, which the failure alert in infra/main.tf can't read, with the
    # exception's message; and its access formatter fails on a line the filter has scrubbed.
    for name in SERVER_LOGGERS:
        server = logging.getLogger(name)
        if not any(isinstance(f, RedactingFilter) for f in server.filters):
            server.addFilter(RedactingFilter())
        if not any(isinstance(h, _AppHandler) for h in server.handlers):
            json_handler = _AppHandler()
            json_handler.setFormatter(JsonFormatter())
            server.handlers = [json_handler]
        server.propagate = False
