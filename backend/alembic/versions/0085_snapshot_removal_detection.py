"""Snapshot-level removal detection (ADR 0040): which backups PBS no longer has,
why they went, PBS's protected flag, and the append-only acceptances of
suspicious deletions.

Backfill: snapshots that are already gone are marked `historic` (no alarm), so
the upgrade itself raises nothing -- the snapshots of groups already marked
removed, and the ones the last sync no longer listed (their `last_synced_at`
lags their open group's, the ADR 0035 rule).

Revision ID: 0085
Revises: 0084
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0085"
down_revision: str | None = "0084"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("backup_snapshots", sa.Column("protected", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("backup_snapshots", sa.Column("removed_from_pbs_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("backup_snapshots", sa.Column("removal_kind", sa.String(20), nullable=True))
    op.create_index(
        "ix_backup_snapshots_removal_kind",
        "backup_snapshots",
        ["removal_kind"],
        postgresql_where=sa.text("removal_kind IS NOT NULL"),
    )
    op.execute(
        """
        UPDATE backup_snapshots s
           SET removed_from_pbs_at = g.removed_from_pbs_at, removal_kind = 'historic'
          FROM backup_groups g
         WHERE s.backup_group_id = g.id AND g.removed_from_pbs_at IS NOT NULL
        """
    )
    op.execute(
        """
        UPDATE backup_snapshots s
           SET removed_from_pbs_at = s.last_synced_at, removal_kind = 'historic'
          FROM backup_groups g
         WHERE s.backup_group_id = g.id
           AND g.superseded_at IS NULL
           AND g.removed_from_pbs_at IS NULL
           AND s.removed_from_pbs_at IS NULL
           AND s.last_synced_at < g.last_synced_at - interval '1 minute'
        """
    )

    op.create_table(
        "snapshot_removal_acceptances",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        # No foreign key: the history must outlive the group, same as
        # `change_anomaly_acceptances`.
        sa.Column("backup_group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("removed_through", sa.DateTime(timezone=True), nullable=False),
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
        "ix_snapshot_removal_acceptances_group", "snapshot_removal_acceptances", ["backup_group_id", "removed_through"]
    )
    op.execute(
        """
        CREATE FUNCTION resurgam_snapshot_removal_acceptances_immutable() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'snapshot_removal_acceptances rows are immutable (append-only)';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    for event in ("UPDATE", "DELETE"):
        op.execute(
            f"""
            CREATE TRIGGER snapshot_removal_acceptances_prevent_{event.lower()}
            BEFORE {event} ON snapshot_removal_acceptances
            FOR EACH ROW EXECUTE FUNCTION resurgam_snapshot_removal_acceptances_immutable();
            """
        )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS snapshot_removal_acceptances_prevent_delete ON snapshot_removal_acceptances")
    op.execute("DROP TRIGGER IF EXISTS snapshot_removal_acceptances_prevent_update ON snapshot_removal_acceptances")
    op.execute("DROP FUNCTION IF EXISTS resurgam_snapshot_removal_acceptances_immutable()")
    op.drop_index("ix_snapshot_removal_acceptances_group", table_name="snapshot_removal_acceptances")
    op.drop_table("snapshot_removal_acceptances")
    op.drop_index("ix_backup_snapshots_removal_kind", table_name="backup_snapshots")
    op.drop_column("backup_snapshots", "removal_kind")
    op.drop_column("backup_snapshots", "removed_from_pbs_at")
    op.drop_column("backup_snapshots", "protected")
