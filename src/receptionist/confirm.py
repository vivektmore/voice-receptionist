"""Stateless confirmation tokens for move and cancel.

A token is `<expiry>.<signature>`: an HMAC-SHA256, keyed with the access key, over the
appointment, the exact change (`target`), the call and the expiry. It proves the caller
was read this very change in this call within the last five minutes; nothing is stored.
"""

import hashlib
import hmac
from datetime import datetime, timedelta

from pydantic import SecretStr

from receptionist.errors import InvalidConfirmToken

TOKEN_LIFETIME = timedelta(minutes=5)


def issue(
    key: SecretStr, appointment_id: int, target: str, call_id: int | None, now: datetime
) -> str:
    expires = int((now + TOKEN_LIFETIME).timestamp())
    return f"{expires}.{_sign(key, appointment_id, target, call_id, expires)}"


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
    expires_text, _, signature = token.partition(".")
    if not (expires_text.isascii() and expires_text.isdigit()):
        raise InvalidConfirmToken
    expires = int(expires_text)
    expected = _sign(key, appointment_id, target, call_id, expires)
    if not hmac.compare_digest(signature.encode(), expected.encode()) or now.timestamp() >= expires:
        raise InvalidConfirmToken


def _sign(
    key: SecretStr, appointment_id: int, target: str, call_id: int | None, expires: int
) -> str:
    message = f"{appointment_id}|{target}|{call_id}|{expires}".encode()
    return hmac.new(key.get_secret_value().encode(), message, hashlib.sha256).hexdigest()
