"""Stateless signed tokens that expire: `<expiry>.<signature>`.

The signature is an HMAC-SHA256, keyed with the access key, over the token's purpose, what
it is about (`subject`), the call and the expiry. The purpose comes first, so a token of one
kind is never accepted as another. Nothing is stored.

The webhook secret is the one value that does not expire: Event Grid sends it back in the
query string of every event it delivers. It is derived from the access key, never the key
itself, because the address it sits in is stored at Azure.
"""

import hashlib
import hmac
from datetime import datetime, timedelta
from typing import Literal

from pydantic import SecretStr

# confirm, identity: clinic tool tokens. media, callback: the addresses Call Automation is
# given for one call. page: the call page's session cookie.
Purpose = Literal["confirm", "identity", "media", "callback", "page"]
_WEBHOOK = "webhook"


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


def webhook_secret(key: SecretStr) -> str:
    """The secret Event Grid must send back with each event (derived, so it never is the
    key)."""
    message = f"{_WEBHOOK}|event-grid".encode()
    return hmac.new(key.get_secret_value().encode(), message, hashlib.sha256).hexdigest()


def is_webhook_secret(key: SecretStr, candidate: str) -> bool:
    """Whether `candidate` is the webhook secret; never with a blank key."""
    if not key.get_secret_value().strip():
        return False
    return hmac.compare_digest(candidate.encode(), webhook_secret(key).encode())
