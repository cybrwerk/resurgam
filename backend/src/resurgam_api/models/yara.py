"""YARA malware scan of backups (ADR 0036): VM backups on a lab agent, container and host
backups on the appliance."""

import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from resurgam_api.db import Base
from resurgam_api.models.base import CreatedAtMixin, UUIDPrimaryKeyMixin


class YaraScanStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


FINISHED_SCAN_STATUSES = frozenset(
    {YaraScanStatus.COMPLETED.value, YaraScanStatus.FAILED.value, YaraScanStatus.CANCELLED.value}
)


class YaraScanRunner(str, Enum):
    # VM backups: the paired lab agent's offline helper VM (ADR 0036 §1).
    LAB_AGENT = "lab_agent"
    # Container and host backups: the appliance's file-index worker (ADR 0036, stage 2).
    APPLIANCE = "appliance"


class YaraSettings(Base):
    """The platform's scan settings (ADR 0036). A single row, id 1."""

    __tablename__ = "yara_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_yara_settings_single_row"),
        CheckConstraint("forge_package IN ('off', 'core', 'extended')", name="ck_yara_settings_forge_package"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    # Which lab cluster's agent runs scans; NULL = scanning is not set up.
    scan_cluster_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pve_clusters.id", ondelete="SET NULL"), nullable=True
    )
    forge_package: Mapped[str] = mapped_column(String(20), nullable=False, default="off")
    forge_auto_update: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The YARA Forge release tag last loaded (`20261129`) and when it was checked.
    forge_release: Mapped[str | None] = mapped_column(String(40), nullable=True)
    forge_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    forge_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    scan_on_anomaly: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Scheduled scans start only inside this window (hours, appliance time;
    # start > end spans midnight).
    window_start_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    window_end_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=6)
    helper_cores: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    helper_memory_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=2048)
    skip_larger_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=256)
    file_timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    max_scan_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    full_rescan_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class YaraRuleset(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    """An immutable, compile-checked set of rules. The newest row is active.
    `bundle` is a gzip'd tar of the source files, one per namespace."""

    __tablename__ = "yara_rulesets"

    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    bundle: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # [{"namespace", "name", "kind": "forge"|"upload", "sha256", "size", "rule_count",
    #   "added_at", "added_by", "forge_release"}]
    sources: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    rule_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    engine_version: Mapped[str] = mapped_column(String(40), nullable=False)
    # What made this set: forge_update | upload | removal.
    change: Mapped[str] = mapped_column(String(40), nullable=False)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class YaraScanWorkload(Base, CreatedAtMixin):
    """A workload whose newest backup is scanned once a day (ADR 0036 §4)."""

    __tablename__ = "yara_scan_workloads"

    backup_group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("backup_groups.id", ondelete="CASCADE"), primary_key=True
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class YaraScan(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    """One scan of one VM backup. Every resource the agent creates is reported
    as it comes into existence, so a teardown after any crash knows what to
    remove (same discipline as `DiskMount`)."""

    __tablename__ = "yara_scans"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')", name="ck_yara_scans_status"
        ),
        CheckConstraint("trigger IN ('manual', 'anomaly', 'schedule')", name="ck_yara_scans_trigger"),
        CheckConstraint("runner IN ('lab_agent', 'appliance')", name="ck_yara_scans_runner"),
        CheckConstraint("runner <> 'lab_agent' OR pve_cluster_id IS NOT NULL", name="ck_yara_scans_runner_cluster"),
        CheckConstraint(
            "teardown_state IS NULL OR teardown_state IN ('pending', 'done')", name="ck_yara_scans_teardown_state"
        ),
    )

    backup_group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("backup_groups.id", ondelete="CASCADE"), nullable=False
    )
    backup_snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("backup_snapshots.id", ondelete="CASCADE"), nullable=False
    )
    snapshot_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Who runs the scan; lab-agent scans also name their cluster.
    runner: Mapped[str] = mapped_column(
        String(20), nullable=False, default=YaraScanRunner.LAB_AGENT.value, server_default="lab_agent"
    )
    pve_cluster_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pve_clusters.id", ondelete="CASCADE"), nullable=True
    )
    target_node: Mapped[str | None] = mapped_column(String(63), nullable=True)
    ruleset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("yara_rulesets.id", ondelete="RESTRICT"), nullable=False
    )
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    full_scan: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    status: Mapped[str] = mapped_column(String(20), nullable=False, default=YaraScanStatus.QUEUED.value)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_progress_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # {"phase", "files_total", "files_done", "bytes_done"} while running.
    progress: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    # --- result --------------------------------------------------------------
    # Whether every mounted volume was read to the end within the time limit,
    # with no file error and no unscannable name (the verdict adds volumes).
    complete: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    incremental: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    files_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    files_scanned: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    files_unchanged: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    files_too_large: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    files_unscannable: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    files_errors: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bytes_scanned: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    time_limit_reached: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    volumes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    error_samples: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    # --- what the agent created (reported as it happens) -----------------------
    helper_vmid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mapped_devices: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # [{"role": "input"|"output", "device": "/dev/loop9"}]
    data_devices: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    snippet_volume: Mapped[str | None] = mapped_column(String(255), nullable=True)
    teardown_state: Mapped[str | None] = mapped_column(String(20), nullable=True)
    teardown_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_teardown_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    teardown_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class YaraScanHit(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "yara_scan_hits"

    scan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("yara_scans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # `disk1-part2-ntfs/Users/x/evil.exe` (volume folder + path inside it).
    path: Mapped[str] = mapped_column(Text, nullable=False)
    rule: Mapped[str] = mapped_column(String(255), nullable=False)
    namespace: Mapped[str] = mapped_column(String(80), nullable=False, default="default")
    tags: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The file is unchanged since an earlier scan, which found this hit.
    unchanged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class YaraHitAcceptance(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    """A platform admin accepting a hit as a false positive: this rule on this
    path of this workload. Append-only (migration 0078's trigger). No foreign
    key on the group: the history outlives a removed datastore."""

    __tablename__ = "yara_hit_acceptances"

    backup_group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str] = mapped_column(String(80), nullable=False)
    rule: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
