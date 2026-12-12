"""A call may end because the caller stayed silent: the outcome `caller_silent`.

Downgrading turns such calls into `completed` (the call ended without a handoff), because
the older check does not allow the new outcome.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONSTRAINT = "ck_calls_outcome"
OLD = "outcome IN ('completed', 'handed_off', 'missed_handoff', 'time_limit', 'error')"
NEW = (
    "outcome IN ('completed', 'handed_off', 'missed_handoff', 'time_limit', 'caller_silent', "
    "'error')"
)


def upgrade() -> None:
    op.drop_constraint(CONSTRAINT, "calls", type_="check")
    op.create_check_constraint(CONSTRAINT, "calls", NEW)


def downgrade() -> None:
    op.execute(sa.text("UPDATE calls SET outcome = 'completed' WHERE outcome = 'caller_silent'"))
    op.drop_constraint(CONSTRAINT, "calls", type_="check")
    op.create_check_constraint(CONSTRAINT, "calls", OLD)
