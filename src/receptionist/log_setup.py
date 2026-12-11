"""Process-wide logging settings, applied once by each entry point."""

import logging


def configure_logging() -> None:
    """Keep the Voice Live SDK at INFO: at DEBUG it logs every received message, caller audio
    and transcripts included."""
    logging.getLogger("azure.ai.voicelive").setLevel(logging.INFO)
