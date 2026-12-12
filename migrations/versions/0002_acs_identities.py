"""ACS identities the app keeps, such as the front desk's.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "acs_identities",
        sa.Column("label", sa.String(32), nullable=False),
        sa.Column("raw_id", sa.String(256), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("label", name="pk_acs_identities"),
    )


def downgrade() -> None:
    op.drop_table("acs_identities")
