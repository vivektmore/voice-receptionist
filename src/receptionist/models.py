"""Inputs and outputs of the clinic tools, validated at the boundary.

Outputs carry only what the agent needs: ids to refer back to, clinic-local times and a
short English summary it can read to the caller.
"""

import re
from datetime import date
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, StringConstraints

from receptionist.db import AppointmentStatus, AppointmentTypeCode

# North American numbering: area and exchange codes never start with 0 or 1.
_US_PHONE = re.compile(r"^(?:\+?1)?([2-9]\d{2})([2-9]\d{2})(\d{4})$")
_PHONE_PUNCTUATION = re.compile(r"[\s().-]")


def normalize_phone(raw: str) -> str:
    """A US phone number in the stored form `+1-xxx-xxx-xxxx`; raises ValueError otherwise."""
    match = _US_PHONE.match(_PHONE_PUNCTUATION.sub("", raw))
    if match is None:
        raise ValueError("expected a US phone number with area code")
    return "+1-" + "-".join(match.groups())


def normalize_name(raw: str) -> str:
    """Collapse runs of whitespace, so names compare and store the same way."""
    return " ".join(raw.split())


FullName = Annotated[
    str, StringConstraints(min_length=1, max_length=200), AfterValidator(normalize_name)
]
Phone = Annotated[str, StringConstraints(max_length=32), AfterValidator(normalize_phone)]
IdempotencyKey = Annotated[str, StringConstraints(min_length=1, max_length=200)]
WeekdayName = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
ConfirmToken = Annotated[str, StringConstraints(max_length=200)]
# Optional in the schema so a missing token is refused as an unverified caller (and audited)
# rather than as a malformed request.
IdentityToken = Annotated[str, StringConstraints(max_length=200)] | None


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AvailabilityRequest(_Model):
    type_code: AppointmentTypeCode
    day: date
    weekday: WeekdayName | None = None
    provider_name: Annotated[str, StringConstraints(max_length=100)] | None = None


class FindPatientRequest(_Model):
    full_name: FullName
    date_of_birth: date
    phone: Phone | None = None


class RegisterPatientRequest(_Model):
    full_name: FullName
    date_of_birth: date
    phone: Phone
    idempotency_key: IdempotencyKey


class BookRequest(_Model):
    patient_id: int
    identity_token: IdentityToken = None
    type_code: AppointmentTypeCode
    starts_at: AwareDatetime
    provider_id: int | None = None
    idempotency_key: IdempotencyKey


class MoveRequest(_Model):
    patient_id: int
    identity_token: IdentityToken = None
    appointment_id: int
    new_starts_at: AwareDatetime
    confirm_token: ConfirmToken | None = None
    idempotency_key: IdempotencyKey


class CancelRequest(_Model):
    patient_id: int
    identity_token: IdentityToken = None
    appointment_id: int
    confirm_token: ConfirmToken | None = None
    idempotency_key: IdempotencyKey


class SlotOut(_Model):
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    provider_id: int
    provider_name: str
    summary: str


class Availability(_Model):
    """`note` is for the model: without it, slots of another day are offered as if they were
    on the day the caller asked for."""

    slots: list[SlotOut]
    note: str | None = None


class AppointmentOut(_Model):
    appointment_id: int
    type_code: AppointmentTypeCode
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    provider_name: str
    status: AppointmentStatus
    summary: str


class PatientMatch(_Model):
    """`patient_id`, `identity_token` and `upcoming` are set only when exactly one patient
    matches. Pass the token with that patient_id to book, move or cancel in this call.
    `next_step` is for the model: with visits to change, it would otherwise ask the caller to
    confirm before the preview and again after it, whatever the prompt says; without a match,
    it would offer to register a patient whose name it misspelled."""

    status: Literal["found", "not_found", "ambiguous"]
    patient_id: int | None = None
    identity_token: str | None = None
    upcoming: list[AppointmentOut] = []
    next_step: str | None = None


class PatientOut(_Model):
    """`phone` is the number just registered; for an existing patient (`created` false) the
    number on file is not read back."""

    patient_id: int
    full_name: str
    phone: str | None
    created: bool
    identity_token: str
    next_step: str | None = None


class Preview(_Model):
    """A change waiting for the caller's yes: read `summary` back, then call again with the
    token (valid for five minutes, in this call only)."""

    confirm_token: str
    summary: str
