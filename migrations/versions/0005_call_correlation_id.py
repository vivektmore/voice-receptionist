"""Keep the correlation id Azure gives a call, so that a tool on the caller's side of the
call can ask for its record (see `receptionist.records`).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("calls", sa.Column("correlation_id", sa.String(128), nullable=True))
    op.create_index("ix_calls_correlation_id", "calls", ["correlation_id"])


def downgrade() -> None:
    op.drop_index("ix_calls_correlation_id", table_name="calls")
    op.drop_column("calls", "correlation_id")
