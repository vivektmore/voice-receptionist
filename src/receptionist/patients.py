"""Patient operations behind the tools: identify a caller and register a new patient.

A caller is identified by full name and date of birth (case and spacing ignored). A phone
number only tells namesakes apart; it never identifies a patient on its own. Stored phone
numbers are in the normalized `+1-xxx-xxx-xxxx` form, as are the requests' numbers.
"""

from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from receptionist import appointments
from receptionist.db import Patient
from receptionist.models import (
    FindPatientRequest,
    PatientMatch,
    PatientOut,
    RegisterPatientRequest,
    normalize_name,
)

PATIENT_LOCK = 4_102


def find(session: Session, req: FindPatientRequest, now: datetime) -> PatientMatch:
    """Found only when exactly one patient matches, so no action falls on the wrong one."""
    candidates = _namesakes(session, req.full_name, req.date_of_birth)
    if not candidates:
        return PatientMatch(status="not_found")
    if len(candidates) > 1:
        by_phone = [p for p in candidates if p.phone == req.phone]
        if len(by_phone) != 1:
            return PatientMatch(status="ambiguous")
        candidates = by_phone
    patient = candidates[0]
    return PatientMatch(
        status="found",
        patient_id=patient.id,
        upcoming=appointments.upcoming(session, patient.id, now),
    )


def register(session: Session, req: RegisterPatientRequest) -> PatientOut:
    """Add a patient, or return the existing one with this name and birth date."""
    appointments.lock(session, PATIENT_LOCK)  # so a concurrent duplicate cannot slip in
    namesakes = _namesakes(session, req.full_name, req.date_of_birth)
    same_phone = [p for p in namesakes if p.phone == req.phone]
    # Several namesakes and none with this phone: a new record is safer than guessing.
    existing = same_phone or (namesakes if len(namesakes) == 1 else [])
    if existing:
        patient = existing[0]
    else:
        patient = Patient(full_name=req.full_name, date_of_birth=req.date_of_birth, phone=req.phone)
        session.add(patient)
        session.flush()
    return PatientOut(patient_id=patient.id, full_name=patient.full_name, phone=patient.phone)


def _namesakes(session: Session, full_name: str, date_of_birth: date) -> list[Patient]:
    """Patients with this birth date whose name matches ignoring case and spacing."""
    wanted = normalize_name(full_name).casefold()
    same_birthday = session.scalars(
        select(Patient).where(Patient.date_of_birth == date_of_birth).order_by(Patient.id)
    )
    return [p for p in same_birthday if normalize_name(p.full_name).casefold() == wanted]
