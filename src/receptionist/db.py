"""Database tables (SQLAlchemy 2.0 ORM), engine construction and the unit of work.

The schema itself is created by the Alembic migrations in `migrations/`; these models
mirror it so application code can query the tables with types.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, get_args

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    Engine,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    create_engine,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from receptionist.config import Settings

ProviderRole = Literal["dentist", "hygienist"]
AppointmentTypeCode = Literal["cleaning", "checkup", "emergency_exam"]
AppointmentStatus = Literal["booked", "cancelled"]
CallChannel = Literal["browser", "phone"]
CallOutcome = Literal[
    "completed", "handed_off", "missed_handoff", "time_limit", "caller_silent", "error"
]
# Why a call that never reached its end in the orchestrator ended (its outcome is "error").
OutcomeDetail = Literal["never_connected", "voice_unavailable", "failed"]
HandoffStatus = Literal["answered", "missed"]
# "off" (recording was off), "failed" (it never started), "started" (the file is on its
# way), "stored" (copied to the app's storage, under `recording_key`), "not_stored" (the
# file came but could not be kept).
RecordingState = Literal["off", "failed", "started", "stored", "not_stored"]

# Explicit constraint names keep the hand-written migration and these models in step.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _one_of(column: str, literal: Any) -> str:
    """SQL check that `column` holds one of the values of a Literal type."""
    values = ", ".join(f"'{value}'" for value in get_args(literal))
    return f"{column} IN ({values})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Provider(Base):
    __tablename__ = "providers"
    __table_args__ = (CheckConstraint(_one_of("role", ProviderRole), name="role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    role: Mapped[ProviderRole] = mapped_column(String(16))


class AppointmentType(Base):
    __tablename__ = "appointment_types"
    __table_args__ = (
        CheckConstraint(_one_of("code", AppointmentTypeCode), name="code"),
        CheckConstraint(_one_of("provider_role", ProviderRole), name="provider_role"),
        CheckConstraint("minutes > 0", name="minutes_positive"),
    )

    code: Mapped[AppointmentTypeCode] = mapped_column(String(32), primary_key=True)
    minutes: Mapped[int] = mapped_column(Integer)
    provider_role: Mapped[ProviderRole] = mapped_column(String(16))


class Patient(Base):
    __tablename__ = "patients"
    __table_args__ = (Index(None, "full_name", "date_of_birth"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    full_name: Mapped[str] = mapped_column(String(200))
    date_of_birth: Mapped[date] = mapped_column(Date)
    phone: Mapped[str] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Appointment(Base):
    __tablename__ = "appointments"
    __table_args__ = (
        CheckConstraint(_one_of("status", AppointmentStatus), name="status"),
        CheckConstraint("ends_at > starts_at", name="ends_after_start"),
        Index(None, "provider_id", "starts_at"),
        Index(None, "patient_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    provider_id: Mapped[int] = mapped_column(ForeignKey("providers.id"))
    type_code: Mapped[AppointmentTypeCode] = mapped_column(
        String(32), ForeignKey("appointment_types.code")
    )
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[AppointmentStatus] = mapped_column(
        String(16), default="booked", server_default="booked"
    )
    # Write tools pass a key per request so a retried call cannot book twice.
    idempotency_key: Mapped[str | None] = mapped_column(String(200), unique=True)


class Call(Base):
    """One call, from its row made on answering to its record when it ends. Metrics are
    filled in when the call ends; `outcome` stays null while it is in progress."""

    __tablename__ = "calls"
    __table_args__ = (
        CheckConstraint(_one_of("channel", CallChannel), name="channel"),
        CheckConstraint(_one_of("handoff_status", HandoffStatus), name="handoff_status"),
        CheckConstraint(_one_of("outcome", CallOutcome), name="outcome"),
        CheckConstraint(_one_of("outcome_detail", OutcomeDetail), name="outcome_detail"),
        CheckConstraint(_one_of("recording_status", RecordingState), name="recording_status"),
        Index(None, "started_at"),
        Index(None, "server_call_id"),
        Index(None, "correlation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[CallChannel] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[CallOutcome | None] = mapped_column(String(64))
    outcome_detail: Mapped[OutcomeDetail | None] = mapped_column(String(32))
    duration_seconds: Mapped[Decimal | None] = mapped_column(Numeric(8, 3))
    # The patient the call identified, if any: the only personal reference a call keeps
    # outside its transcript and handoff summary.
    patient_id: Mapped[int | None] = mapped_column(Integer)
    # Call Automation's id for the call, which its recording events name: kept here so a
    # recording that is ready after a restart is still matched to its call.
    server_call_id: Mapped[str | None] = mapped_column(String(512))
    # Azure's id for the call that the caller's side sees too: the reference `records` looks
    # a call up by.
    correlation_id: Mapped[str | None] = mapped_column(String(128))
    # The recording's key in the app's recording storage: never a URL.
    recording_key: Mapped[str | None] = mapped_column(String(1024))
    recording_status: Mapped[RecordingState | None] = mapped_column(String(16))
    transcript: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    latency_ms_p50: Mapped[int | None] = mapped_column(Integer)
    latency_ms_p95: Mapped[int | None] = mapped_column(Integer)
    turns_timed: Mapped[int | None] = mapped_column(Integer)
    input_audio_tokens: Mapped[int | None] = mapped_column(Integer)
    output_audio_tokens: Mapped[int | None] = mapped_column(Integer)
    text_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    handoff_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    handoff_status: Mapped[HandoffStatus | None] = mapped_column(String(16))


class AcsIdentity(Base):
    """An ACS identity the app keeps, under its own label (the front desk's: "front-desk").
    Made on first need; the id lives only here, never in settings or code."""

    __tablename__ = "acs_identities"

    label: Mapped[str] = mapped_column(String(32), primary_key=True)
    raw_id: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index(None, "call_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Null for tool calls that did not come from a phone or browser call (e.g. MCP clients).
    call_id: Mapped[int | None] = mapped_column(ForeignKey("calls.id"))
    tool: Mapped[str] = mapped_column(String(64))
    args: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result_status: Mapped[str] = mapped_column(String(32))


# Bounds the wait for a database that does not answer.
CONNECT_TIMEOUT_SECONDS = 5


def make_engine(settings: Settings) -> Engine:
    """Create the engine for the configured database; connects lazily, not at import."""
    return create_engine(
        settings.database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """One unit of work: commit if the block succeeds, roll back if it raises.

    Objects stay readable after the block ends (no expiry on commit), so callers can
    build results from them once the transaction is closed.
    """
    with Session(engine, expire_on_commit=False) as session, session.begin():
        yield session
