"""Patient operations behind the tools: identify a caller and register a new patient.

A caller is identified by full name and date of birth (case and spacing ignored). A phone
number only tells namesakes apart; it never identifies a patient on its own. The voice model
picks the spelling of a name it hears, so a name that is only spelled differently for the same
sound (see `names`) counts too, but then the phone number on file has to match as well. A match
issues
an identity token for that patient in this call (see `identity`), which booking, moving and
cancelling require. Stored phone numbers are in the normalized `+1-xxx-xxx-xxxx` form, as
are the requests' numbers.
"""

from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from receptionist import appointments, identity
from receptionist.config import Settings
from receptionist.db import Patient
from receptionist.models import (
    FindPatientRequest,
    PatientMatch,
    PatientOut,
    RegisterPatientRequest,
    normalize_name,
)
from receptionist.names import sounds_like

PATIENT_LOCK = 4_102
# For the model, which otherwise offers to register a patient whose name it misspelled.
SPELL_NEXT = (
    "If the caller says they are new to the clinic, register them. Otherwise you may have the "
    "spelling wrong: ask them to spell their first and last name letter by letter, and for the "
    "phone number on file if you don't have it, then call find_patient again with the name as "
    "they spelled it and that phone number. Only if that finds nothing either, offer to "
    "register them."
)
ON_FILE_NEXT = (
    "This patient was already on file. To see their visits, call find_patient with this "
    "full_name, their date of birth and the phone number they gave."
)
CANCEL_NEXT = (
    "If the caller asked to cancel and it is clear which visit, do not speak yet: call "
    "cancel_appointment now without confirm_token. It cancels nothing; it returns the summary "
    "to read out and confirm once."
)


def find(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: FindPatientRequest,
    now: datetime,
) -> PatientMatch:
    """Found only when exactly one patient matches, so no action falls on the wrong one."""
    candidates = _namesakes(session, req.full_name, req.date_of_birth) or _sound_alikes(
        session, req.full_name, req.date_of_birth, req.phone
    )
    if not candidates:
        return PatientMatch(status="not_found", next_step=SPELL_NEXT)
    if len(candidates) > 1:
        by_phone = [p for p in candidates if p.phone == req.phone]
        if len(by_phone) != 1:
            return PatientMatch(status="ambiguous")
        candidates = by_phone
    patient = candidates[0]
    upcoming = appointments.upcoming(session, patient.id, now)
    return PatientMatch(
        status="found",
        patient_id=patient.id,
        identity_token=identity.issue(settings.access_key, patient.id, call_id, now),
        upcoming=upcoming,
        next_step=CANCEL_NEXT if upcoming else None,
    )


def register(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: RegisterPatientRequest,
    now: datetime,
) -> PatientOut:
    """Add a patient, or return the existing one with this name (as `find` matches it) and
    birth date, without the phone number on file, which the caller may not know."""
    appointments.lock(session, PATIENT_LOCK)  # so a concurrent duplicate cannot slip in
    namesakes = _namesakes(session, req.full_name, req.date_of_birth) or _sound_alikes(
        session, req.full_name, req.date_of_birth, req.phone
    )
    same_phone = [p for p in namesakes if p.phone == req.phone]
    # Several namesakes and none with this phone: a new record is safer than guessing.
    existing = same_phone or (namesakes if len(namesakes) == 1 else [])
    created = not existing
    if existing:
        patient = existing[0]
    else:
        patient = Patient(full_name=req.full_name, date_of_birth=req.date_of_birth, phone=req.phone)
        session.add(patient)
        session.flush()
    return PatientOut(
        patient_id=patient.id,
        full_name=patient.full_name,
        phone=patient.phone if created else None,
        created=created,
        identity_token=identity.issue(settings.access_key, patient.id, call_id, now),
        next_step=None if created else ON_FILE_NEXT,
    )


def _namesakes(session: Session, full_name: str, date_of_birth: date) -> list[Patient]:
    """Patients with this birth date whose name matches ignoring case and spacing."""
    wanted = normalize_name(full_name).casefold()
    return [
        p
        for p in _born_on(session, date_of_birth)
        if normalize_name(p.full_name).casefold() == wanted
    ]


def _sound_alikes(
    session: Session, full_name: str, date_of_birth: date, phone: str | None
) -> list[Patient]:
    """Patients with this birth date and this phone number whose name sounds the same."""
    if phone is None:
        return []
    return [
        p
        for p in _born_on(session, date_of_birth)
        if p.phone == phone and sounds_like(p.full_name, full_name)
    ]


def _born_on(session: Session, day: date) -> list[Patient]:
    query = select(Patient).where(Patient.date_of_birth == day).order_by(Patient.id)
    return list(session.scalars(query))
