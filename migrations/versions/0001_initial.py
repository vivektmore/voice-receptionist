"""Initial schema: providers, appointment types, patients, appointments, calls, audit log.

Revision ID: 0001
Revises:
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TIMESTAMPTZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "providers",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_providers"),
        sa.CheckConstraint("role IN ('dentist', 'hygienist')", name="ck_providers_role"),
    )

    appointment_types = op.create_table(
        "appointment_types",
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("provider_role", sa.String(16), nullable=False),
        sa.PrimaryKeyConstraint("code", name="pk_appointment_types"),
        sa.CheckConstraint(
            "code IN ('cleaning', 'checkup', 'emergency_exam')", name="ck_appointment_types_code"
        ),
        sa.CheckConstraint(
            "provider_role IN ('dentist', 'hygienist')",
            name="ck_appointment_types_provider_role",
        ),
        sa.CheckConstraint("minutes > 0", name="ck_appointment_types_minutes_positive"),
    )
    op.bulk_insert(
        appointment_types,
        [
            {"code": "cleaning", "minutes": 60, "provider_role": "hygienist"},
            {"code": "checkup", "minutes": 30, "provider_role": "dentist"},
            {"code": "emergency_exam", "minutes": 30, "provider_role": "dentist"},
        ],
    )

    op.create_table(
        "patients",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("full_name", sa.String(200), nullable=False),
        sa.Column("date_of_birth", sa.Date(), nullable=False),
        sa.Column("phone", sa.String(32), nullable=False),
        sa.Column("email", sa.String(254), nullable=True),
        sa.Column("created_at", TIMESTAMPTZ, server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_patients"),
    )
    op.create_index(
        "ix_patients_full_name_date_of_birth", "patients", ["full_name", "date_of_birth"]
    )

    op.create_table(
        "appointments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("patient_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("type_code", sa.String(32), nullable=False),
        sa.Column("starts_at", TIMESTAMPTZ, nullable=False),
        sa.Column("ends_at", TIMESTAMPTZ, nullable=False),
        sa.Column("status", sa.String(16), server_default="booked", nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_appointments"),
        sa.ForeignKeyConstraint(
            ["patient_id"], ["patients.id"], name="fk_appointments_patient_id_patients"
        ),
        sa.ForeignKeyConstraint(
            ["provider_id"], ["providers.id"], name="fk_appointments_provider_id_providers"
        ),
        sa.ForeignKeyConstraint(
            ["type_code"],
            ["appointment_types.code"],
            name="fk_appointments_type_code_appointment_types",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_appointments_idempotency_key"),
        sa.CheckConstraint("status IN ('booked', 'cancelled')", name="ck_appointments_status"),
        sa.CheckConstraint("ends_at > starts_at", name="ck_appointments_ends_after_start"),
    )
    op.create_index(
        "ix_appointments_provider_id_starts_at", "appointments", ["provider_id", "starts_at"]
    )
    op.create_index("ix_appointments_patient_id", "appointments", ["patient_id"])

    op.create_table(
        "calls",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("started_at", TIMESTAMPTZ, nullable=False),
        sa.Column("ended_at", TIMESTAMPTZ, nullable=True),
        sa.Column("outcome", sa.String(64), nullable=True),
        sa.Column("recording_url", sa.String(2048), nullable=True),
        sa.Column("transcript", postgresql.JSONB(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("latency_ms_p50", sa.Integer(), nullable=True),
        sa.Column("latency_ms_p95", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(10, 4), nullable=True),
        sa.Column("handoff_summary", postgresql.JSONB(), nullable=True),
        sa.Column("handoff_status", sa.String(16), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_calls"),
        sa.CheckConstraint("channel IN ('browser', 'phone')", name="ck_calls_channel"),
        sa.CheckConstraint(
            "handoff_status IN ('answered', 'missed')", name="ck_calls_handoff_status"
        ),
    )
    op.create_index("ix_calls_started_at", "calls", ["started_at"])

    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("at", TIMESTAMPTZ, server_default=sa.func.now(), nullable=False),
        # Null when the tool call did not come from a phone or browser call.
        sa.Column("call_id", sa.Integer(), nullable=True),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("args", postgresql.JSONB(), nullable=False),
        sa.Column("result_status", sa.String(32), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_audit_log"),
        sa.ForeignKeyConstraint(["call_id"], ["calls.id"], name="fk_audit_log_call_id_calls"),
    )
    op.create_index("ix_audit_log_call_id", "audit_log", ["call_id"])


def downgrade() -> None:
    op.drop_table("audit_log")
    op.drop_table("calls")
    op.drop_table("appointments")
    op.drop_table("patients")
    op.drop_table("appointment_types")
    op.drop_table("providers")
