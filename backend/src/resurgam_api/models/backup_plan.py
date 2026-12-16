import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from resurgam_api.db import Base
from resurgam_api.models.base import CreatedAtMixin, UUIDPrimaryKeyMixin

SELECTION_MODES = ("vmids", "pool", "tags", "all")


class BackupPlan(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    """A RESURGAM-managed backup definition (ADR 0041): what is backed up, when,
    where to, and how long it is kept. Rendered into a PVE vzdump job and a PBS
    prune job (`BackupPlanJob`); RESURGAM is the source of truth, a change made
    directly on PVE/PBS is drift."""

    __tablename__ = "backup_plans"
    __table_args__ = (
        UniqueConstraint("customer_id", "name", name="uq_backup_plan_customer_name"),
        CheckConstraint("selection_mode IN ('vmids', 'pool', 'tags', 'all')", name="ck_backup_plan_selection_mode"),
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    pve_cluster_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pve_clusters.id", ondelete="CASCADE"), nullable=False
    )
    # Selection: exactly one mode; `exclude_vmids` applies to pool/tags/all.
    selection_mode: Mapped[str] = mapped_column(String(10), nullable=False)
    vmids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    pool: Mapped[str | None] = mapped_column(String(100), nullable=True)
    tags: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    node: Mapped[str | None] = mapped_column(String(100), nullable=True)
    exclude_vmids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # vzdump options.
    schedule: Mapped[str] = mapped_column(String(255), nullable=False)
    storage: Mapped[str] = mapped_column(String(100), nullable=False)
    mode: Mapped[str] = mapped_column(String(10), nullable=False, default="snapshot")
    notes_template: Mapped[str] = mapped_column(String(255), nullable=False, default="{{guestname}}")
    mailnotification: Mapped[str | None] = mapped_column(String(10), nullable=True)
    mailto: Mapped[str | None] = mapped_column(String(500), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Retention, rendered into a PBS prune job on the storage's namespace
    # (ADR 0041 decision A). All null = no prune job, keep everything.
    keep_last: Mapped[int | None] = mapped_column(Integer, nullable=True)
    keep_hourly: Mapped[int | None] = mapped_column(Integer, nullable=True)
    keep_daily: Mapped[int | None] = mapped_column(Integer, nullable=True)
    keep_weekly: Mapped[int | None] = mapped_column(Integer, nullable=True)
    keep_monthly: Mapped[int | None] = mapped_column(Integer, nullable=True)
    keep_yearly: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prune_schedule: Mapped[str] = mapped_column(String(255), nullable=False, default="daily")
    # Where the storage's backups land, resolved from PVE's storage config
    # when the plan is saved: the RESURGAM datastore and the PBS namespace.
    datastore_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("datastores.id", ondelete="SET NULL"), nullable=True
    )
    namespace: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # ADR 0041 decision D: the SLA yardstick; the plan's workloads get it.
    protection_policy_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("protection_policies.id", ondelete="SET NULL"), nullable=True
    )
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The regular check (drift, tags, coverage).
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    check_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Tag selection: the VMIDs the tags matched at the last check.
    resolved_vmids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)


class BackupPlanJob(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    """One PVE/PBS job a plan manages. `applied` is the configuration RESURGAM
    last wrote (or found when adopting), in PVE's/PBS's wire field names: the
    live job differing from it is drift; the plan rendering differently is a
    pending change."""

    __tablename__ = "backup_plan_jobs"
    __table_args__ = (
        UniqueConstraint("plan_id", "kind", name="uq_backup_plan_job_kind"),
        CheckConstraint("kind IN ('vzdump', 'prune')", name="ck_backup_plan_job_kind"),
    )

    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("backup_plans.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    # PVE cluster for vzdump, PBS instance for prune.
    pbs_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pbs_instances.id", ondelete="CASCADE"), nullable=True
    )
    remote_id: Mapped[str] = mapped_column(String(100), nullable=False)
    applied: Mapped[dict] = mapped_column(JSONB, nullable=False)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Drift as of the last check: null/"ok", "changed", "missing", "disabled".
    drift_state: Mapped[str | None] = mapped_column(String(10), nullable=True)
    drift: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    drift_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
