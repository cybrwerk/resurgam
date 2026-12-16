"""Backup plans (ADR 0041): RESURGAM-managed backup definitions and the PVE/PBS
jobs they are rendered into, with their drift state.

Revision ID: 0086
Revises: 0085
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0086"
down_revision: str | None = "0085"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB


def upgrade() -> None:
    op.create_table(
        "backup_plans",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("customer_id", UUID, sa.ForeignKey("customers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("pve_cluster_id", UUID, sa.ForeignKey("pve_clusters.id", ondelete="CASCADE"), nullable=False),
        sa.Column("selection_mode", sa.String(10), nullable=False),
        sa.Column("vmids", JSONB, nullable=False, server_default="[]"),
        sa.Column("pool", sa.String(100), nullable=True),
        sa.Column("tags", JSONB, nullable=False, server_default="[]"),
        sa.Column("node", sa.String(100), nullable=True),
        sa.Column("exclude_vmids", JSONB, nullable=False, server_default="[]"),
        sa.Column("schedule", sa.String(255), nullable=False),
        sa.Column("storage", sa.String(100), nullable=False),
        sa.Column("mode", sa.String(10), nullable=False, server_default="snapshot"),
        sa.Column("notes_template", sa.String(255), nullable=False, server_default="{{guestname}}"),
        sa.Column("mailnotification", sa.String(10), nullable=True),
        sa.Column("mailto", sa.String(500), nullable=True),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        *[
            sa.Column(f"keep_{k}", sa.Integer, nullable=True)
            for k in ("last", "hourly", "daily", "weekly", "monthly", "yearly")
        ],
        sa.Column("prune_schedule", sa.String(255), nullable=False, server_default="daily"),
        sa.Column("datastore_id", UUID, sa.ForeignKey("datastores.id", ondelete="SET NULL"), nullable=True),
        sa.Column("namespace", sa.String(255), nullable=False, server_default=""),
        sa.Column(
            "protection_policy_id", UUID, sa.ForeignKey("protection_policies.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("check_error", sa.Text, nullable=True),
        sa.Column("resolved_vmids", JSONB, nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("customer_id", "name", name="uq_backup_plan_customer_name"),
        sa.CheckConstraint("selection_mode IN ('vmids', 'pool', 'tags', 'all')", name="ck_backup_plan_selection_mode"),
    )
    op.create_table(
        "backup_plan_jobs",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("plan_id", UUID, sa.ForeignKey("backup_plans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("pbs_instance_id", UUID, sa.ForeignKey("pbs_instances.id", ondelete="CASCADE"), nullable=True),
        sa.Column("remote_id", sa.String(100), nullable=False),
        sa.Column("applied", JSONB, nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("drift_state", sa.String(10), nullable=True),
        sa.Column("drift", JSONB, nullable=False, server_default="[]"),
        sa.Column("drift_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("plan_id", "kind", name="uq_backup_plan_job_kind"),
        sa.CheckConstraint("kind IN ('vzdump', 'prune')", name="ck_backup_plan_job_kind"),
    )


def downgrade() -> None:
    op.drop_table("backup_plan_jobs")
    op.drop_table("backup_plans")
