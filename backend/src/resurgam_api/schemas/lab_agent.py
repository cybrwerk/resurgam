from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class LabAgentTokenOut(BaseModel):
    """`POST /pve-clusters/{id}/lab-agent-token`'s response -- the
    plaintext token is shown exactly once, at generation time; only its
    hash is ever persisted (`PveCluster.lab_agent_token_hash`).
    """

    token: str = Field(
        description="The new lab-agent bearer token. Shown only once; only a hash is stored.",
    )


class LabAgentJobOut(BaseModel):
    """One `RestoreTestPlanMember` ready for `resurgam-lab-agent` to pick
    up. Carries the PBS coordinates to map (host/port/datastore/
    namespace/snapshot), not the standing PBS credential itself -- the
    agent uses its own locally-configured PBS API token (ADR 0019: that
    standing credential is never distributed over this API, matching
    `restore-worker`'s own local-config precedent), and RESURGAM doesn't
    hardcode an archive/disk name here either -- a VM can have several
    disks, and the agent has full PBS access to enumerate a snapshot's
    real contents itself rather than trusting a guess made without ever
    having looked at the archive.

    `encryption_keyfile` is a deliberate, narrow exception to the
    "no secrets over this API" principle above (docs/adr/0022): a PBS
    backup-encryption key is job-scoped and ephemeral (used once, for
    one snapshot, then discarded), not a broad standing credential like
    the token -- and unlike the token, per-host static config can't
    cleanly support multiple datastores/keys on one cluster. Populated
    only when the snapshot's own `Datastore` has one configured.
    """

    member_id: UUID = Field(description="Lab run member ID; claim it with `POST /lab-agent/jobs/{member_id}/claim`.")
    pbs_host: str = Field(description="Host name or IP of the PBS instance holding the snapshot.")
    pbs_port: int = Field(description="API port of that PBS instance, usually `8007`.")
    pbs_datastore: str = Field(description="PBS datastore name.")
    pbs_namespace: str = Field(description="PBS namespace of the backup group; empty = root.")
    backup_type: str = Field(description="`vm`, `ct` or `host`.")
    backup_id: str = Field(description="PBS backup ID, usually the source VMID, e.g. `105`.")
    snapshot_time: datetime = Field(description="Backup time of the snapshot to map.")
    target_vmid: int = Field(description="VMID to create the lab VM under.")
    target_node: str = Field(description="PVE node to create the lab VM on.")
    target_storage: str = Field(description="PVE storage for the lab VM's own volumes.")
    vnet_name: str = Field(description="Isolated SDN VNet created for this lab run; the VM's NICs go there.")
    pool: str = Field(description="PVE pool the lab VM joins, always `resurgam-lab`.")
    encryption_keyfile: str | None = Field(
        default=None,
        description="Content of the PBS keyfile the snapshot is encrypted with; null for an unencrypted backup or "
        "when RESURGAM does not hold that key (the job then fails at map time).",
    )


class LabAgentStatusUpdate(BaseModel):
    status: Literal["booted", "failed"] = Field(
        description="`booted`: the member's VM was mapped, attached and started -- it moves on to probing. `failed`: it "
        "could not be started; see `error`.",
    )
    error: str | None = Field(
        default=None,
        description="What went wrong, for `failed`. Shown on the lab run.",
    )


class LabAgentFileIndexJobOut(BaseModel):
    """One `FileIndexJob` (ADR 0021) ready for `resurgam-lab-agent` to
    process -- covers both opt-in guest-exec methods, the agent branches
    on `file_index_method`. `guest_exec_ephemeral`-only fields (the PBS
    map/boot coordinates and `target_storage`) are null for
    `guest_exec_live`, whose target is already a running VM the agent
    reaches directly via `qm guest exec` -- no boot needed.
    """

    id: UUID = Field(description="File index job ID; claim it with `POST /lab-agent/file-index-jobs/{job_id}/claim`.")
    file_index_method: Literal["guest_exec_live", "guest_exec_ephemeral"] = Field(
        description="`guest_exec_live`: index the running production VM via the guest agent. "
        "`guest_exec_ephemeral`: map the snapshot, boot it as a throwaway VM, index it, destroy it."
    )
    target_vmid: int = Field(
        description="Live: the production VM's own VMID. Ephemeral: the free VMID allocated for the throwaway VM."
    )
    target_node: str = Field(description="PVE node the target VM runs on, or is to be created on.")
    since: datetime | None = Field(
        default=None,
        description="Always null in this listing; the real cutoff is returned by the claim call.",
    )
    # A real gap found live (2026-09-24): the guest-side enumeration
    # command had no awareness of the group's own exclude patterns at
    # all -- it walked (and transferred back) the *entire* drive,
    # including paths already excluded by default for exactly this
    # reason (`Windows/WinSxS` etc., ADR 0016) -- confirmed live to
    # produce a 95MB listing and a guest_exec call that ran 9+ minutes
    # unattended against a real production VM before being killed.
    # Sent here so the agent can prune excluded subtrees during
    # enumeration itself, not just filter the results after a full,
    # unfiltered walk and transfer.
    exclude_patterns: list[str] = Field(
        default_factory=list,
        description="The backup group's exclude patterns (Python regexes, case-insensitive, searched in the path); "
        "skip matching subtrees while walking.",
    )

    # guest_exec_ephemeral only -- same PBS coordinates as LabAgentJobOut,
    # for the agent's map+boot machinery (Recovery Lab, ADR 0019/0020).
    target_storage: str | None = Field(
        default=None,
        description="Ephemeral only: PVE storage for the throwaway VM, from the customer's File Index settings; "
        "null for live, or when the customer has no such setting.",
    )
    pbs_host: str | None = Field(default=None, description="Ephemeral only: PBS host name or IP; null for live.")
    pbs_port: int | None = Field(default=None, description="Ephemeral only: PBS API port; null for live.")
    pbs_datastore: str | None = Field(default=None, description="Ephemeral only: PBS datastore name; null for live.")
    pbs_namespace: str | None = Field(
        default=None, description="Ephemeral only: PBS namespace (empty = root); null for live."
    )
    backup_type: str | None = Field(default=None, description="Ephemeral only: `vm`, `ct` or `host`; null for live.")
    backup_id: str | None = Field(default=None, description="Ephemeral only: PBS backup ID; null for live.")
    snapshot_time: datetime | None = Field(
        default=None, description="Ephemeral only: backup time of the snapshot to boot; null for live."
    )
    pool: str | None = Field(
        default=None, description="Ephemeral only: PVE pool for the throwaway VM, always `resurgam-lab`; null for live."
    )
    # See `LabAgentJobOut.encryption_keyfile`'s docstring for why this is
    # pushed per-job rather than left to local agent config -- applies to
    # both methods here (guest_exec_live needs it to read the already-
    # running VM's own backup; guest_exec_ephemeral needs it before it
    # can even map the snapshot to boot from).
    encryption_keyfile: str | None = Field(
        default=None,
        description="Ephemeral only: content of the PBS keyfile the snapshot is encrypted with; null for an "
        "unencrypted backup, for a key RESURGAM does not hold, and always for live.",
    )


class LabAgentFileIndexEntryIn(BaseModel):
    path: str = Field(
        description="Full path of the entry inside the guest with forward slashes, e.g. `/etc/hosts` or "
        "`C:/Users/alice/report.docx`.",
    )
    filename: str = Field(
        description="Last path component, e.g. `report.docx`.",
    )
    type: Literal["file", "directory", "symlink", "other"] = Field(
        description="`file`, `directory`, `symlink` or `other`.",
    )
    size_bytes: int | None = Field(
        default=None,
        description="Size in bytes (files only; null otherwise).",
    )
    mtime: datetime | None = Field(
        default=None,
        description="Last modification time, if known.",
    )


class LabAgentFileIndexEntriesRequest(BaseModel):
    entries: list[LabAgentFileIndexEntryIn] = Field(
        description="A batch of index entries for this job; may be sent in several calls. Entries matching the group's "
        "exclude patterns are dropped.",
    )


class LabAgentFileIndexStatusUpdate(BaseModel):
    status: Literal["completed", "failed"] = Field(
        description="`completed`: all entries were submitted (an incremental run also carries over the unchanged entries "
        "of the previous index). `failed`: the run failed; see `error`.",
    )
    error: str | None = Field(
        default=None,
        description="What went wrong, for `failed`. Stored as the job's error message.",
    )


class LabAgentFileIndexClaimOut(BaseModel):
    since: datetime | None = Field(
        description="Cutoff for the enumeration command's -newermt/LastWriteTime filter -- null means "
        "walk everything (this group's first guest-exec run, or a periodic full reconciliation)."
    )
    is_full_reindex: bool = Field(
        description="Whether this run must walk everything and replace the previous index (true for the first run and "
        "every `full_reindex_every_n_runs`-th run).",
    )


class LabAgentBackupCompletedRequest(BaseModel):
    """Relayed by the agent from its local trigger-file poll loop
    (ADR 0021 §4) -- the hookscript itself just drops `{vmid, node, at}`
    as a file; `node` comes from the OS `hostname` command run on the
    PVE node itself (a vzdump hook runs on the node, not in the guest).
    A real bug found live: `$HOSTNAME` in vzdump's own hook environment
    is the *guest's* name (matches `--notes-template '{{guestname}}'`),
    not the physical node -- an earlier version trusted that env var and
    every real trigger carried the wrong value, which this endpoint then
    (wrongly) treated as a PVE node to route `guest_exec_target_node` to.
    """

    vmid: int = Field(
        description="VMID of the guest whose backup just finished.",
    )
    node: str = Field(
        description="PVE node the backup ran on (the node's own host name, e.g. `pve1`); the live index job runs there.",
    )
    at: datetime = Field(
        description="When the hookscript fired (ISO 8601, the node's clock at `backup-end`). The job is booked "
        "against the newest snapshot of the group that is not newer than this (5 minutes clock skew tolerated), "
        "so a trigger relayed late does not pick a later backup.",
    )
