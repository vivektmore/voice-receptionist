"""Process-wide logging settings, applied once by each entry point.

The app's own loggers (`receptionist.*`) write one JSON object per line to standard error:
`time`, `level`, `logger` and `message`, plus any fields a log call hands over as
`extra={"fields": {...}}` (the calls log's line for each finished call). They do not
propagate to the root logger, so a host's own handler never writes them twice. The Azure SDKs'
loggers are left at Python's default, warnings and up, so request URLs never reach the log.
uvicorn's own lines keep each request's path but lose its query string, which holds the
access key and the tokens.
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any, TextIO

APP_LOGGER = "receptionist"


class JsonFormatter(logging.Formatter):
    """One JSON object per record. An exception is named by its type only: its message or
    traceback could carry a caller's words."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            entry.update(fields)
        if record.exc_info and record.exc_info[0] is not None:
            entry["error"] = record.exc_info[0].__name__
        return json.dumps(entry, default=str)


class _AppHandler(logging.StreamHandler[TextIO]):
    """The app's own handler, so that configuring twice adds it once."""


# uvicorn names each request's path with its query string, in the access line and in its
# WebSocket lines. Every secret the app takes in an address is in that query string: the
# owner's `?key=`, the Event Grid webhook secret and the callback and media tokens.
SERVER_LOGGERS = ("uvicorn.access", "uvicorn.error")


class _DropQueryStrings(logging.Filter):
    """Cut the query string off every text argument of a server line, keeping the path."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                arg.partition("?")[0] if isinstance(arg, str) else arg for arg in record.args
            )
        return True


def configure_logging() -> None:
    """Keep the Voice Live SDK at INFO: at DEBUG it logs every received message, caller audio
    and transcripts included. Send the app's own INFO and up to standard error as JSON."""
    logging.getLogger("azure.ai.voicelive").setLevel(logging.INFO)
    app = logging.getLogger(APP_LOGGER)
    if not any(isinstance(handler, _AppHandler) for handler in app.handlers):
        handler = _AppHandler()
        handler.setFormatter(JsonFormatter())
        app.addHandler(handler)
    app.setLevel(logging.INFO)
    # The app's handler writes its lines; a host's root handler (uvicorn's, say) must not
    # write them a second time.
    app.propagate = False
    for name in SERVER_LOGGERS:
        server = logging.getLogger(name)
        if not any(isinstance(f, _DropQueryStrings) for f in server.filters):
            server.addFilter(_DropQueryStrings())
