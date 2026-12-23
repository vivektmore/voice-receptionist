"""What one call left behind, for a tool that tests the receptionist by phoning it.

`GET /api/calls/{reference}/record` tells such a tool whether what the receptionist said on
the call was also saved: the visits, and whether the call was passed on. `reference` is the
correlation id Azure gives a call, which the caller's side of the call sees too.

The address is off (404) unless RECORDS_TOKEN is set, and opens only with that token as a
bearer token. The answer holds no names, dates or times, so a copy of it identifies nobody.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from receptionist.clinic import CLINIC_TZ
from receptionist.config import Settings
from receptionist.db import Appointment, AuditLog, Call, session_scope
from receptionist.guards import bearer_matches

CHANGING_TOOLS = ("book_appointment", "move_appointment", "cancel_appointment")
NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter()


def _allowed(request: Request) -> None:
    settings: Settings = request.app.state.settings
    if settings.records_token is None:
        raise HTTPException(status_code=404)
    if not bearer_matches(request.headers.get("authorization", ""), settings.records_token):
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": "Bearer", **NO_STORE})


@router.get("/api/calls/{reference}/record", dependencies=[Depends(_allowed)])
def call_record(reference: str, request: Request, response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    engine: Engine = request.app.state.engine
    with session_scope(engine) as session:
        record = find_record(session, reference)
    if record is None:
        raise HTTPException(status_code=404, headers=NO_STORE)
    return record


def find_record(session: Session, reference: str) -> dict[str, Any] | None:
    """The record of the latest call with this correlation id, or None without one."""
    call = session.scalar(
        select(Call).where(Call.correlation_id == reference).order_by(Call.id.desc()).limit(1)
    )
    if call is None:
        return None
    return {
        "appointments": [_visit(row) for row in _appointments(session, call.id, call.started_at)],
        "transfer": (call.handoff_summary or {}).get("reason"),
        "outcome": call.outcome,
    }


def _appointments(session: Session, call_id: int, started_at: datetime) -> list[Appointment]:
    """What the call changed, the latest change first, then the other coming visits of the
    patient it identified."""
    work = session.scalars(
        select(AuditLog).where(AuditLog.call_id == call_id).order_by(AuditLog.id.desc())
    ).all()
    changed = _ids(
        [row for row in work if row.tool in CHANGING_TOOLS and row.result_status == "ok"],
        "appointment_id",
    )
    rows = session.scalars(select(Appointment).where(Appointment.id.in_(changed))).all()
    changes = sorted(rows, key=lambda row: changed.index(row.id))
    coming = session.scalars(
        select(Appointment)
        .where(
            Appointment.patient_id.in_(_ids(work, "patient_id")),
            Appointment.id.not_in(changed),
            Appointment.status == "booked",
            Appointment.starts_at > started_at,
        )
        .order_by(Appointment.starts_at)
    ).all()
    return [*changes, *coming]


def _ids(rows: Sequence[AuditLog], name: str) -> list[int]:
    """The ids the audit rows hold under `name`, each once, in the rows' order."""
    found = (row.args.get(name) for row in rows)
    return list(dict.fromkeys(value for value in found if isinstance(value, int)))


def _visit(row: Appointment) -> dict[str, str]:
    day = row.starts_at.astimezone(CLINIC_TZ).strftime("%A")
    return {"type": row.type_code, "day": day, "status": row.status}
