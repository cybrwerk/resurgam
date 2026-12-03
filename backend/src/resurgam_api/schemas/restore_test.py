from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class RestoreTestPlanCreateRequest(BaseModel):
    application_group_id: UUID = Field(
        description="ID of the application group to test. Needs `restore_operator` for its customer (or "
        "`platform_admin`).",
    )
    pve_cluster_id: UUID = Field(
        description="ID of a lab-enabled PVE cluster (`is_lab_compute`) with a probe appliance template (400 "
        "`not_a_lab_cluster` / `lab_appliance_template_not_configured`).",
    )
    # Shared target node/storage for every member in this first pass --
    # required for a Simple-zone cluster (every member must land on the
    # same node anyway); an admin-configured cluster-spanning zone could
    # in principle place members independently, but that's not exposed
    # here yet (see `restore_test/execution.py`'s docstrings).
    target_node: str = Field(
        description="PVE node every member is restored and booted on, e.g. `pve1`.",
    )
    target_storage: str = Field(
        description="PVE storage the members' temporary disks go to, e.g. `local-lvm`.",
    )


class ProbeResultEntry(BaseModel):
    check_type: str = Field(
        description="Which check this result is for, e.g. `icmp` or `tcp_port` (see the member's `check_types`).",
    )
    status: Literal["pass", "fail"] = Field(
        description="`pass` or `fail`.",
    )
    detail: str | None = Field(
        default=None,
        description="Short evidence or error text, e.g. the open ports of an `nmap_scan`.",
    )
    checked_at: datetime = Field(
        description="When the check ran (ISO 8601 with time zone).",
    )


class RestoreTestPlanMemberOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(
        description="ID of this run member.",
    )
    application_group_member_id: UUID = Field(
        description="Application group member this entry tests.",
    )
    backup_snapshot_id: UUID = Field(
        description="Snapshot restored for this member.",
    )
    target_vmid: int = Field(
        description="VMID of the temporary lab VM.",
    )
    target_node: str = Field(
        description="PVE node it runs on.",
    )
    target_storage: str = Field(
        description="PVE storage used for it.",
    )
    upid: str | None = Field(
        description="PVE task ID, if a PVE task was involved.",
    )
    member_status: str = Field(
        description="`pending`, `queued`, `mounting`, `booting`, `probing`, `passed` or `failed`.",
    )
    probe_results: list[ProbeResultEntry] = Field(
        description="Result of each check (`check_type`, `status`, `detail`, `checked_at`).",
    )
    resolved_ip: str | None = Field(
        default=None,
        description="This member's real IP once resolved (static ApplicationGroupMember.expected_ip, "
        "or learned via the guest agent) -- null until Level 1 (guest_agent) succeeds and IP discovery runs.",
    )
    started_at: datetime | None = Field(
        description="When this member's restore started.",
    )
    completed_at: datetime | None = Field(
        description="When its checks finished.",
    )
    error: str | None = Field(
        description="Error text if the member failed.",
    )


class RestoreTestPlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(
        description="Lab run ID.",
    )
    created_at: datetime = Field(
        description="When the run was created.",
    )
    application_group_id: UUID = Field(
        description="Application group tested.",
    )
    customer_id: UUID | None = Field(
        description="Customer of that group.",
    )
    pve_cluster_id: UUID = Field(
        description="Lab cluster the run uses.",
    )
    vnet_name: str = Field(
        description="Name of the run's own isolated SDN VNet.",
    )
    appliance_vmid: int | None = Field(
        description="VMID of the run's probe appliance, once cloned.",
    )
    status: str = Field(
        description="`planned`, `provisioning_appliance`, `running`, `passed` (all members passed), `partial`, `failed`, "
        "`cleaning_up` or `completed` (cleaned up).",
    )
    created_by_user_id: UUID | None = Field(
        description="User who created the run; null for scheduled runs.",
    )
    requested_at: datetime | None = Field(
        description="When execution was requested.",
    )
    completed_at: datetime | None = Field(
        description="When the run finished.",
    )
    error: str | None = Field(
        description="Error text if the run failed.",
    )
    members: list[RestoreTestPlanMemberOut] = Field(
        description="Per-member state, in startup order.",
    )


class RestoreTestPlanExecuteOut(BaseModel):
    """`execute`'s response carries the plaintext appliance run token
    exactly once -- never persisted, never returned again by `GET`.
    """

    plan: RestoreTestPlanOut = Field(
        description="The run, now executing.",
    )
    appliance_run_token: str = Field(
        description="Bearer token the probe appliance uses for this run's callbacks. Returned only here, once; only a "
        "hash is stored.",
    )


class ProbeResultSubmission(BaseModel):
    """Body of the probe appliance's `POST /lab-runs/{id}/probe-results`
    callback -- authenticated by the per-run bearer token, not a user
    session (see `restore_test/execution.py`'s token hashing).
    """

    member_id: UUID = Field(
        description="ID of the lab run member (from `GET /lab-runs/{id}/probe-targets`) the results are for.",
    )
    results: list[ProbeResultEntry] = Field(
        min_length=1,
        description="One or more check results; merged into the member's existing results (a newer result for the same "
        "check replaces the older one).",
    )


class ProbeTargetOut(BaseModel):
    """One entry of `GET /lab-runs/{id}/probe-targets` -- the probe
    appliance's own job list. Only Level 2/3 (network-tier) check types
    are ever listed here; Level 1 (`guest_agent`) is always resolved
    backend-side via PVE's REST-proxied guest-agent channel, never by
    the appliance (see `restore_test/execution.py::NETWORK_TIER_CHECK_TYPES`).
    """

    member_id: UUID = Field(description="This Lab run member's own id -- echoed back on the results callback.")
    ip: str = Field(description="This member's resolved IP to probe.")
    check_types: list[str] = Field(
        description="Which network-tier checks (e.g. 'icmp', 'tcp_port') are still pending for this member."
    )


class ApplianceSnippetJobOut(BaseModel):
    """One entry of `GET /lab-agent/appliance-jobs` -- a plan whose probe
    appliance cloud-init snippet still needs writing to local disk (no
    PVE REST endpoint exists to upload a snippet file, confirmed live
    2026-09-21 -- `resurgam-lab-agent` writes it directly instead).
    """

    plan_id: UUID = Field(
        description="The Recovery Lab run this snippet belongs to -- echoed back on the write confirmation."
    )
    snippet_storage_id: str = Field(
        description="The PVE storage id (content type 'snippets') to resolve a local path under, e.g. via `pvesm path`."
    )
    filename: str = Field(description="The snippet's filename, unique per run.")
    content: str = Field(description="The cloud-init user-data YAML content to write verbatim.")
