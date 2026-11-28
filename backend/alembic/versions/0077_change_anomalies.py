"""Change anomaly detection (ADR 0035): platform thresholds and the append-only
acceptances of suspicious backups.

Revision ID: 0077
Revises: 0076
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0077"
down_revision: str | None = "0076"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("instance_settings", sa.Column("anomaly_change_factor", sa.Float, nullable=True))
    op.add_column("instance_settings", sa.Column("anomaly_min_changed_bytes", sa.BigInteger, nullable=True))
    op.create_table(
        "change_anomaly_acceptances",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        # No foreign key: the history must outlive a removed datastore and its
        # groups, same as `backup_gap_exceptions`.
        sa.Column("backup_group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column(
            "created_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_change_anomaly_acceptances_group", "change_anomaly_acceptances", ["backup_group_id", "snapshot_time"]
    )
    op.execute(
        """
        CREATE FUNCTION resurgam_change_anomaly_acceptances_immutable() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'change_anomaly_acceptances rows are immutable (append-only)';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    for event in ("UPDATE", "DELETE"):
        op.execute(
            f"""
            CREATE TRIGGER change_anomaly_acceptances_prevent_{event.lower()}
            BEFORE {event} ON change_anomaly_acceptances
            FOR EACH ROW EXECUTE FUNCTION resurgam_change_anomaly_acceptances_immutable();
            """
        )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS change_anomaly_acceptances_prevent_delete ON change_anomaly_acceptances")
    op.execute("DROP TRIGGER IF EXISTS change_anomaly_acceptances_prevent_update ON change_anomaly_acceptances")
    op.execute("DROP FUNCTION IF EXISTS resurgam_change_anomaly_acceptances_immutable()")
    op.drop_index("ix_change_anomaly_acceptances_group", table_name="change_anomaly_acceptances")
    op.drop_table("change_anomaly_acceptances")
    op.drop_column("instance_settings", "anomaly_min_changed_bytes")
    op.drop_column("instance_settings", "anomaly_change_factor")
