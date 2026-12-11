"""Changes to an existing appointment behind the tools: move and cancel.

Both act only for a verified caller: the request's identity token must name the patient
(see `identity`), and an appointment of any other patient is reported as not found, so its
existence is not revealed. Both preview first and act only with the preview's confirm
token, which binds the appointment's current time and provider as well as the change, so a
token read back before the appointment changed cannot be replayed after.
"""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from receptionist import confirm, identity, scheduling
from receptionist.appointments import (
    SCHEDULE_LOCK,
    TYPE_NAMES,
    appointment_out,
    lock,
    provider_for,
    provider_name,
    when,
)
from receptionist.config import Settings
from receptionist.db import Appointment, Patient
from receptionist.errors import AppointmentNotFound, RuleViolation
from receptionist.models import AppointmentOut, CancelRequest, MoveRequest, Preview


def move(
    session: Session, settings: Settings, call_id: int | None, req: MoveRequest, now: datetime
) -> Preview | AppointmentOut:
    """Without a token, a preview of the move; with the preview's token, the move."""
    appointment = _owned(session, settings, call_id, req, now)
    if appointment.status != "booked":
        raise AppointmentNotFound
    if appointment.starts_at == req.new_starts_at:
        return appointment_out(session, appointment)  # already there: a retried move
    _require_changeable(appointment, now)
    provider_id = provider_for(
        session,
        appointment.type_code,
        req.new_starts_at,
        now,
        prefer=appointment.provider_id,
        moving=appointment.id,
    )
    # The token binds where the visit is now and where it goes, time and provider, so a
    # confirm cannot land elsewhere or apply to a visit that has moved since.
    target = f"move:{_slot(appointment)}->{_utc(req.new_starts_at)}@{provider_id}"
    if req.confirm_token is None:
        summary = (
            f"Move {_described(session, appointment)} from {when(appointment.starts_at)} "
            f"to {when(req.new_starts_at)}"
        )
        if provider_id != appointment.provider_id:
            summary += f" with {provider_name(session, provider_id)}"
        token = confirm.issue(settings.access_key, appointment.id, target, call_id, now)
        return Preview(confirm_token=token, summary=summary)
    confirm.verify(settings.access_key, req.confirm_token, appointment.id, target, call_id, now)
    length = appointment.ends_at - appointment.starts_at
    appointment.starts_at, appointment.ends_at = req.new_starts_at, req.new_starts_at + length
    appointment.provider_id = provider_id
    session.flush()
    return appointment_out(session, appointment)


def cancel(
    session: Session, settings: Settings, call_id: int | None, req: CancelRequest, now: datetime
) -> Preview | AppointmentOut:
    """Without a token, a preview of the cancellation; with the preview's token, cancel."""
    appointment = _owned(session, settings, call_id, req, now)
    if appointment.status == "cancelled":
        return appointment_out(session, appointment)  # already cancelled: a retried cancel
    _require_changeable(appointment, now)
    target = f"cancel:{_slot(appointment)}"
    if req.confirm_token is None:
        summary = f"Cancel {_described(session, appointment)} on {when(appointment.starts_at)}"
        token = confirm.issue(settings.access_key, appointment.id, target, call_id, now)
        return Preview(confirm_token=token, summary=summary)
    confirm.verify(settings.access_key, req.confirm_token, appointment.id, target, call_id, now)
    appointment.status = "cancelled"
    session.flush()
    return appointment_out(session, appointment)


def _owned(
    session: Session,
    settings: Settings,
    call_id: int | None,
    req: MoveRequest | CancelRequest,
    now: datetime,
) -> Appointment:
    """The verified caller's appointment, under the schedule lock; another patient's
    appointment is not found."""
    identity.verify(settings.access_key, req.identity_token, req.patient_id, call_id, now)
    lock(session, SCHEDULE_LOCK)
    appointment = session.get(Appointment, req.appointment_id)
    if appointment is None or appointment.patient_id != req.patient_id:
        raise AppointmentNotFound
    return appointment


def _require_changeable(appointment: Appointment, now: datetime) -> None:
    result = scheduling.can_change(appointment.starts_at, now)
    if result != "ok":
        raise RuleViolation(result)


def _described(session: Session, appointment: Appointment) -> str:
    """E.g. "Jane Doe's checkup with Dr. Ada Lowell", so the caller hears whose visit it is."""
    patient = session.get_one(Patient, appointment.patient_id)
    return (
        f"{patient.full_name}'s {TYPE_NAMES[appointment.type_code]} with "
        f"{provider_name(session, appointment.provider_id)}"
    )


def _slot(appointment: Appointment) -> str:
    return f"{_utc(appointment.starts_at)}@{appointment.provider_id}"


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()
