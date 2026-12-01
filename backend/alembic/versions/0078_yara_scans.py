"""YARA malware scan of VM backups (ADR 0036): settings, rule sets, scans, hits,
scheduled workloads and the append-only hit acceptances.

Revision ID: 0078
Revises: 0077
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0078"
down_revision: str | None = "0077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID = postgresql.UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "yara_settings",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("scan_cluster_id", _UUID, sa.ForeignKey("pve_clusters.id", ondelete="SET NULL"), nullable=True),
        sa.Column("forge_package", sa.String(20), nullable=False, server_default="off"),
        sa.Column("forge_auto_update", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("forge_release", sa.String(40), nullable=True),
        sa.Column("forge_checked_at", _TS, nullable=True),
        sa.Column("forge_error", sa.Text, nullable=True),
        sa.Column("scan_on_anomaly", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("window_start_hour", sa.Integer, nullable=False, server_default="20"),
        sa.Column("window_end_hour", sa.Integer, nullable=False, server_default="6"),
        sa.Column("helper_cores", sa.Integer, nullable=False, server_default="2"),
        sa.Column("helper_memory_mb", sa.Integer, nullable=False, server_default="2048"),
        sa.Column("skip_larger_mb", sa.Integer, nullable=False, server_default="256"),
        sa.Column("file_timeout_seconds", sa.Integer, nullable=False, server_default="60"),
        sa.Column("max_scan_hours", sa.Integer, nullable=False, server_default="8"),
        sa.Column("full_rescan_days", sa.Integer, nullable=False, server_default="30"),
        sa.Column("updated_at", _TS, nullable=True),
        sa.CheckConstraint("id = 1", name="ck_yara_settings_single_row"),
        sa.CheckConstraint("forge_package IN ('off', 'core', 'extended')", name="ck_yara_settings_forge_package"),
    )
    op.create_table(
        "yara_rulesets",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("bundle", sa.LargeBinary, nullable=False),
        sa.Column("sources", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("engine_version", sa.String(40), nullable=False),
        sa.Column("change", sa.String(40), nullable=False),
        sa.Column("created_by_user_id", _UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_yara_rulesets_created_at", "yara_rulesets", ["created_at"])
    op.create_table(
        "yara_scan_workloads",
        sa.Column("backup_group_id", _UUID, sa.ForeignKey("backup_groups.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("created_by_user_id", _UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "yara_scans",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("backup_group_id", _UUID, sa.ForeignKey("backup_groups.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "backup_snapshot_id", _UUID, sa.ForeignKey("backup_snapshots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("snapshot_time", _TS, nullable=False),
        sa.Column("pve_cluster_id", _UUID, sa.ForeignKey("pve_clusters.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_node", sa.String(63), nullable=True),
        sa.Column("ruleset_id", _UUID, sa.ForeignKey("yara_rulesets.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("full_scan", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("requested_by_user_id", _UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("cancel_requested_at", _TS, nullable=True),
        sa.Column("claimed_at", _TS, nullable=True),
        sa.Column("last_progress_at", _TS, nullable=True),
        sa.Column("finished_at", _TS, nullable=True),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("progress", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("complete", sa.Boolean, nullable=True),
        sa.Column("incremental", sa.Boolean, nullable=True),
        sa.Column("files_total", sa.BigInteger, nullable=True),
        sa.Column("files_scanned", sa.BigInteger, nullable=True),
        sa.Column("files_unchanged", sa.BigInteger, nullable=True),
        sa.Column("files_too_large", sa.BigInteger, nullable=True),
        sa.Column("files_unscannable", sa.BigInteger, nullable=True),
        sa.Column("files_errors", sa.BigInteger, nullable=True),
        sa.Column("bytes_scanned", sa.BigInteger, nullable=True),
        sa.Column("time_limit_reached", sa.Boolean, nullable=True),
        sa.Column("volumes", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("error_samples", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("helper_vmid", sa.Integer, nullable=True),
        sa.Column("mapped_devices", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("data_devices", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("snippet_volume", sa.String(255), nullable=True),
        sa.Column("teardown_state", sa.String(20), nullable=True),
        sa.Column("teardown_attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("next_teardown_attempt_at", _TS, nullable=True),
        sa.Column("teardown_error", sa.Text, nullable=True),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')", name="ck_yara_scans_status"
        ),
        sa.CheckConstraint("trigger IN ('manual', 'anomaly', 'schedule')", name="ck_yara_scans_trigger"),
        sa.CheckConstraint(
            "teardown_state IS NULL OR teardown_state IN ('pending', 'done')", name="ck_yara_scans_teardown_state"
        ),
    )
    op.create_index("ix_yara_scans_group_time", "yara_scans", ["backup_group_id", "snapshot_time"])
    op.create_index("ix_yara_scans_status", "yara_scans", ["status"])
    op.create_table(
        "yara_scan_hits",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("scan_id", _UUID, sa.ForeignKey("yara_scans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("rule", sa.String(255), nullable=False),
        sa.Column("namespace", sa.String(80), nullable=False, server_default="default"),
        sa.Column("tags", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("unchanged", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_yara_scan_hits_scan_id", "yara_scan_hits", ["scan_id"])
    op.create_table(
        "yara_hit_acceptances",
        sa.Column("id", _UUID, primary_key=True),
        # No foreign key: the history must outlive a removed datastore and its groups.
        sa.Column("backup_group_id", _UUID, nullable=False),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("namespace", sa.String(80), nullable=False),
        sa.Column("rule", sa.String(255), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("created_by_user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_yara_hit_acceptances_group", "yara_hit_acceptances", ["backup_group_id"])
    op.execute(
        """
        CREATE FUNCTION resurgam_yara_hit_acceptances_immutable() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'yara_hit_acceptances rows are immutable (append-only)';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    for event in ("UPDATE", "DELETE"):
        op.execute(
            f"""
            CREATE TRIGGER yara_hit_acceptances_prevent_{event.lower()}
            BEFORE {event} ON yara_hit_acceptances
            FOR EACH ROW EXECUTE FUNCTION resurgam_yara_hit_acceptances_immutable();
            """
        )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS yara_hit_acceptances_prevent_delete ON yara_hit_acceptances")
    op.execute("DROP TRIGGER IF EXISTS yara_hit_acceptances_prevent_update ON yara_hit_acceptances")
    op.execute("DROP FUNCTION IF EXISTS resurgam_yara_hit_acceptances_immutable()")
    op.drop_index("ix_yara_hit_acceptances_group", table_name="yara_hit_acceptances")
    op.drop_table("yara_hit_acceptances")
    op.drop_index("ix_yara_scan_hits_scan_id", table_name="yara_scan_hits")
    op.drop_table("yara_scan_hits")
    op.drop_index("ix_yara_scans_status", table_name="yara_scans")
    op.drop_index("ix_yara_scans_group_time", table_name="yara_scans")
    op.drop_table("yara_scans")
    op.drop_table("yara_scan_workloads")
    op.drop_index("ix_yara_rulesets_created_at", table_name="yara_rulesets")
    op.drop_table("yara_rulesets")
    op.drop_table("yara_settings")
