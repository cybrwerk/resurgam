from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from resurgam_api.models.restore import (
    RestorePlanApprovalStatus,
    RestorePlanExecutionStatus,
    RestorePlanMethod,
    RestorePlanNetworkMode,
    RestorePlanVmidIntent,
)


class RestorePlanCreateRequest(BaseModel):
    """A guided restore of one VM/CT snapshot onto a PVE cluster. Creating
    the plan runs the pre-checks live against PVE; a failing check rejects
    it (400 `restore_plan_checks_failed`), nothing is restored yet."""

    backup_snapshot_id: UUID = Field(description="ID of the backup snapshot (VM or CT) to restore.")
    pve_cluster_id: UUID = Field(description="ID of the registered PVE cluster to restore onto (must be enabled).")
    target_node: str = Field(description="PVE node the guest is restored on, e.g. `pve1`.")
    target_storage: str = Field(
        description="PVE storage the guest's disks are written to, e.g. `local-lvm`. Checked to exist, be active "
        "and have space (check `storage_capacity`)."
    )
    vmid_intent: RestorePlanVmidIntent = Field(
        description="`new`: restore as a new guest; `target_vmid` must be free (PVE `--unique 1`, new MAC "
        "addresses). `existing`: overwrite the guest that already has `target_vmid` (PVE `--force 1`); it must "
        "exist. Instant Recovery accepts only `new`."
    )
    target_vmid: int = Field(description="VMID of the restored guest, e.g. `205`. See `vmid_intent`.")
    temp_name: str | None = Field(
        default=None,
        description="Name (VM) or hostname (CT) given to the restored guest. Default: "
        "`restore-<workload name>-<8 random hex chars>`. Checked for conflicts with existing guests.",
    )
    network_mode: RestorePlanNetworkMode = Field(
        description="What happens to the restored guest's NICs. `none`: every NIC stays but is unplugged "
        "(`link_down=1`). `isolated`: every NIC is moved to `network_bridge` (if given) and kept unplugged; "
        "without a bridge, like `none`. `original`: the network config from the backup is kept as-is (risk of "
        "duplicate IP/MAC in production -- needs `network_danger_acknowledged`). `custom`: the first NIC is moved "
        "to `network_bridge` and connected, all others are unplugged; the bridge is classified by the cluster's "
        "restore network rules."
    )
    network_bridge: str | None = Field(
        default=None,
        description="PVE bridge for `isolated`/`custom`, e.g. `vmbr9`. Required for `custom` "
        "(400 `network_bridge_required`); ignored for `none`/`original`.",
    )
    start_after_restore: bool = Field(
        default=False,
        description="Start the guest once RESURGAM has executed the restore and applied the network settings. "
        "Default: leave it stopped. In the generated manual command this only adds a hint line.",
    )
    network_danger_acknowledged: bool = Field(
        default=False,
        description="The operator confirms a risky network setup. Required when the `network_risk` check (or, "
        "for Instant Recovery, `original_vm`/`agent_node`) reports `warn` or `unknown`; without it the request "
        "fails with 400 `network_acknowledgment_required` and the checks in `details`.",
    )
    allow_identity_mismatch: bool = Field(
        default=False,
        description=(
            "Only with `vmid_intent=existing` and `method=full`. Overwrite the guest at `target_vmid` even though "
            "the backup belongs to another guest. Since PVE 9.3 every guest has a permanent `uid` that its backups "
            "carry, and PVE refuses a restore over a guest with a different `uid` unless this is set (the check "
            "`guest_identity` fails). The overwritten guest keeps its own `uid`. Not needed to restore a guest's "
            "own backup, nor for backups or guests from before PVE 9.3. Sent to PVE only on nodes running 9.3 or "
            "later; recorded in the audit log."
        ),
    )
    method: RestorePlanMethod = Field(
        default=RestorePlanMethod.FULL,
        description=(
            "`full` (default): PVE copies the whole backup to `target_storage`, then the guest exists. "
            "`instant` (VMs only, ADR 0030): the cluster's paired lab agent runs the VM straight from the "
            "backup within minutes; its disks are moved to `target_storage` later, while it runs "
            "(`POST /restore-plans/{id}/instant-recovery/move`). Needs Instant Recovery enabled on the "
            "cluster, `target_node` = the agent's node and a free `target_vmid`."
        ),
    )

    @model_validator(mode="after")
    def _bridge_required_for_custom_mode(self) -> "RestorePlanCreateRequest":
        if self.network_mode == RestorePlanNetworkMode.CUSTOM and not self.network_bridge:
            raise ValueError("network_bridge is required when network_mode is 'custom'")
        return self

    @model_validator(mode="after")
    def _identity_mismatch_only_when_overwriting(self) -> "RestorePlanCreateRequest":
        if self.allow_identity_mismatch and (
            self.vmid_intent != RestorePlanVmidIntent.EXISTING or self.method != RestorePlanMethod.FULL
        ):
            raise ValueError(
                "allow_identity_mismatch applies only to a full restore over an existing VMID "
                "(vmid_intent=existing, method=full)"
            )
        return self


class RestorePlanCheckEntry(BaseModel):
    check: str = Field(
        description="Check name, e.g. `vmid`, `storage_capacity`, `pbs_storage_visibility`, `name_conflict`, "
        "`network_risk`, `guest_identity`.",
    )
    status: str = Field(
        description="`pass`, `warn`, `fail` or `unknown`.",
    )
    message: str = Field(
        description="Human-readable result.",
    )


class RestorePlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(
        description="Restore plan ID.",
    )
    backup_snapshot_id: UUID = Field(
        description="Snapshot being restored.",
    )
    backup_group_id: UUID = Field(
        description="Backup group of that snapshot.",
    )
    customer_id: UUID | None = Field(
        description="Customer of the backup group when the plan was created; null if it had none.",
    )
    pve_cluster_id: UUID = Field(
        description="Target PVE cluster.",
    )
    target_node: str = Field(
        description="Target PVE node.",
    )
    target_storage: str = Field(
        description="Target PVE storage.",
    )
    vmid_intent: RestorePlanVmidIntent = Field(
        description="`new` (free VMID) or `existing` (overwrite the guest with `target_vmid`).",
    )
    target_vmid: int = Field(
        description="VMID of the restored guest.",
    )
    temp_name: str = Field(
        description="Name/hostname given to the restored guest.",
    )
    network_mode: RestorePlanNetworkMode = Field(
        description="`none`, `isolated`, `original` or `custom` (see the create request).",
    )
    network_bridge: str | None = Field(
        description="Bridge for `isolated`/`custom`.",
    )
    start_after_restore: bool = Field(
        description="Whether the guest is started after the restore.",
    )
    network_danger_acknowledged: bool = Field(
        description="Whether the operator acknowledged a risky network setup.",
    )
    allow_identity_mismatch: bool = Field(
        description="The plan overwrites the guest at `target_vmid` even if the backup belongs to another guest "
        "(PVE 9.3 `allow-identity-mismatch`, see the create request)."
    )
    checks_result: list[RestorePlanCheckEntry] = Field(
        description="Results of the pre-checks run at creation (or the last re-check).",
    )
    checks_performed_at: datetime = Field(
        description="When the checks last ran.",
    )
    generated_command: str = Field(
        description="Shell commands to run the same restore by hand on a PVE node (full restore), or a plain description "
        "(Instant Recovery). Never executed by itself.",
    )
    created_by_user_id: UUID | None = Field(
        description="User who created the plan.",
    )
    created_at: datetime = Field(
        description="When the plan was created.",
    )

    # EPIC 9: execution + four-eyes approval state, all None until acted on.
    execution_status: RestorePlanExecutionStatus | None = Field(
        default=None,
        description="Where execution stands; null = never executed. Full restore: `restore_requested` -> "
        "`restore_running` -> `finalizing` -> `completed` (or `restore_failed`/`finalize_failed`). Instant "
        "Recovery: `queued` -> `mapping` -> `starting` -> `running_from_backup` -> `moving_disks` -> "
        "`finishing` -> `completed`, or `discarding` -> `discarded`, or `failed`.",
    )
    upid: str | None = Field(
        default=None,
        description="PVE task ID (UPID) of the restore task, once started.",
    )
    executed_at: datetime | None = Field(
        default=None,
        description="When execution was started.",
    )
    execution_started_by_user_id: UUID | None = Field(
        default=None,
        description="User who started execution.",
    )
    execution_exit_status: str | None = Field(
        default=None,
        description="PVE task exit status, e.g. `OK`, once the task ended.",
    )
    execution_completed_at: datetime | None = Field(
        default=None,
        description="When execution finished (successfully or not).",
    )
    execution_error: str | None = Field(
        default=None,
        description="Error text if execution failed.",
    )
    execution_last_confirmed_at: datetime | None = Field(
        default=None,
        description="Last time PVE confirmed the task state; a long gap means PVE could not be reached.",
    )
    approval_status: RestorePlanApprovalStatus | None = Field(
        default=None,
        description="Four-eyes state: `pending`, `approved` or `rejected`; null = the cluster does not require approval.",
    )
    approved_by_user_id: UUID | None = Field(
        default=None,
        description="User who approved or rejected the plan.",
    )
    approved_at: datetime | None = Field(
        default=None,
        description="When the plan was approved or rejected.",
    )
    approval_notes: str | None = Field(
        default=None,
        description="Reason given when rejecting.",
    )

    method: RestorePlanMethod = Field(
        default=RestorePlanMethod.FULL, description="`full` (copy, then start) or `instant` (run from the backup)."
    )
    instant_recovery: "InstantRecoveryStateOut | None" = Field(
        default=None, description="Instant Recovery state; only set when `method` is `instant`."
    )

    @model_validator(mode="before")
    @classmethod
    def _attach_instant_recovery(cls, data):
        from resurgam_api.models.restore import RestorePlan

        if isinstance(data, RestorePlan) and data.method == RestorePlanMethod.INSTANT.value:
            state = InstantRecoveryStateOut.from_plan(data)
            fields = {name: getattr(data, name) for name in cls.model_fields if name != "instant_recovery"}
            return {**fields, "instant_recovery": state}
        return data


class InstantRecoveryOriginalVmOut(BaseModel):
    status: str = Field(
        description=(
            "State of the backed-up VM when the plan was created: `running`, `stopped`, `absent` (no VM with "
            "this VMID on any checked cluster) or `unknown` (a cluster could not be reached)."
        )
    )
    cluster_name: str | None = Field(default=None, description="Cluster where the original VM was found.")
    node: str | None = Field(default=None, description="Node where the original VM was found.")
    unreachable_clusters: list[str] = Field(
        default_factory=list, description="Clusters that could not be asked (their state is unknown)."
    )


class InstantRecoveryMoveDiskOut(BaseModel):
    slot: str = Field(description="Disk slot of the VM, e.g. `scsi0`.")
    status: str = Field(description="`pending`, `running`, `done` or `failed`.")
    upid: str | None = Field(default=None, description="PVE task ID of this disk's move, once started.")
    error: str | None = Field(default=None, description="Why the move failed (PVE task exit status).")
    percent: float | None = Field(
        default=None,
        description="How much of this disk is copied, 0-100, from PVE's move task log; empty until PVE reports it.",
    )


class InstantRecoveryStateOut(BaseModel):
    """What RESURGAM knows about a VM running from its backup (ADR 0030)."""

    original_vm: InstantRecoveryOriginalVmOut | None = Field(
        default=None, description="The original VM's state at plan creation (network and MAC decisions)."
    )
    keep_mac: bool = Field(
        description="Whether the VM keeps the backup's MAC addresses (only when the original VM is not running)."
    )
    disks: list[str] = Field(
        default_factory=list, description="Disk slots running from the backup through a qcow2 overlay."
    )
    imported_volumes: list[str] = Field(
        default_factory=list, description="EFI vars / TPM state volumes imported to the target storage before start."
    )
    skipped_devices: list[str] = Field(
        default_factory=list,
        description="Devices of the original VM left out: disks not in the backup (`backup=0`), passthrough devices.",
    )
    running_since: datetime | None = Field(default=None, description="When the VM started running from the backup.")
    last_heartbeat_at: datetime | None = Field(
        default=None,
        description="Last report from the lab agent while the VM runs from the backup (about every minute).",
    )
    overlay_bytes: int | None = Field(
        default=None, description="Bytes the VM has written since the start (space its overlays occupy)."
    )
    overlay_storage_total_bytes: int | None = Field(default=None, description="Size of the agent's overlay storage.")
    overlay_storage_free_bytes: int | None = Field(
        default=None, description="Free space on the agent's overlay storage."
    )
    interrupted_since: datetime | None = Field(
        default=None,
        description="Since when the backup can't be read; the VM is paused at its next disk access. Null = all fine.",
    )
    interruption_kind: Literal["backup_unreachable", "disk_error"] | None = Field(
        default=None,
        description=(
            "`backup_unreachable`: PBS or the network to it is gone; the agent keeps trying and continues the VM by "
            "itself. `disk_error`: the VM is paused although the backup is readable (overlay storage full, damaged "
            "backup); an operator has to act."
        ),
    )
    interruption_error: str | None = Field(
        default=None, description="Why the VM is paused, or why the last attempt to continue it failed."
    )
    interruption_count: int = Field(default=0, description="How often this VM was interrupted since its start.")
    move_disks: list[InstantRecoveryMoveDiskOut] = Field(
        default_factory=list, description="Per-disk progress of Move to storage (one disk after another)."
    )
    move_bwlimit_kib: int | None = Field(default=None, description="Bandwidth limit of the move in KiB/s, if set.")
    last_error: str | None = Field(default=None, description="Last error of the agent (start, finish or discard).")
    ended_at: datetime | None = Field(
        default=None, description="When the plan reached `completed`, `discarded` or `failed`."
    )

    @classmethod
    def from_plan(cls, plan) -> "InstantRecoveryStateOut":
        return cls(
            original_vm=InstantRecoveryOriginalVmOut.model_validate(plan.ir_original_vm)
            if plan.ir_original_vm
            else None,
            keep_mac=plan.ir_keep_mac,
            disks=[str(v.get("slot")) for v in plan.ir_overlay_volumes or []],
            imported_volumes=[str(v.get("slot")) for v in plan.ir_imported_volumes or []],
            skipped_devices=list(plan.ir_skipped_disks or []),
            running_since=plan.ir_running_since,
            last_heartbeat_at=plan.ir_last_heartbeat_at,
            overlay_bytes=plan.ir_overlay_bytes,
            overlay_storage_total_bytes=plan.ir_storage_total_bytes,
            overlay_storage_free_bytes=plan.ir_storage_free_bytes,
            interrupted_since=plan.ir_interrupted_since,
            interruption_kind=plan.ir_interruption_kind,
            interruption_error=plan.ir_interruption_error,
            interruption_count=plan.ir_interruption_count,
            move_disks=[InstantRecoveryMoveDiskOut.model_validate(d) for d in plan.ir_move_disks or []],
            move_bwlimit_kib=plan.ir_move_bwlimit_kib,
            last_error=plan.ir_last_error,
            ended_at=plan.ir_ended_at,
        )


class InstantRecoveryMoveRequest(BaseModel):
    bwlimit_kib: int | None = Field(
        default=None,
        ge=1,
        le=10_000_000,
        description=(
            "Optional bandwidth limit for the disk moves in KiB/s (PVE `move_disk` `bwlimit`). Empty = the "
            "cluster's default migration limit."
        ),
    )


class InstantRecoveryDiscardRequest(BaseModel):
    confirm: bool = Field(
        description=(
            "Must be true. Discard stops and deletes the VM; everything written since it started from the "
            "backup is lost. The backup itself was never written to."
        )
    )


class RestorePlanRejectRequest(BaseModel):
    reason: str = Field(
        description="Why the plan is rejected; stored on the plan as `approval_notes` and in the audit log."
    )


RestorePlanOut.model_rebuild()
