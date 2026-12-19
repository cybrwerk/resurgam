"""Backup plans (ADR 0041)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

SelectionMode = Literal["vmids", "pool", "tags", "all"]
_KEEP = Field(default=None, ge=1, le=10000)


class BackupPlanIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, description="Name, unique per customer.")
    description: str | None = Field(default=None, max_length=2000, description="Free text for operators.")
    pve_cluster_id: UUID = Field(description="The PVE cluster whose guests the plan backs up.")
    selection_mode: SelectionMode = Field(
        description="How guests are chosen: `vmids` (a fixed list), `pool` (a PVE pool, PVE resolves members at "
        "backup time), `tags` (guests with any of `tags`; PVE backup jobs can't select by tag, so RESURGAM "
        "resolves the tags at every check and keeps the job's VMID list current), `all` (every guest, optionally "
        "only on `node`, minus `exclude_vmids`)."
    )
    vmids: list[int] = Field(default_factory=list, description="For `vmids`: the guests.")
    pool: str | None = Field(default=None, max_length=100, description="For `pool`: the PVE pool name.")
    tags: list[str] = Field(default_factory=list, description="For `tags`: PVE tags; a guest with any of them is in.")
    node: str | None = Field(default=None, max_length=100, description="Only back up guests on this node.")
    exclude_vmids: list[int] = Field(default_factory=list, description="For `all` and `tags`: guests left out.")
    schedule: str = Field(min_length=1, max_length=255, description="PVE calendar event, e.g. `02:30` or `sat 03:00`.")
    storage: str = Field(
        min_length=1,
        max_length=100,
        description="PVE storage of type `pbs` the backups go to. Its PBS datastore and namespace must be in "
        "RESURGAM; the plan's retention is a PBS prune job on that namespace.",
    )
    mode: Literal["snapshot", "suspend", "stop"] = Field(default="snapshot", description="vzdump mode.")
    notes_template: str = Field(
        default="{{guestname}}",
        max_length=255,
        description="Backup notes; keep `{{guestname}}` so RESURGAM shows workload names. Empty: none.",
    )
    mailnotification: Literal["always", "failure"] | None = Field(default=None, description="PVE's own job mail.")
    mailto: str | None = Field(default=None, max_length=500, description="Recipients of PVE's job mail.")
    enabled: bool = Field(default=True, description="Whether the PVE job runs.")
    keep_last: int | None = _KEEP
    keep_hourly: int | None = _KEEP
    keep_daily: int | None = _KEEP
    keep_weekly: int | None = _KEEP
    keep_monthly: int | None = _KEEP
    keep_yearly: int | None = _KEEP
    prune_schedule: str = Field(
        default="daily", min_length=1, max_length=255, description="When the PBS prune job runs (calendar event)."
    )
    protection_policy_id: UUID | None = Field(
        default=None,
        description="Protection Policy (SLA) of the plan; workloads it backs up get it unless they have one.",
    )

    @model_validator(mode="after")
    def _selection(self):
        mode = self.selection_mode
        if mode == "vmids" and not self.vmids:
            raise ValueError("selection_mode 'vmids' needs at least one VMID")
        if mode == "pool" and not self.pool:
            raise ValueError("selection_mode 'pool' needs a pool")
        if mode == "tags" and not [t for t in self.tags if t.strip()]:
            raise ValueError("selection_mode 'tags' needs at least one tag")
        if self.exclude_vmids and mode not in ("all", "tags"):
            raise ValueError("exclude_vmids only works with selection_mode 'all' or 'tags'")
        return self


class CreateBackupPlanRequest(BackupPlanIn):
    customer_id: UUID = Field(description="The customer the plan belongs to.")


class FieldDiffOut(BaseModel):
    field: str = Field(description="PVE/PBS field name, e.g. `schedule`, `keep-daily`, `enabled`.")
    expected: str | None = Field(description="RESURGAM's value (null: not set).")
    actual: str | None = Field(description="The value on PVE/PBS (null: not set).")


class ManagedJobOut(BaseModel):
    kind: Literal["vzdump", "prune"] = Field(description="`vzdump`: the PVE backup job; `prune`: the PBS prune job.")
    remote_id: str = Field(description="The job's id on PVE/PBS.")
    applied_at: datetime = Field(description="When RESURGAM last wrote (or adopted) it.")
    drift_state: Literal["changed", "missing", "disabled"] | None = Field(
        description="At the last check: changed on PVE/PBS, deleted there, or switched off there; null = as applied."
    )
    drift: list[FieldDiffOut] = Field(description="The fields that differ from what RESURGAM applied.")
    drift_since: datetime | None = Field(description="Since when the drift is seen.")


class BackupPlanOut(BackupPlanIn):
    id: UUID = Field(description="Plan ID.")
    customer_id: UUID = Field(description="Owning customer.")
    customer_name: str | None = Field(description="Its name.")
    pve_cluster_name: str | None = Field(description="Name of the PVE cluster.")
    datastore_id: UUID | None = Field(description="RESURGAM datastore the storage writes to.")
    datastore_name: str | None = Field(description="Its name.")
    namespace: str = Field(description="PBS namespace the storage writes to; empty = root.")
    status: Literal["draft", "applied", "drift"] = Field(
        description="`draft`: never applied; `applied`: jobs as RESURGAM wrote them; `drift`: a job was changed, "
        "deleted or disabled on PVE/PBS."
    )
    severity: Literal["critical", "warning"] | None = Field(
        description="Of the drift: critical when the backup job is missing or disabled (nothing is backed up)."
    )
    applied_at: datetime | None = Field(description="Last apply.")
    checked_at: datetime | None = Field(description="Last regular check.")
    check_error: str | None = Field(description="Why the last check failed, if it did.")
    covered_vmids: list[int] = Field(description="Guests the plan backed up at the last check or apply.")
    jobs: list[ManagedJobOut] = Field(description="The jobs RESURGAM manages for this plan.")

    @model_validator(mode="after")
    def _selection(self):  # stored plans are shown as they are
        return self


class JobPreviewOut(BaseModel):
    kind: Literal["vzdump", "prune"] = Field(description="Which job.")
    remote_id: str = Field(description="Its id on PVE/PBS.")
    action: Literal["create", "update", "delete", "none"] = Field(description="What apply will do.")
    changes: list[FieldDiffOut] = Field(description="Per field: what apply writes (`expected`) over what is there.")
    drift_state: Literal["changed", "missing", "disabled"] | None = Field(description="Drift right now.")


class WorkloadRetentionOut(BaseModel):
    workload: str = Field(description="Workload label.")
    kept: int = Field(description="Backups the retention keeps.")
    removed: int = Field(description="Backups the next prune would delete.")


class RetentionEffectOut(BaseModel):
    workloads: int = Field(description="Workloads in the namespace.")
    backups: int = Field(description="Their backups on PBS now.")
    removed: int = Field(description="Of those, how many the next prune run would delete -- PBS's own algorithm.")
    per_workload: list[WorkloadRetentionOut] = Field(description="Per workload, most deletions first (max 50).")


class BackupPlanPreviewOut(BaseModel):
    preview_hash: str = Field(description="Pass it to apply; apply refuses if anything changed since.")
    jobs: list[JobPreviewOut] = Field(description="The vzdump and the prune job.")
    covered_vmids: list[int] = Field(description="Guests the plan selects right now.")
    conflicts: list[str] = Field(description="Problems that block apply.")
    warnings: list[str] = Field(description="Points to check; they don't block apply.")
    retention: RetentionEffectOut | None = Field(
        description="Only when the prune job is created or changed: what it would delete from the existing backups."
    )
    can_apply: bool = Field(description="No conflict and something to write.")


class ApplyBackupPlanRequest(BaseModel):
    preview_hash: str = Field(min_length=1, max_length=64, description="`preview_hash` from the preview you checked.")


class AdoptBackupJobRequest(BaseModel):
    pve_cluster_id: UUID = Field(description="Cluster of the existing PVE backup job.")
    job_id: str = Field(min_length=1, max_length=100, description="The PVE backup job's id.")
    customer_id: UUID = Field(description="Customer the new plan belongs to.")
    name: str = Field(min_length=1, max_length=100, description="Name of the new plan.")
    protection_policy_id: UUID | None = Field(default=None, description="Optional Protection Policy.")
