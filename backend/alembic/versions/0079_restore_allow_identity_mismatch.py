"""Restore plans: the operator's opt-in to overwrite a guest that the backup
does not belong to (PVE 9.3 `allow-identity-mismatch`, ADR 0014 addendum
2026-12-01).

Revision ID: 0079
Revises: 0078
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0079"
down_revision: str | None = "0078"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "restore_plans",
        sa.Column("allow_identity_mismatch", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("restore_plans", "allow_identity_mismatch")
