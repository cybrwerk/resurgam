"""YARA malware scan API shapes (ADR 0036)."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

ScanStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
Verdict = Literal["clean", "hits", "incomplete"]
Trigger = Literal["manual", "anomaly", "schedule"]


# --- user side -------------------------------------------------------------------


class YaraScanCreateRequest(BaseModel):
    backup_snapshot_id: uuid.UUID = Field(description="The VM backup (snapshot) to scan.")
    full_scan: bool = Field(
        default=False,
        description="Scan every file. False = only files that changed since this workload's last scan with the "
        "same rules (a full scan still happens when the rules changed or the last full scan is older than the "
        "configured number of days).",
    )


class YaraVolumeOut(BaseModel):
    name: str | None = Field(description="The volume's folder name (`disk1-part2-ntfs`), None if not mounted.")
    archive: str | None = Field(default=None, description="The backup's disk archive (`drive-scsi0.img.fidx`).")
    partition: str | None = Field(default=None, description="Partition or LVM volume (`part2`, `vg0-root`).")
    fstype: str | None = Field(default=None, description="File system type as detected (`ntfs`, `ext4`, ...).")
    mounted: bool = Field(description="Whether the volume was mounted (read-only) and scanned.")
    reason: str | None = Field(
        default=None,
        description="Why it was not mounted: `encrypted`, `unsupported`, `mount_failed`, `swap`, `no_filesystem`, "
        "`lvm_unreadable`, `lvm_activation_failed`.",
    )
    detail: str | None = Field(default=None, description="The mount error, if any.")


class YaraHitAcceptanceOut(BaseModel):
    reason: str = Field(description="Why the hit was accepted as a false positive.")
    accepted_by: str | None = Field(description="Who accepted it (display name or e-mail).")
    accepted_at: datetime = Field(description="When it was accepted.")


class YaraHitOut(BaseModel):
    id: uuid.UUID = Field(description="Hit id.")
    path: str = Field(description="Volume folder and path inside it (`disk1-part2-ntfs/Users/x/a.exe`).")
    rule: str = Field(description="The matching rule's identifier.")
    namespace: str = Field(description="The rule's namespace: `forge` (YARA Forge) or `own_<file>` (uploaded).")
    tags: list[str] = Field(description="The rule's tags.")
    description: str | None = Field(description="The rule's `description` meta, if it has one.")
    unchanged: bool = Field(
        description="The file is unchanged since an earlier scan that found this hit; it was not read again."
    )
    acceptance: YaraHitAcceptanceOut | None = Field(
        description="Set when this rule on this path of this workload is accepted as a false positive."
    )


class YaraScanOut(BaseModel):
    id: uuid.UUID = Field(description="Scan id.")
    backup_group_id: uuid.UUID = Field(description="The scanned workload (backup group).")
    backup_snapshot_id: uuid.UUID = Field(description="The scanned backup.")
    workload_label: str = Field(description="The workload's display label, `name (id)`.")
    datastore_name: str = Field(description="The datastore holding the backup.")
    customer_name: str | None = Field(description="The workload's customer, if assigned.")
    snapshot_time: datetime = Field(description="When the scanned backup was made.")
    trigger: Trigger = Field(
        description="Why it ran: `manual`, `anomaly` (after a change anomaly) or `schedule` (daily scan)."
    )
    full_scan: bool = Field(description="Requested as a full scan.")
    runner: Literal["lab_agent", "appliance"] = Field(
        description="Where it runs: `lab_agent` (VM backups, an offline helper VM on the scan cluster) or "
        "`appliance` (container and host backups, read with the Proxmox file-restore tools on the appliance)."
    )
    status: ScanStatus = Field(description="Where the scan is.")
    verdict: Verdict | None = Field(
        description="For a completed scan: `hits` (at least one hit not accepted), `clean` (complete, no open hit) or "
        "`incomplete` (no open hit, but something was not checked: a volume that could not be mounted, file errors, "
        "unscannable names or the time limit). None while queued/running and for failed scans."
    )
    open_hits: int = Field(description="Hits not accepted as false positives.")
    total_hits: int = Field(description="All hits, accepted ones included.")
    requested_by: str | None = Field(description="Who requested it (manual scans).")
    ruleset_id: uuid.UUID = Field(description="The rule set the scan used.")
    ruleset_created_at: datetime | None = Field(description="When that rule set was created.")
    created_at: datetime = Field(description="When the scan was queued.")
    claimed_at: datetime | None = Field(description="When the lab agent started it.")
    finished_at: datetime | None = Field(description="When it ended.")
    cancel_requested: bool = Field(description="A cancel was requested and the agent has not stopped yet.")
    error: str | None = Field(description="Why it failed, if it did.")
    progress: dict = Field(
        description="While running: `phase` (starting, compiling, mounting, listing, scanning, writing) and "
        "`files_total`, `files_to_scan`, `files_done`, `bytes_done`, `hits` once known."
    )
    incremental: bool | None = Field(description="Whether only changed files were read.")
    files_total: int | None = Field(description="Regular files found on the mounted volumes.")
    files_scanned: int | None = Field(description="Files read and scanned in this run.")
    files_unchanged: int | None = Field(description="Files unchanged since an earlier scan, not read again.")
    files_too_large: int | None = Field(description="Files above the size limit, not scanned.")
    files_unscannable: int | None = Field(description="Files whose name contains a line break, not scanned.")
    files_errors: int | None = Field(description="Files or folders that could not be read.")
    bytes_scanned: int | None = Field(description="Bytes read in this run.")
    time_limit_reached: bool | None = Field(description="The scan hit its time limit before the end.")
    volumes: list[YaraVolumeOut] = Field(description="Every partition/volume found on the backup's disks.")
    teardown_pending: bool = Field(description="The agent still has to remove the helper VM or mappings.")


class YaraScanDetailOut(YaraScanOut):
    hits: list[YaraHitOut] = Field(description="Every hit, open ones first.")
    error_samples: list[str] = Field(description="Up to 20 error lines from the scan, for diagnosis.")


class YaraScansOut(BaseModel):
    scans: list[YaraScanOut] = Field(description="Scans, newest first.")


class YaraWorkloadOut(BaseModel):
    backup_group_id: uuid.UUID = Field(description="The workload (backup group).")
    workload_label: str = Field(description="The workload's display label, `name (id)`.")
    datastore_name: str = Field(description="The datastore holding the backups.")
    customer_name: str | None = Field(description="The workload's customer, if assigned.")
    scheduled: bool = Field(description="The newest backup is scanned once a day (inside the scan window).")
    latest_scan_id: uuid.UUID | None = Field(description="The completed scan of the newest scanned backup.")
    latest_snapshot_time: datetime | None = Field(description="That backup's time.")
    latest_verdict: Verdict | None = Field(description="That scan's verdict.")
    latest_open_hits: int = Field(description="That scan's hits not accepted.")
    last_clean_snapshot_time: datetime | None = Field(
        description="The newest backup with a clean scan that PBS still lists: the suggested restore point."
    )
    active_scan_id: uuid.UUID | None = Field(description="A queued or running scan of this workload, if any.")
    active_scan_status: ScanStatus | None = Field(description="That scan's status.")


class YaraWorkloadsOut(BaseModel):
    workloads: list[YaraWorkloadOut] = Field(
        description="Every VM workload that was scanned or is scheduled, hits first."
    )


class YaraScheduleRequest(BaseModel):
    scheduled: bool = Field(description="True: scan this workload's newest backup once a day.")


class YaraHitAcceptRequest(BaseModel):
    hit_id: uuid.UUID = Field(description="The hit to accept as a false positive.")
    reason: str = Field(min_length=10, max_length=2000, description="Why this is not malware (at least 10 characters).")


# --- settings and rules -------------------------------------------------------------


class YaraSettingsBody(BaseModel):
    scan_cluster_id: uuid.UUID | None = Field(
        description="The lab cluster whose agent runs scans (needs what Disk Mounts needs). None = scanning off."
    )
    forge_package: Literal["off", "core", "extended"] = Field(
        description="YARA Forge package to load: `core` (high accuracy, recommended), `extended` (more rules, "
        "more false positives) or `off`."
    )
    forge_auto_update: bool = Field(description="Refresh the YARA Forge package weekly.")
    scan_on_anomaly: bool = Field(
        description="Scan the first suspicious backup and the last known-good backup of every change anomaly."
    )
    window_start_hour: int = Field(ge=0, le=23, description="Scheduled scans start from this hour (appliance time).")
    window_end_hour: int = Field(
        ge=0, le=23, description="... until this hour (exclusive; before the start hour = the window spans midnight)."
    )
    helper_cores: int = Field(ge=1, le=16, description="CPU cores of the scan helper VM (= scan threads).")
    helper_memory_mb: int = Field(ge=1024, le=32768, description="Memory of the scan helper VM in MiB.")
    skip_larger_mb: int = Field(ge=1, le=4096, description="Files larger than this (MiB) are not scanned.")
    file_timeout_seconds: int = Field(ge=5, le=3600, description="Time limit per file.")
    max_scan_hours: int = Field(ge=1, le=72, description="Time limit per scan.")
    full_rescan_days: int = Field(ge=1, le=365, description="Scan every file again after this many days.")


class YaraSettingsOut(YaraSettingsBody):
    scan_cluster_problems: list[str] = Field(
        description="What the scan cluster still lacks (`scan_cluster_missing`, `agent_token_missing`, "
        "`agent_not_seen`, `snippet_storage_missing`, `helper_template_missing`, `cluster_disabled`)."
    )
    appliance_problems: list[str] = Field(
        default_factory=list,
        description="What the appliance lacks for scanning container and host backups, which run on the appliance "
        "itself, not on the scan cluster (`pbs_client_missing`, `file_restore_missing`). Empty = ready.",
    )
    forge_release: str | None = Field(description="The YARA Forge release last loaded (`20261129`).")
    forge_checked_at: datetime | None = Field(description="When YARA Forge was last checked.")
    forge_error: str | None = Field(description="Why the last YARA Forge refresh failed, if it did.")


class YaraRuleSourceOut(BaseModel):
    namespace: str = Field(description="The source's namespace in the rule set (`forge`, `own_<file>`).")
    name: str = Field(description="Display name: the Forge package or the uploaded file name.")
    kind: Literal["forge", "upload"] = Field(description="Where the rules come from.")
    sha256: str = Field(description="SHA-256 of the rule file.")
    size: int = Field(description="Size of the rule file in bytes.")
    rule_count: int = Field(description="Rules declared in the file.")
    added_at: datetime | None = Field(description="When this version of the file was added.")
    added_by: str | None = Field(description="Who added it (None for the weekly refresh).")
    forge_release: str | None = Field(default=None, description="For YARA Forge: the release tag.")


class YaraRulesetOut(BaseModel):
    id: uuid.UUID = Field(description="Rule set id.")
    sha256: str = Field(description="Identity of the rule set (over every namespace and file hash).")
    rule_count: int = Field(description="Rules in the set.")
    engine_version: str = Field(description="The YARA-X version it was checked with.")
    change: str = Field(description="What created it: `forge_update`, `upload` or `removal`.")
    created_at: datetime = Field(description="When it was created.")
    sources: list[YaraRuleSourceOut] = Field(description="Its rule files.")


class YaraRulesOut(BaseModel):
    engine_available: bool = Field(description="Whether this backend has the YARA-X engine (the appliance does).")
    engine_version: str = Field(description="The shipped YARA-X version.")
    active: YaraRulesetOut | None = Field(description="The rule set new scans use; None before any rules exist.")
    history: list[YaraRulesetOut] = Field(description="Earlier rule sets, newest first (at most 10).")


class YaraRuleSourceDeleteOut(BaseModel):
    active: YaraRulesetOut | None = Field(description="The rule set after the removal.")


# --- lab agent side -------------------------------------------------------------------


class YaraAgentJobOut(BaseModel):
    id: uuid.UUID = Field(description="Scan id.")
    kind: Literal["scan", "teardown"] = Field(
        description="`scan`: claim and run it. `teardown`: remove what an earlier run left."
    )
    target_node: str | None = Field(description="The node the scan must run on (the agent's paired node).")
    helper_name: str = Field(description="The helper VM's name, `rsgm-yara-<id8>` (checked before destroying).")
    helper_vmid: int | None = Field(description="Teardown: the helper VM recorded.")
    mapped_devices: list[dict] = Field(description="Teardown: the PBS mappings recorded (`archive`, `device`).")
    data_devices: list[dict] = Field(description="Teardown: the input/output loop devices recorded.")
    snippet_volume: str | None = Field(description="Teardown: the cloud-init snippet recorded.")
    snapshot_path: str = Field(description="`vm/<id>/<RFC3339 time>`, to check a mapping is this scan's.")


class YaraAgentClaimOut(BaseModel):
    id: uuid.UUID = Field(description="Scan id.")
    backup_group_id: uuid.UUID = Field(description="The workload, for the agent's manifest file name.")
    target_node: str | None = Field(description="The node the scan must run on.")
    helper_name: str = Field(description="The helper VM's name.")
    helper_template_vmid: int = Field(description="The share helper template to clone.")
    pbs_host: str = Field(description="PBS host.")
    pbs_port: int = Field(description="PBS port.")
    pbs_datastore: str = Field(description="Datastore name.")
    pbs_namespace: str = Field(description="PBS namespace ('' = root).")
    snapshot_path: str = Field(description="`vm/<id>/<RFC3339 time>`.")
    snippet_storage: str = Field(description="PVE storage for the cloud-init snippet.")
    snippet_filename: str = Field(description="The snippet's file name.")
    user_data: str = Field(description="The helper's cloud-init user data.")
    ruleset_id: uuid.UUID = Field(description="The rule set to fetch (`GET /lab-agent/yara/rulesets/{id}`).")
    ruleset_sha256: str = Field(description="The rule set's identity, recorded in the manifest.")
    engine_sha256: str = Field(description="SHA-256 of the engine binary (`GET /lab-agent/yara/engine`).")
    helper_cores: int = Field(description="Cores for the helper (and scan threads).")
    helper_memory_mb: int = Field(description="Memory for the helper.")
    skip_larger_bytes: int = Field(description="Files larger than this are not scanned.")
    file_timeout_seconds: int = Field(description="Time limit per file.")
    max_scan_seconds: int = Field(description="Time limit for the whole scan.")
    full_rescan_days: int = Field(description="Ignore the manifest when the last full scan is older.")
    full_scan: bool = Field(description="Scan every file.")
    encryption_keyfile: str | None = Field(description="The backup's PBS encryption key file, if encrypted.")


class YaraAgentProgressRequest(BaseModel):
    helper_vmid: int | None = Field(default=None, ge=100, le=999999999, description="VMID about to be cloned.")
    mapped_device: dict | None = Field(default=None, description="A PBS mapping just made: `archive`, `device`.")
    data_device: dict | None = Field(default=None, description="A loop device just set up: `role`, `device`.")
    snippet_volume: str | None = Field(default=None, max_length=255, description="The snippet just written.")
    progress: dict | None = Field(default=None, description="The helper's progress file contents.")


class YaraAgentProgressOut(BaseModel):
    cancel: bool = Field(description="True: a user cancelled the scan; stop and report `cancelled`.")


class YaraAgentHit(BaseModel):
    path: str = Field(max_length=8000, description="Path relative to the share root.")
    namespace: str = Field(max_length=80, description="Rule namespace.")
    rule: str = Field(max_length=255, description="Rule identifier.")
    tags: list[str] = Field(default_factory=list, max_length=20, description="Rule tags.")
    description: str | None = Field(default=None, max_length=500, description="Rule description meta.")
    unchanged: bool = Field(default=False, description="Carried over from an earlier scan.")


class YaraAgentResultRequest(BaseModel):
    status: Literal["completed", "failed", "cancelled"] = Field(description="How the scan ended.")
    error: str | None = Field(default=None, max_length=8000, description="Why it failed.")
    cleaned_up: bool = Field(description="Whether everything the agent created is removed again.")
    incremental: bool | None = Field(default=None, description="Only changed files were read.")
    files_total: int | None = Field(default=None, ge=0, description="Regular files found.")
    files_scanned: int | None = Field(default=None, ge=0, description="Files scanned in this run.")
    files_unchanged: int | None = Field(default=None, ge=0, description="Files carried over unchanged.")
    files_too_large: int | None = Field(default=None, ge=0, description="Files over the size limit.")
    files_unscannable: int | None = Field(default=None, ge=0, description="Files with a line break in the name.")
    files_errors: int | None = Field(default=None, ge=0, description="Files or folders that could not be read.")
    bytes_scanned: int | None = Field(default=None, ge=0, description="Bytes scanned in this run.")
    time_limit_reached: bool | None = Field(default=None, description="The time limit cut the scan short.")
    volumes: list[dict] = Field(default_factory=list, max_length=256, description="The helper's volume report.")
    missing_disks: list[dict] = Field(default_factory=list, max_length=32, description="Disks the helper missed.")
    hits: list[YaraAgentHit] = Field(default_factory=list, max_length=5000, description="Every hit (capped).")
    hits_truncated: bool = Field(default=False, description="More hits existed than were sent.")
    error_samples: list[str] = Field(default_factory=list, max_length=20, description="Error lines.")


class YaraAgentTeardownRequest(BaseModel):
    status: Literal["done", "failed"] = Field(description="Whether everything recorded is gone now.")
    error: str | None = Field(default=None, max_length=8000, description="What is left and why.")


class ZabbixYaraOut(BaseModel):
    workloads_with_hits: int = Field(
        description="Workloads whose newest scanned backup has hits not accepted as false positives."
    )
    failed_scans_24h: int = Field(description="Scans that failed in the last 24 hours.")
    queued_scans: int = Field(description="Scans waiting for the lab agent.")
