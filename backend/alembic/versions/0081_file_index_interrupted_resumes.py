"""File index jobs: count how often a job was resumed after its worker stopped
(restart, appliance update, crash), so the stale-job sweep can resume it from
its checkpoint a few times instead of failing it at once.

Revision ID: 0081
Revises: 0080
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0081"
down_revision: str | None = "0080"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "file_index_jobs",
        sa.Column("interrupted_resumes", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("file_index_jobs", "interrupted_resumes")
