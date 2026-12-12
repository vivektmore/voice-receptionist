"""Call records: metrics, outcome detail, patient id, server call id and the recording's
storage key.

The recording is kept by key in the app's own storage and streamed through the app, so the
row holds a key, never a URL: `recording_url` becomes `recording_key`. The server call id,
which recording events name, is kept (and indexed) so that a recording ready after a restart
is still matched to its call.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_COLUMNS = {
    "outcome_detail": sa.String(32),
    "duration_seconds": sa.Numeric(8, 3),
    "patient_id": sa.Integer(),
    "recording_status": sa.String(16),
    "turns_timed": sa.Integer(),
    "input_audio_tokens": sa.Integer(),
    "output_audio_tokens": sa.Integer(),
    "text_tokens": sa.Integer(),
    "server_call_id": sa.String(512),
}
CHECKS = {
    "outcome": "outcome IN ('completed', 'handed_off', 'missed_handoff', 'time_limit', 'error')",
    "outcome_detail": "outcome_detail IN ('never_connected', 'voice_unavailable', 'failed')",
    "recording_status": (
        "recording_status IN ('off', 'failed', 'started', 'stored', 'not_stored')"
    ),
}


def upgrade() -> None:
    op.alter_column(
        "calls",
        "recording_url",
        new_column_name="recording_key",
        type_=sa.String(1024),
        existing_nullable=True,
    )
    for name, type_ in NEW_COLUMNS.items():
        op.add_column("calls", sa.Column(name, type_, nullable=True))
    for name, condition in CHECKS.items():
        op.create_check_constraint(f"ck_calls_{name}", "calls", condition)
    op.create_index("ix_calls_server_call_id", "calls", ["server_call_id"])


def downgrade() -> None:
    op.drop_index("ix_calls_server_call_id", table_name="calls")
    for name in CHECKS:
        op.drop_constraint(f"ck_calls_{name}", "calls", type_="check")
    for name in reversed(NEW_COLUMNS):
        op.drop_column("calls", name)
    op.alter_column(
        "calls",
        "recording_key",
        new_column_name="recording_url",
        type_=sa.String(2048),
        existing_nullable=True,
    )
