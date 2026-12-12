"""YARA scans of container and host backups on the appliance (ADR 0036 addendum, stage 2):
`yara_scans.runner` (`lab_agent` | `appliance`); `pve_cluster_id` becomes optional, required
only for lab-agent scans.

Revision ID: 0083
Revises: 0082
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0083"
down_revision: str | None = "0082"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "yara_scans",
        sa.Column("runner", sa.String(length=20), nullable=False, server_default="lab_agent"),
    )
    op.alter_column("yara_scans", "pve_cluster_id", existing_type=sa.dialects.postgresql.UUID(), nullable=True)
    op.create_check_constraint("ck_yara_scans_runner", "yara_scans", "runner IN ('lab_agent', 'appliance')")
    op.create_check_constraint(
        "ck_yara_scans_runner_cluster", "yara_scans", "runner <> 'lab_agent' OR pve_cluster_id IS NOT NULL"
    )


def downgrade() -> None:
    # Appliance scans have no cluster; they cannot exist in the old schema.
    op.execute("DELETE FROM yara_scans WHERE runner = 'appliance'")
    op.drop_constraint("ck_yara_scans_runner_cluster", "yara_scans", type_="check")
    op.drop_constraint("ck_yara_scans_runner", "yara_scans", type_="check")
    op.alter_column("yara_scans", "pve_cluster_id", existing_type=sa.dialects.postgresql.UUID(), nullable=False)
    op.drop_column("yara_scans", "runner")
