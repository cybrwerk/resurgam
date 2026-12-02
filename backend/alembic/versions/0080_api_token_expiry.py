"""PVE clusters and PBS instances: when RESURGAM's API token expires (PVE 9.3
datacenter token policy). Filled when RESURGAM creates the token itself, or
entered by the operator for a token created by hand; null = never / unknown.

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


def downgrade() -> None:
    for table in ("pve_clusters", "pbs_instances"):
        op.drop_column(table, "api_token_expires_at")
