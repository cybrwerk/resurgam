"""PVE clusters and PBS instances: when RESURGAM's API token expires (PVE 9.3
datacenter token policy). Filled when RESURGAM creates the token itself, or
entered by the operator for a token created by hand; null = never / unknown.
PVE clusters also get the opt-in auto-extend of that token (ADR 0037 §5).

Revision ID: 0080
Revises: 0079
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0080"
down_revision: str | None = "0079"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("pve_clusters", "pbs_instances"):
        op.add_column(table, sa.Column("api_token_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "pve_clusters",
        sa.Column("api_token_auto_extend", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("pve_clusters", sa.Column("api_token_auto_extend_checked_at", sa.DateTime(timezone=True)))
    op.add_column("pve_clusters", sa.Column("api_token_auto_extend_error", sa.Text()))


def downgrade() -> None:
    for column in ("api_token_auto_extend_error", "api_token_auto_extend_checked_at", "api_token_auto_extend"):
        op.drop_column("pve_clusters", column)
    for table in ("pve_clusters", "pbs_instances"):
        op.drop_column(table, "api_token_expires_at")
