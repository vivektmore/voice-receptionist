"""Stateless signed tokens that expire: `<expiry>.<signature>`.

The signature is an HMAC-SHA256, keyed with the access key, over the token's purpose, what
it is about (`subject`), the call and the expiry. The purpose comes first, so a token of one
kind is never accepted as another. Nothing is stored.
"""

import hashlib
import hmac
from datetime import datetime, timedelta
from typing import Literal

from pydantic import SecretStr

Purpose = Literal["confirm", "identity"]


def issue(
    key: SecretStr,
    purpose: Purpose,
    subject: str,
    call_id: int | None,
    lifetime: timedelta,
    now: datetime,
) -> str:
    expires = int((now + lifetime).timestamp())
    return f"{expires}.{_sign(key, purpose, subject, call_id, expires)}"


def is_valid(
    key: SecretStr,
    token: str,
    purpose: Purpose,
    subject: str,
    call_id: int | None,
    now: datetime,
) -> bool:
    """True when `token` was issued for exactly this purpose, subject and call, and has not
    expired."""
    expires_text, _, signature = token.partition(".")
    if not (expires_text.isascii() and expires_text.isdigit()):
        return False
    expires = int(expires_text)
    expected = _sign(key, purpose, subject, call_id, expires)
    return hmac.compare_digest(signature.encode(), expected.encode()) and (
        now.timestamp() < expires
    )


def _sign(key: SecretStr, purpose: Purpose, subject: str, call_id: int | None, expires: int) -> str:
    message = f"{purpose}|{subject}|{call_id}|{expires}".encode()
    return hmac.new(key.get_secret_value().encode(), message, hashlib.sha256).hexdigest()
