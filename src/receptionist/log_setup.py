"""Process-wide logging settings, applied once by each entry point.

The app's own loggers (`receptionist.*`) write one JSON object per line to standard error:
`time`, `level`, `logger` and `message`, plus any fields a log call hands over as
`extra={"fields": {...}}` (the calls log's line for each finished call). They do not
propagate to the root logger, so a host's own handler never writes them twice. The Azure SDKs'
loggers are left at Python's default, warnings and up, so request URLs never reach the log.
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
