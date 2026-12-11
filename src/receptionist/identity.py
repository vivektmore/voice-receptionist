"""Identity tokens: proof that the caller was matched to a patient in this call.

`find_patient` (exactly one match on full name and birth date) and `register_patient` issue
one; booking, moving and cancelling act only for the patient it names. A token signs the
patient and the call and is valid for ten minutes; see `tokens` for the format. Caller ID
alone never yields one.
"""

from datetime import datetime, timedelta

from pydantic import SecretStr

from receptionist import tokens
from receptionist.errors import IdentityNotVerified

TOKEN_LIFETIME = timedelta(minutes=10)


def issue(key: SecretStr, patient_id: int, call_id: int | None, now: datetime) -> str:
    return tokens.issue(key, "identity", str(patient_id), call_id, TOKEN_LIFETIME, now)


def verify(
    key: SecretStr, token: str | None, patient_id: int, call_id: int | None, now: datetime
) -> None:
    """Raise IdentityNotVerified unless `token` was issued for this patient in this call and
    has not expired."""
    if token is None or not tokens.is_valid(key, token, "identity", str(patient_id), call_id, now):
        raise IdentityNotVerified
