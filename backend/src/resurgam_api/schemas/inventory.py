from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

FileIndexMethod = Literal["external_mount", "guest_exec_live", "guest_exec_ephemeral"]


class BackupGroupOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(
        description="Backup group ID in RESURGAM.",
    )
    datastore_id: UUID = Field(
        description="Datastore the group is on.",
    )
    namespace: str = Field(
        description="PBS namespace; empty = root.",
    )
    backup_type: str = Field(
        description="`vm`, `ct` or `host`.",
    )
    backup_id: str = Field(
        description="PBS backup ID, usually the VMID, e.g. `105`.",
    )
    resolved_name: str | None = Field(
        description="Workload name from the PBS group notes or, as fallback, from the linked PVE cluster; null if "
        "unknown.",
    )
    owner: str | None = Field(
        description="PBS owner of the group (user or token), e.g. `backup@pbs!pve1`.",
    )
    last_backup_at: datetime | None = Field(
        description="Time of the newest snapshot.",
    )
    last_verify_status: str = Field(
        description="Verify state of the newest snapshot: `ok`, `failed`, `none` (not verified) or `unknown`.",
    )
    protection_policy_id: UUID | None = Field(
        description="Assigned protection policy; null = none.",
    )
    protection_status: str = Field(
        description="`ok`, `warning`, `critical`, or `unknown` (no policy assigned).",
    )
    customer_id: UUID | None = Field(
        description="The group's own customer override; null = follows its datastore.",
    )
    effective_customer_id: UUID | None = Field(
        description="Customer the group actually belongs to (override, else the datastore's customer).",
    )
    file_index_enabled: bool = Field(
        description="Whether File Indexing is enabled for this group.",
    )
    file_index_exclude_patterns: list[str] = Field(
        description="Regex patterns of paths left out of the File Index.",
    )
    file_index_method: FileIndexMethod = Field(
        description="How this group is indexed: 'external_mount' (PBS file-restore/catalog tools, default), "
        "'guest_exec_live' (a PVE hookscript indexes the live production VM at its own real backup's completion), "
        "or 'guest_exec_ephemeral' (boots a disposable snapshot clone, indexes it, destroys it). VM-only in practice."
    )
    guest_exec_live_pve_cluster_id: UUID | None = Field(
        default=None,
        description="Required only for 'guest_exec_live': the PVE cluster hosting this group's production VM -- "
        "where resurgam-lab-agent sets the hookscript. Distinct from any lab-compute cluster used for "
        "'guest_exec_ephemeral'.",
    )
    last_synced_at: datetime = Field(
        description="When the collector last saw this group on PBS.",
    )
    superseded_at: datetime | None = Field(
        default=None,
        description=(
            "Set when this VMID slot's guest identity changed (a reused VMID) and this "
            "row was closed out in favor of a new generation -- see collector.sync's "
            "split-on-rename behavior. Null means this is the current generation."
        ),
    )
    latest_crypt_mode: str | None = Field(
        default=None,
        description="Encryption of this group's newest backup ('none', 'encrypt', 'sign-only', 'mixed'), "
        "or null when not known yet.",
    )
    latest_key_fingerprint: str | None = Field(
        default=None,
        description="Key fingerprint of this group's newest backup, null if it is unencrypted.",
    )
    key_fingerprints: list[str] = Field(
        default_factory=list,
        description="Every encryption key fingerprint used by any backup of this group, oldest first. More than "
        "one means the key was changed: older and newer backups need different keys.",
    )
    key_changed: bool = Field(
        default=False,
        description="True when the newest backup uses a different key (or no key) than the backup before it.",
    )
    removed_from_pbs_at: datetime | None = Field(
        default=None,
        description=(
            "Set when the Collector's most recent sync no longer found this backup on PBS at "
            "all (deleted/pruned, not renamed -- see superseded_at for that case). History is "
            "preserved; this only means it's no longer current. Cleared automatically if PBS "
            "reports it again in a later sync."
        ),
    )


class SetFileIndexExcludePatternsRequest(BaseModel):
    patterns: list[str] = Field(
        description="Regular expressions (Python syntax, case-insensitive) matched with search against each file's path "
        "inside the backup; matching files and folders are left out of the File Index, e.g. "
        "`(^|/)Windows/WinSxS(/|$)`. Replaces the whole list; `[]` indexes everything. An invalid pattern is "
        "rejected with 400 `invalid_pattern`.",
    )


class SetFileIndexMethodRequest(BaseModel):
    method: FileIndexMethod = Field(
        description="How this group is indexed: `external_mount` (default; PBS file-restore/catalog tools read the backup"
        " from outside), `guest_exec_live` (resurgam-lab-agent's hookscript indexes the running production VM"
        " via the guest agent after each real backup; needs `guest_exec_live_pve_cluster_id`) or "
        "`guest_exec_ephemeral` (boots a disposable clone of the snapshot on the customer's lab cluster, "
        "indexes it, destroys it; needs the customer's guest-exec settings).",
    )
    guest_exec_live_pve_cluster_id: UUID | None = Field(
        default=None,
        description="Required when method is 'guest_exec_live' -- the PVE cluster hosting this group's "
        "production VM. Ignored for the other two methods.",
    )


class FileIndexDefaultExcludePatternsOut(BaseModel):
    patterns: list[str] = Field(
        description=(
            "The regex patterns every newly synced backup group starts with (see "
            "BackupGroup.file_index_exclude_patterns's default). Exposed read-only so the "
            "frontend can offer to reapply the same list to a group whose patterns were "
            "cleared or customized, without hardcoding a second copy of it."
        )
    )


class BackupSnapshotOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(description="RESURGAM's id for this backup (snapshot).")
    backup_group_id: UUID = Field(description="The backup group (workload) the backup belongs to.")
    snapshot_time: datetime = Field(description="When the backup was made (PBS's backup-time).")
    verify_status: str = Field(
        description="Result of PBS's last verification of this backup: 'ok', 'failed', 'none' (never verified) or 'unknown' (a state RESURGAM doesn't recognize)."
    )
    size_bytes: int | None = Field(
        description="Logical size of the backup as PBS reports it (whole disks, before deduplication); null if PBS "
        "reports none."
    )
    crypt_mode: str | None = Field(
        default=None,
        description="Client-side encryption of this backup's data as PBS reports it: 'none', 'encrypt', "
        "'sign-only' (signed but readable), 'mixed' (archives differ), or null when not known yet "
        "(the next inventory sync fills it in).",
    )
    key_fingerprint: str | None = Field(
        default=None,
        description="Fingerprint of the encryption key this backup was made with (e.g. 'ad:a6:9b:...'), "
        "null for an unencrypted backup. Reading the backup needs exactly this key.",
    )
    upload_stats_state: str | None = Field(
        default=None,
        description="Whether PBS's upload statistics for this backup were read (ADR 0034): null = not read yet "
        "(the Collector reads them over the next passes), 'ok', 'absent' (the manifest has none, e.g. written by "
        "an old PBS) or 'unavailable' (PBS could not return the manifest).",
    )
    upload_chunk_count: int | None = Field(
        default=None, description="Chunks this backup uploaded to PBS, including duplicates. Null without figures."
    )
    upload_bytes: int | None = Field(
        default=None,
        description="Uncompressed bytes this backup uploaded: what changed in the guest since the previous "
        "backup (or the whole used disk for a full upload). Null without figures.",
    )
    upload_compressed_bytes: int | None = Field(
        default=None, description="The same uploaded chunks after compression, in bytes. Null without figures."
    )
    upload_duplicate_chunks: int | None = Field(
        default=None,
        description="Uploaded chunks the datastore already had (from another guest or an older backup); they "
        "take no new space. Null without figures.",
    )
    last_synced_at: datetime = Field(description="When the Collector last saw this backup on PBS.")
    protected: bool = Field(
        default=False,
        description="PBS's protected flag as last seen: prune never removes it, deleting it needs an unprotect first.",
    )
    removed_from_pbs_at: datetime | None = Field(
        default=None,
        description="When the Collector found this backup gone from PBS; null while PBS still has it. Only "
        "listed with `include_removed=true`.",
    )
    removal_kind: str | None = Field(
        default=None,
        description="Why it went, as far as RESURGAM can tell (ADR 0040): `retention` (a prune job removes it), "
        "`mirrored` (a sync job with remove-vanished mirrored a deletion at the source), `no_policy` (no prune job "
        "covers it), `incomplete` (still being written when last seen -- a failed backup), `historic` (already gone "
        "before the previous pass saw it); suspicious, with an alarm: `against_retention` (the prune jobs would "
        "have kept it), `bulk` (half or more of the backups at once, no prune job), `group_removed` (all backups of "
        "the workload), `newest` (the newest backup), `protected` (a protected backup). Null while on PBS.",
    )


class TaskRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(description="Task row ID in RESURGAM.")
    pbs_instance_id: UUID = Field(description="PBS instance the task ran on.")
    upid: str = Field(description="PBS's unique task ID (UPID); use it to fetch the task log.")
    task_type: str = Field(
        description="`backup`, `verify`, `prune`, `garbage_collection`, `sync`, or `unknown` for any other PBS "
        "worker type."
    )
    worker_id: str | None = Field(
        description="PBS worker ID; starts with the datastore name, e.g. `store1:vm/105`, or just `store1` for "
        "garbage collection. Null if PBS gave none."
    )
    status: str = Field(
        description="`running` (no end time yet), `ok`, `warning` (PBS ended it with `WARNINGS: n`), `error` (any "
        "other PBS end status), or `unknown` (ended without a status)."
    )
    started_at: datetime = Field(description="When the task started.")
    ended_at: datetime | None = Field(description="When the task ended; null while running.")
    task_user: str | None = Field(description="PBS user or token that started the task, e.g. `root@pam`.")
    last_synced_at: datetime = Field(description="When the Collector last updated this row.")


class TaskSyncOut(BaseModel):
    reachable: bool = Field(description="Whether PBS's task list could be read.")
    tasks_created: int = Field(description="Tasks seen for the first time this pass.")
    tasks_updated: int = Field(description="Already known tasks whose status and end time were refreshed.")
    error: str | None = Field(description="Connectivity error, when reachable is false.")


class DatastoreSyncOut(BaseModel):
    datastore_id: UUID = Field(description="Datastore that was synced.")
    datastore_name: str = Field(description="Its PBS name.")
    reachable: bool = Field(description="Whether the datastore's inventory could be read.")
    groups_created: int = Field(
        description="Backup groups seen for the first time, incl. a new generation after a VMID was reused."
    )
    groups_updated: int = Field(
        description="Known backup groups PBS still lists, refreshed this pass (incl. one closed out after a VMID was "
        "reused)."
    )
    groups_removed: int = Field(description="Backup groups no longer on PBS, newly marked `removed_from_pbs_at`.")
    snapshots_created: int = Field(description="Snapshots seen for the first time.")
    snapshots_updated: int = Field(
        description="Known snapshots PBS still lists; their verify state, size and encryption were refreshed."
    )
    snapshots_removed: int = Field(
        default=0,
        description="Snapshots PBS no longer lists, newly marked `removed_from_pbs_at` this pass (ADR 0040), "
        "whatever the reason.",
    )
    suspicious_snapshot_removals: int = Field(
        default=0,
        description="Of `snapshots_removed`, the ones that raise an alarm: the newest or a protected backup, "
        "against the prune jobs' retention, many at once, or a whole workload's backups.",
    )
    error: str | None = Field(description="Error text, when reachable is false.")


class SyncJobSyncOut(BaseModel):
    reachable: bool = Field(description="Whether PBS's sync job configuration could be read.")
    sync_jobs_created: int = Field(description="Sync jobs seen for the first time.")
    sync_jobs_updated: int = Field(description="Known sync jobs whose configuration was refreshed.")
    sync_jobs_removed: int = Field(
        default=0,
        description="Sync jobs no longer configured on PBS whose RESURGAM mirror row was deleted this pass.",
    )
    error: str | None = Field(description="Connectivity error, when reachable is false.")


class DatastoreDiscoveryOut(BaseModel):
    """Automatic datastore discovery, run at the start of every Collector pass."""

    reachable: bool = Field(description="Whether PBS's datastore configuration (GET /config/datastore) was readable.")
    created: list[str] = Field(
        default_factory=list, description="Datastores newly found on PBS and imported automatically (unassigned)."
    )
    updated: list[str] = Field(default_factory=list, description="Known datastores whose path or comment changed.")
    removed: list[str] = Field(
        default_factory=list,
        description="Datastores PBS no longer lists, newly marked removed_from_pbs_at (nothing is deleted).",
    )
    restored: list[str] = Field(
        default_factory=list, description="Previously removed datastores that PBS lists again (mark cleared)."
    )
    error: str | None = Field(default=None, description="Connectivity error, when reachable is false.")


class AclSyncOut(BaseModel):
    reachable: bool = Field(description="Whether the ACL listing call to PBS succeeded.")
    entries_synced: int = Field(
        description="How many ACL entries PBS reported this pass (a full replace, not a delta)."
    )
    error: str | None = Field(default=None, description="Connectivity error, when reachable is false.")


class PbsInstanceSyncOut(BaseModel):
    tasks: TaskSyncOut = Field(description="Task history sync result.")
    sync_jobs: SyncJobSyncOut = Field(description="Sync job configuration sync result.")
    acl: AclSyncOut = Field(description="PBS ACL sync result.")
    datastores: list[DatastoreSyncOut] = Field(description="Inventory sync result per datastore still present on PBS.")
    discovery: DatastoreDiscoveryOut | None = Field(
        default=None,
        description="Datastore discovery result (new / updated / removed / restored datastore names) for this pass.",
    )


class SyncJobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(description="Sync job row ID in RESURGAM.")
    pbs_instance_id: UUID = Field(description="PBS instance the job is configured on.")
    job_id: str = Field(description="PBS's own sync job ID.")
    remote_name: str | None = Field(
        description="PBS remote the job syncs with; null for a sync between two datastores of the same PBS."
    )
    remote_store: str = Field(description="Datastore name on the remote side.")
    local_store_name: str = Field(description="Datastore name on this PBS.")
    local_datastore_id: UUID | None = Field(
        description="The imported RESURGAM datastore matching `local_store_name`; null if not imported."
    )
    schedule: str | None = Field(description="PBS calendar event, e.g. `daily`; null = manual only.")
    remove_vanished: bool | None = Field(
        description="Whether the job deletes snapshots that vanished on the source; null if PBS gave no value."
    )
    comment: str | None = Field(description="PBS comment of the job.")
    last_synced_at: datetime = Field(description="When the Collector last refreshed this row.")
