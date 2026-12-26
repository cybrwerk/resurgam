"""Instant Recovery survives a PBS outage (ADR 0030 §6): since when the VM is
paused because its backup can't be read, why, and how often that happened.

Revision ID: 0087
Revises: 0086
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0087"
down_revision: str | None = "0086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("restore_plans", sa.Column("ir_interrupted_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("restore_plans", sa.Column("ir_interruption_kind", sa.String(30), nullable=True))
    op.add_column("restore_plans", sa.Column("ir_interruption_error", sa.Text, nullable=True))
    op.add_column("restore_plans", sa.Column("ir_interruption_count", sa.Integer, nullable=False, server_default="0"))


def downgrade() -> None:
    for column in (
        "ir_interruption_count",
        "ir_interruption_error",
        "ir_interruption_kind",
        "ir_interrupted_since",
    ):
        op.drop_column("restore_plans", column)
