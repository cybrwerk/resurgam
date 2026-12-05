import uuid
from datetime import datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

FileIndexJobStatus = Literal["pending", "running", "paused", "completed", "failed", "cancelled"]
FileIndexJobTrigger = Literal["manual", "bulk", "scheduled", "guest_exec_hook"]
FileIndexMethod = Literal["external_mount", "guest_exec_live", "guest_exec_ephemeral"]


class FileIndexJobOut(BaseModel):
    """Polled by the frontend (mirrors `FileRestoreJobOut`'s shape, ADR
    0013) until `status` reaches a terminal value -- though unlike a
    file-restore job, `paused` is a real, expected non-terminal state a
    caller may see repeatedly (waiting for its customer's time window).
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(
        description="Job ID.",
    )
    status: FileIndexJobStatus = Field(
        description="`pending`, `running`, `paused` (outside the time window), `completed`, `failed` or `cancelled`.",
    )
    trigger: FileIndexJobTrigger = Field(
        description="What started the job: `manual`, `bulk`, `scheduled` or `guest_exec_hook` (after a backup, for "
        "`guest_exec_live`).",
    )
    file_index_method: FileIndexMethod = Field(
        description="How this job indexes: 'external_mount' (PBS file-restore/catalog tools, unchanged), "
        "'guest_exec_live' (a PVE hookscript ran guest-exec against the already-running production VM at its own real backup), "
        "or 'guest_exec_ephemeral' (a disposable snapshot clone was booted, indexed, and destroyed)."
    )
    guest_exec_target_vmid: int | None = Field(
        default=None,
        description="For a guest-exec method: the VMID indexing actually ran against -- a freshly allocated clone for "
        "'guest_exec_ephemeral', or the production VM's own real VMID for 'guest_exec_live'.",
    )
    guest_exec_target_node: str | None = Field(default=None, description="The PVE node guest_exec_target_vmid runs on.")
    backup_group_id: uuid.UUID = Field(
        description="Backup group being indexed.",
    )
    workload_label: str = Field(
        description="The backup group's resolved name and VMID/CTID (e.g. 'Office-PC (116)') -- resolved "
        "server-side so a job list never needs a second lookup just to show which workload a job belongs to."
    )
    backup_snapshot_id: uuid.UUID = Field(
        description="Snapshot being indexed.",
    )
    entries_indexed: int = Field(
        description="Number of entries written so far.",
    )
    current_path: str | None = Field(
        default=None,
        description="Path currently being processed (progress indicator).",
    )
    cancel_requested: bool = Field(
        description="Whether cancellation was requested for a running job.",
    )
    error_code: str | None = Field(
        default=None,
        description="Machine-readable error code, if failed.",
    )
    error_message: str | None = Field(
        default=None,
        description="Error text, if failed.",
    )
    paused_at: datetime | None = Field(
        default=None,
        description="When the job was paused, if it is.",
    )
    started_at: datetime | None = Field(
        default=None,
        description="When the job started running.",
    )
    completed_at: datetime | None = Field(
        default=None,
        description="When the job finished.",
    )
    created_at: datetime = Field(
        description="When the job was queued.",
    )


class BulkFileIndexJobResult(BaseModel):
    created_job_ids: list[uuid.UUID] = Field(description="IDs of the index jobs queued, one per snapshot.")
    skipped_already_indexed: int = Field(
        description="Snapshots skipped because they are already indexed or have an index job in progress."
    )


class FileIndexEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(
        description="Index entry ID.",
    )
    backup_snapshot_id: uuid.UUID = Field(
        description="Snapshot the entry belongs to.",
    )
    backup_group_id: uuid.UUID = Field(
        description="Backup group of that snapshot.",
    )
    archive: str = Field(
        description="Archive inside the snapshot, e.g. `drive-scsi0.img.fidx` (VM disk) or `root.pxar` (CT).",
    )
    path: str = Field(
        description="Full path inside the archive, e.g. `/etc/hosts`.",
    )
    filename: str = Field(
        description="Last path component.",
    )
    type: Literal["file", "directory", "symlink", "other"] = Field(
        description="`file`, `directory`, `symlink` or `other`.",
    )
    size_bytes: int | None = Field(
        default=None,
        description="Size in bytes (files only).",
    )
    mtime: datetime | None = Field(
        default=None,
        description="Last modification time, if known.",
    )


class FileIndexSearchResponse(BaseModel):
    items: list[FileIndexEntryOut] = Field(
        description="Matching index entries of this page.",
    )
    has_more: bool = Field(
        description="Whether more results exist after this page (use `offset`).",
    )


class SnapshotIndexStatusOut(BaseModel):
    """Batched "which of this group's snapshots have a completed index"
    answer -- the Unified File Workspace's calendar/tree/browser all need
    this once per group, not once per snapshot. Raised directly by the
    user: the frontend previously had no real way to know this at all,
    only a fragile "is the root listing empty" heuristic.
    """

    indexed_snapshot_ids: list[uuid.UUID] = Field(
        description="IDs of the group's snapshots that have at least one File Index entry.",
    )


class CustomerFileIndexSettingsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    customer_id: uuid.UUID = Field(
        description="Customer these settings belong to.",
    )
    enabled: bool = Field(
        description="Whether File Indexing is active for this customer.",
    )
    retention_days: int = Field(
        description="Days index entries are kept after indexing.",
    )
    schedule_enabled: bool = Field(
        description="Whether scheduled indexing rounds run.",
    )
    schedule_interval_hours: int | None = Field(
        default=None,
        description="Hours between scheduled indexing rounds.",
    )
    window_start_time: time | None = Field(
        default=None,
        description="Start of the daily window (UTC) in which index jobs may run; null = no window.",
    )
    window_end_time: time | None = Field(
        default=None,
        description="End of the daily window (UTC); null = no window.",
    )
    next_scheduled_run_at: datetime | None = Field(
        default=None,
        description="When the next scheduled round is due; null if the schedule is off.",
    )
    guest_exec_pve_cluster_id: uuid.UUID | None = Field(
        default=None,
        description="Default lab-enabled PVE cluster a 'guest_exec_ephemeral' job's disposable clone boots on.",
    )
    guest_exec_target_node: str | None = Field(
        default=None, description="Default PVE node for 'guest_exec_ephemeral' boots."
    )
    guest_exec_target_storage: str | None = Field(
        default=None, description="Default PVE storage for 'guest_exec_ephemeral' boots."
    )
    full_reindex_every_n_runs: int | None = Field(
        default=None,
        description="Every Nth guest-exec index for a group forces a full walk (instead of incremental) and purges "
        "stale entries not seen in that run -- reconciles deletions/renames an incremental pass can't see. "
        "Null disables periodic full reconciliation.",
    )


def _validate_window(schedule_interval_hours: int | None, schedule_enabled: bool, window_start, window_end) -> None:
    if schedule_enabled and schedule_interval_hours is None:
        raise ValueError("schedule_interval_hours is required when schedule_enabled is true")
    if (window_start is None) != (window_end is None):
        raise ValueError("window_start_time and window_end_time must be set together")


class CustomerFileIndexSettingsCreateRequest(BaseModel):
    enabled: bool = Field(
        default=True,
        description="Master switch for this customer's File Indexing. `false` pauses all indexing (manual, scheduled, "
        "hookscript-triggered) but keeps the settings and existing index.",
    )
    retention_days: int = Field(
        description="How long index entries are kept, in days after they were indexed; older entries are purged "
        "automatically (entries of snapshots pruned on PBS are removed earlier).",
    )
    schedule_enabled: bool = Field(
        default=False,
        description="Index automatically: every `schedule_interval_hours`, the newest snapshot of each backup group that "
        "has File Indexing enabled is indexed (if not already). Requires `schedule_interval_hours`.",
    )
    schedule_interval_hours: int | None = Field(
        default=None,
        description="Hours between scheduled indexing rounds.",
    )
    window_start_time: time | None = Field(
        default=None,
        description="Start of the daily time window (UTC, `HH:MM:SS`) in which index jobs may run; outside it jobs pause "
        "and resume later. Set together with `window_end_time`; both null = no restriction. Windows over "
        "midnight (e.g. 22:00-04:00) work.",
    )
    window_end_time: time | None = Field(
        default=None,
        description="End of the daily time window (UTC, `HH:MM:SS`). Set together with `window_start_time`.",
    )
    guest_exec_pve_cluster_id: uuid.UUID | None = Field(
        default=None,
        description="Lab-enabled PVE cluster on which `guest_exec_ephemeral` jobs boot their disposable clone. Needed "
        "only if a group uses that method.",
    )
    guest_exec_target_node: str | None = Field(
        default=None,
        description="PVE node for `guest_exec_ephemeral` clones, e.g. `pve1`.",
    )
    guest_exec_target_storage: str | None = Field(
        default=None,
        description="PVE storage for `guest_exec_ephemeral` clones, e.g. `local-lvm`.",
    )
    full_reindex_every_n_runs: int | None = Field(
        default=None,
        description="Every Nth guest-exec index of a group walks everything instead of only changed files and removes "
        "entries that no longer exist (catches deletions/renames). Null = never.",
    )

    @model_validator(mode="after")
    def _check(self) -> "CustomerFileIndexSettingsCreateRequest":
        _validate_window(
            self.schedule_interval_hours, self.schedule_enabled, self.window_start_time, self.window_end_time
        )
        return self


class CustomerFileIndexSettingsUpdateRequest(BaseModel):
    enabled: bool | None = Field(
        default=None,
        description="Master switch for this customer's File Indexing. `false` pauses all indexing (manual, scheduled, "
        "hookscript-triggered) but keeps the settings and existing index. Omit to leave unchanged.",
    )
    retention_days: int | None = Field(
        default=None,
        description="How long index entries are kept, in days after they were indexed; older entries are purged "
        "automatically (entries of snapshots pruned on PBS are removed earlier). Omit to leave unchanged.",
    )
    schedule_enabled: bool | None = Field(
        default=None,
        description="Index automatically: every `schedule_interval_hours`, the newest snapshot of each backup group that "
        "has File Indexing enabled is indexed (if not already). Requires `schedule_interval_hours`. Omit to "
        "leave unchanged.",
    )
    schedule_interval_hours: int | None = Field(
        default=None,
        description="Hours between scheduled indexing rounds. Omit to leave unchanged; send `null` to clear.",
    )
    window_start_time: time | None = Field(
        default=None,
        description="Start of the daily time window (UTC, `HH:MM:SS`) in which index jobs may run; outside it jobs pause "
        "and resume later. Set together with `window_end_time`; both null = no restriction. Windows over "
        "midnight (e.g. 22:00-04:00) work. Omit to leave unchanged; send `null` to clear.",
    )
    window_end_time: time | None = Field(
        default=None,
        description="End of the daily time window (UTC, `HH:MM:SS`). Set together with `window_start_time`. Omit to leave"
        " unchanged; send `null` to clear.",
    )
    guest_exec_pve_cluster_id: uuid.UUID | None = Field(
        default=None,
        description="Lab-enabled PVE cluster on which `guest_exec_ephemeral` jobs boot their disposable clone. Needed "
        "only if a group uses that method. Omit to leave unchanged; send `null` to clear.",
    )
    guest_exec_target_node: str | None = Field(
        default=None,
        description="PVE node for `guest_exec_ephemeral` clones, e.g. `pve1`. Omit to leave unchanged; send `null` to "
        "clear.",
    )
    guest_exec_target_storage: str | None = Field(
        default=None,
        description="PVE storage for `guest_exec_ephemeral` clones, e.g. `local-lvm`. Omit to leave unchanged; send "
        "`null` to clear.",
    )
    full_reindex_every_n_runs: int | None = Field(
        default=None,
        description="Every Nth guest-exec index of a group walks everything instead of only changed files and removes "
        "entries that no longer exist (catches deletions/renames). Null = never. Omit to leave unchanged; "
        "send `null` to clear.",
    )
