"""Confirmation tokens for move and cancel.

A token signs the appointment, the exact change read back (`target`) and the call, and is
valid for five minutes. It proves the caller was read this very change in this call; see
`tokens` for the format.
"""

from datetime import datetime, timedelta

from pydantic import SecretStr

from receptionist import tokens
from receptionist.errors import InvalidConfirmToken

TOKEN_LIFETIME = timedelta(minutes=5)


def issue(
    key: SecretStr, appointment_id: int, target: str, call_id: int | None, now: datetime
) -> str:
    subject = f"{appointment_id}|{target}"
    return tokens.issue(key, "confirm", subject, call_id, TOKEN_LIFETIME, now)


def verify(
    key: SecretStr,
    token: str,
    appointment_id: int,
    target: str,
    call_id: int | None,
    now: datetime,
) -> None:
    """Raise InvalidConfirmToken unless `token` was issued for exactly this change and call
    and has not expired."""
    if not tokens.is_valid(key, token, "confirm", f"{appointment_id}|{target}", call_id, now):
        raise InvalidConfirmToken
