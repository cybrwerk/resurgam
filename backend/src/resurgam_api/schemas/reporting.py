from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class FrameworkControlRef(BaseModel):
    framework: str = Field(description="Standard the control belongs to: `ISO27001:2022`, `SOC2` or `ISO9001:2015`.")
    control: str = Field(description="Control number within that standard, e.g. `A.8.13` or `CC7.2`.")
    title: str = Field(description="Short title of the control, e.g. `Information backup`.")


class BackupHistoryEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    backup_group_id: UUID = Field(description="The workload (backup group) this snapshot belongs to.")
    workload_label: str = Field(
        description="Human-readable workload name: the resolved name plus the backup ID, e.g. `web-01 (104)`, or "
        "just the backup ID when no name is known."
    )
    backup_type: str = Field(description="`vm`, `ct` or `host`.")
    namespace: str = Field(description="PBS namespace of the backup group; empty = root.")
    snapshot_time: datetime = Field(description="Time of the snapshot (PBS backup time).")
    size_bytes: int | None = Field(description="Snapshot size in bytes as reported by PBS; null if PBS gave none.")
    verify_status: str = Field(
        description="Verify state of this snapshot: `ok`, `failed`, `none` (not verified) or `unknown`."
    )


class PolicyAdherenceEntryOut(BaseModel):
    backup_group_id: UUID = Field(description="The workload (backup group) this entry reports on.")
    workload_label: str = Field(description="Human-readable workload name, e.g. `web-01 (104)`.")
    policy_name: str | None = Field(description="Name of the assigned protection policy; null = no policy assigned.")
    status: str = Field(
        description="Protection status right now (not for the report period): `ok`, `warning`, `critical`, or "
        "`unknown` (no policy assigned)."
    )
    last_backup_at: datetime | None = Field(description="Time of the newest snapshot; null if there is none.")
    last_verify_status: str = Field(
        description="Verify state of the newest snapshot: `ok`, `failed`, `none` (not verified) or `unknown`."
    )


class VerificationSummaryOut(BaseModel):
    ok: int = Field(description="Snapshots in the period whose verification passed.")
    failed: int = Field(description="Snapshots in the period whose verification failed.")
    none: int = Field(description="Snapshots in the period that were never verified.")
    unknown: int = Field(description="Snapshots in the period with any other verify state.")


class VerificationResultsOut(BaseModel):
    summary: VerificationSummaryOut = Field(description="Snapshot counts per verify state.")
    entries: list[BackupHistoryEntryOut] = Field(
        description="The same snapshot rows as `backup_history`, for filtering by `verify_status`."
    )


class FailedJobEntryOut(BaseModel):
    source: Literal["file_index_job", "file_restore_job", "pbs_task"] = Field(
        description="Which internal job type this failure came from."
    )
    id: UUID = Field(description="The underlying job/task's own id.")
    label: str = Field(
        description="Human-readable description of the failed job, e.g. 'File index (manual)' or 'PBS task (verify)'."
    )
    status: str = Field(description="The job/task's terminal status, e.g. 'failed', 'expired', 'cancelled', 'error'.")
    occurred_at: datetime = Field(description="When the job/task ended, or was created if it never completed.")
    error_message: str | None = Field(
        default=None,
        description="Error detail, when the source job records one. PBS tasks never set this (PBS's task log isn't parsed here).",
    )


class AuditTrailEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(description="Audit event ID.")
    occurred_at: datetime = Field(description="When the action happened.")
    actor_user_id: UUID | None = Field(
        description="User who performed the action; null for system actions or when that user was deleted since."
    )
    action: str = Field(description="Action key, e.g. `restore_plan_created` or `file_index_job_failed`.")
    target_type: str | None = Field(description="Kind of object the action was on, e.g. `restore_plan`; may be null.")
    target_id: str | None = Field(description="ID of that object, as text; may be null.")


class PbsInstanceAttestationOut(BaseModel):
    pbs_instance_id: UUID = Field(description="PBS instance holding at least one of the customer's datastores.")
    display_name: str = Field(description="Display name of the PBS instance.")
    tls_trust_mode: str = Field(
        description="How RESURGAM trusts the instance's TLS certificate: `ca` (CA-signed) or `fingerprint` (pinned "
        "SHA-256 fingerprint)."
    )
    tls_fingerprint_masked: str | None = Field(
        description="Pinned certificate fingerprint shortened to its first and last 12 hex digits "
        "(`aabbccddeeff...112233445566`); null if no fingerprint is stored."
    )


class WorkloadEncryptionOut(BaseModel):
    backup_group_id: UUID = Field(description="The workload (backup group).")
    workload_label: str = Field(description="Human-readable identifier for the workload, e.g. 'web-01 (104)'.")
    crypt_mode: str | None = Field(
        description="Client-side encryption of the workload's newest backup as PBS reports it: `encrypt` "
        "(encrypted with a key only the client holds), `sign-only` (signed, not encrypted), `none`, `mixed` "
        "(archives differ), or null when unknown (no backup, or not synced yet)."
    )
    key_fingerprint_masked: str | None = Field(
        description="Fingerprint of the key that newest backup is encrypted with, shortened to its first and last "
        "12 hex digits; null when not encrypted."
    )
    key_in_key_store: bool | None = Field(
        description="Whether RESURGAM's key store holds that key (needed to restore or index the backup through "
        "RESURGAM, ADR 0031); null when the backup is not encrypted."
    )


class DatastoreCapacityOut(BaseModel):
    """Datastore-level only: a datastore may hold other tenants' backups too,
    so the report shows percentages and the forecast, never byte amounts."""

    datastore_id: UUID = Field(description="Datastore holding at least one of the customer's workloads.")
    datastore_name: str = Field(description="Datastore name on its PBS.")
    pbs_instance_name: str = Field(description="Display name of the PBS instance the datastore is on.")
    used_percent: float | None = Field(
        description="How full the datastore is, in percent of its total size; null without a usage measurement."
    )
    forecast_status: str = Field(
        description="`growing` (a date is forecast), `not_growing` (net growth <= 0 over the last 30 days), "
        "`insufficient_history` (fewer than 7 days of measurements), `not_applicable` (S3 datastore, a bucket "
        "has no fixed size) or `no_data` (never measured)."
    )
    days_until_full: float | None = Field(
        description="Days until the datastore is full at the net growth of the last 30 days; null unless "
        "`forecast_status` is `growing`."
    )
    full_at: datetime | None = Field(description="The forecast date it is full; null unless `growing`.")


class EncryptionAttestationOut(BaseModel):
    instances: list[PbsInstanceAttestationOut] = Field(
        description="Transport-encryption (TLS) evidence for every PBS instance holding the customer's backups."
    )
    workloads: list[WorkloadEncryptionOut] = Field(
        default_factory=list,
        description="Client-side (at-rest) encryption of each workload's newest backup, sorted by workload.",
    )
    encrypted_workloads: int = Field(
        default=0, description="Workloads whose newest backup is encrypted (`crypt_mode` `encrypt`)."
    )
    unencrypted_workloads: int = Field(
        default=0, description="Workloads whose newest backup is not encrypted (`none` or `sign-only`)."
    )
    unknown_workloads: int = Field(
        default=0,
        description="Workloads without a backup, with mixed archives, or not synced since encryption tracking.",
    )
    keys_missing: int = Field(
        default=0, description="Encrypted workloads whose key RESURGAM's key store does not hold."
    )


class RestoreTestEvidenceEntryOut(BaseModel):
    """One Application Group member's outcome within one Recovery Lab run
    (ADR 0019) that fell inside the report's date range.
    """

    application_group_name: str = Field(description="Name of the Application Group this Recovery Lab run tested.")
    backup_group_id: UUID = Field(
        description="The specific workload (VM/CT) within the group that this entry reports on."
    )
    workload_label: str = Field(description="Human-readable identifier for the workload, e.g. 'web-01 (104)'.")
    run_status: str = Field(
        description="Aggregate status of the whole Recovery Lab run this member belongs to (RestoreTestPlan values: planned, running, passed, partial, failed, cleaning_up, completed)."
    )
    member_status: str = Field(
        description="This specific member's own outcome within the run (RestoreTestPlanMember values: pending, queued, mounting, booting, probing, passed, failed, ...)."
    )
    tested_at: datetime | None = Field(
        description="When this run completed, or was requested if not yet complete. Null if neither has happened yet."
    )


class AccessControlEntryOut(BaseModel):
    """One role assignment that grants some user access to this
    customer's data -- either scoped directly to this customer, or a
    platform-wide (global) assignment that applies to every customer.
    """

    user_display_name: str = Field(description="Display name of the user holding this role assignment.")
    role: str = Field(
        description="Role key granted (e.g. platform_admin, customer_admin, restore_operator, viewer, backup_operator, auditor)."
    )
    scope: Literal["customer", "global"] = Field(
        description="Whether this assignment is scoped to this customer specifically, or a global assignment that also happens to cover it."
    )
    granted_at: datetime = Field(description="When this role assignment was created.")


class PbsDatastoreAccessEntryOut(BaseModel):
    """One PBS-*native* ACL grant that applies to a datastore backing
    this customer's data -- access granted directly in PBS, entirely
    outside RESURGAM's own role assignments (`AccessControlEntryOut`
    above). Raised directly by the user: a report showing only
    RESURGAM's own roles while a PBS user holds real, direct `Admin` on
    the underlying datastore is misleading, not merely incomplete.
    Synced from PBS (`PbsAclEntry`), not fetched live at report time.
    """

    datastore_name: str = Field(description="Which of this customer's datastores this grant applies to.")
    path: str = Field(
        description="The PBS ACL path the grant is set at, e.g. '/', '/datastore/<name>', or a namespace beneath it."
    )
    role: str = Field(
        description="PBS's own role name (e.g. Admin, DatastoreAudit, DatastoreBackup) -- not a RESURGAM RoleKey."
    )
    subject: str = Field(
        description="The PBS user/token/group id this grant applies to, e.g. 'tenant-a@pbs' or 'root@pam!token-name'."
    )
    subject_type: str = Field(
        description="What kind of PBS principal `subject` identifies -- PBS's own value (e.g. 'user'), not a fixed vocabulary confirmed exhaustively."
    )


class ManagementSummaryOut(BaseModel):
    """A glance-level compliance summary for the report's date range.
    Traffic-light rule (see `compute_management_summary` for the exact
    logic): RED if any policy is critical, any restore test failed, or
    there's an unresolved failed job; AMBER if any policy is a warning,
    any verification failed, or no restore test ran despite the customer
    having at least one Application Group; GREEN otherwise.
    """

    traffic_light: Literal["green", "amber", "red"] = Field(
        description="Green = nothing to do. Amber = pay attention, fix it. Red = not okay, handle immediately."
    )
    backup_success_rate: float = Field(
        description="Fraction (0.0-1.0) of this period's snapshots whose verify_status was not 'failed'. 0.0 if there were no snapshots."
    )
    verification_pass_rate: float = Field(
        description="Fraction (0.0-1.0) of verified snapshots (ok+failed) that passed verification. 0.0 if none were verified either way."
    )
    restore_test_pass_rate: float | None = Field(
        description="Fraction (0.0-1.0) of this period's Recovery Lab member runs that passed. Null (not 0.0) when zero restore tests ran -- an empty set has no rate, and 0.0 would misreport it as 'ran and all failed'."
    )
    policy_adherence_rate: float = Field(
        description="Fraction (0.0-1.0) of protected workloads whose protection-policy status was 'ok'."
    )
    unresolved_failed_jobs: int = Field(
        description="Count of distinct failed job/task identities in this period that this report has no evidence were later fixed."
    )
    four_eyes_approval_rate: float | None = Field(
        description="Fraction (0.0-1.0) of restore plans requiring four-eyes approval that were approved (vs. rejected) in this period. Null if none required approval."
    )
    period_timeline_svg: str = Field(
        description=(
            "Raw <svg>...</svg> markup visualizing backup/verify/restore-test outcomes across the report period, "
            "server-rendered from the same aggregates as the rest of this summary. Safe to render unescaped -- it "
            "is built entirely server-side from numeric aggregates, never from customer-editable input."
        )
    )
    kpi_bars_svg: str = Field(
        description=(
            "Raw <svg>...</svg> markup: a horizontal bar chart of backup_success_rate/verification_pass_rate/"
            "restore_test_pass_rate/policy_adherence_rate, color-coded green/amber/red by value. Same safety "
            "note as period_timeline_svg -- built entirely from these same numeric fields, safe to render unescaped."
        )
    )


class ProtectionLevelWorkloadOut(BaseModel):
    workload_label: str = Field(description="Human-readable identifier for the workload, e.g. 'web-01 (104)'.")
    tier: Literal["backup_only", "backup_verified", "backup_verified_restore_tested", "backup_verified_lab_tested"] = (
        Field(
            description="This workload's own protection tier for the period, escalating: backed up -> also verified -> also restore-tested via a guided RestorePlan -> also passed a Recovery Lab run."
        )
    )


class ProtectionLevelOut(BaseModel):
    """Customer-level Protection Scope & Level, derived from the
    per-workload breakdown in `workloads`.
    """

    tier: Literal["backup_only", "backup_verified", "backup_verified_restore_tested", "backup_verified_lab_tested"] = (
        Field(
            description=(
                "The MINIMUM tier across every workload in `workloads` -- an honest floor, not an average or "
                "best-case. A customer with 10 well-tested workloads and 1 backup-only workload is 'backup_only' "
                "overall, not 'mostly lab-tested'. Defaults to 'backup_only' if `workloads` is empty."
            )
        )
    )
    label: str = Field(description="Human-readable label for `tier` (e.g. 'Backup, Verified, Lab-Tested Restore').")
    workloads: list[ProtectionLevelWorkloadOut] = Field(
        description="Per-workload breakdown. Workloads with zero snapshots in the period are omitted -- there's no tier to assign them."
    )
    tier_distribution_svg: str = Field(
        description=(
            "Raw <svg>...</svg> markup: a single stacked bar showing how many workloads sit at each tier, "
            "worst tier first. Built entirely from `workloads`, safe to render unescaped."
        )
    )


class OffsiteStatusEntryOut(BaseModel):
    backup_group_id: UUID = Field(description="The workload (VM/CT) this offsite-status entry reports on.")
    workload_label: str = Field(description="Human-readable identifier for the workload, e.g. 'web-01 (104)'.")
    has_offsite_copy: bool = Field(
        description="Whether an offsite copy of this workload's backups exists (on another PBS, or on a datastore "
        "with role 'offsite'), whether current or behind -- see `status` and `lag_hours`."
    )
    offsite_method: Literal["datastore_role", "sync_job", "s3_datastore", "exception", "none"] = Field(
        description="How the offsite copy is achieved: a PBS sync job copies it ('sync_job'), the backup itself is "
        "stored on an S3-backed datastore that counts as offsite ('s3_datastore', ADR 0033), an operator accepted "
        "the gap with a reason ('exception', see `exception_reason`), or none. 'datastore_role' only appears in "
        "reports generated before RESURGAM 0.3.2."
    )
    sync_schedule: str | None = Field(
        default=None, description="Not filled any more (kept for reports generated before RESURGAM 0.3.2)."
    )
    last_synced_at: datetime | None = Field(
        default=None, description="Not filled any more (kept for reports generated before RESURGAM 0.3.2)."
    )
    status: (
        Literal[
            "ok",
            "stored_offsite",
            "lagging",
            "missing",
            "local_copy_only",
            "target_not_connected",
            "no_copy_job",
            "excepted",
            "not_required",
        ]
        | None
    ) = Field(
        default=None,
        description="Offsite status at report time, as on the 3-2-1 Gaps page (see GET /backup-gaps `status`). "
        "Null in reports generated before RESURGAM 0.3.2.",
    )
    copy_location: str | None = Field(default=None, description="Where the copy is or should be (PBS / datastore).")
    latest_copy_at: datetime | None = Field(default=None, description="Newest snapshot of the offsite copy.")
    lag_hours: float | None = Field(
        default=None, description="Age in hours of the oldest snapshot not copied yet; 0 = fully copied."
    )
    exception_reason: str | None = Field(
        default=None, description="Why an operator accepted this workload's offsite gap (status 'excepted')."
    )
    exception_by: str | None = Field(default=None, description="Who recorded that exception.")
    exception_at: datetime | None = Field(default=None, description="When the exception was recorded.")


class ThreeTwoOneOneZeroOut(BaseModel):
    """One leg of the 3-2-1-1-0 backup rule (3 copies, 2 media types, 1
    offsite, 1 immutable, 0 errors). 'offsite' and 'zero_errors' are
    computed straight from data RESURGAM observes directly. 'copies',
    'media_types', and 'immutable' are things RESURGAM cannot observe on
    its own -- they resolve through recorded `ComplianceAttestation`
    rows instead (see `POST /customers/{id}/compliance-attestations` and
    `POST /datastores/{id}/compliance-attestations`).
    """

    leg: Literal["copies", "media_types", "offsite", "immutable", "zero_errors"] = Field(
        description="Which leg of the 3-2-1-1-0 rule this entry reports on: 3 copies, 2 media types, 1 offsite, 1 immutable, 0 errors."
    )
    status: Literal["met", "not_met", "not_attested", "not_applicable"] = Field(
        description=(
            "'met'/'not_met' are real evaluations. 'not_attested' means this leg needs a self-assessment that "
            "nobody has recorded yet. 'not_applicable' means an operator has explicitly marked this leg out of "
            "scope for this customer (see `PUT /customers/{id}/leg-applicability/{leg}`) -- it never counts "
            "against them either way."
        )
    )
    detail: str = Field(
        description="Human-readable explanation of the status, e.g. which workloads are missing an offsite copy or how many datastores lack an immutability attestation."
    )
    attested_by: str | None = Field(
        description="Display name of whoever recorded the attestation this status is based on. Null for the two directly-observed legs, or when status is 'not_attested'/'not_applicable'."
    )
    attested_at: datetime | None = Field(
        description="When the attestation this status is based on was recorded. Null under the same conditions as `attested_by`."
    )


class RecoveryEvidenceReportOut(BaseModel):
    customer_id: UUID = Field(description="The customer this report is for.")
    customer_name: str = Field(description="Customer name at generation time.")
    customer_match_code: str = Field(description="Customer's three-letter match code.")
    date_from: date = Field(description="First day of the report period (inclusive, UTC).")
    date_to: date = Field(description="Last day of the report period (inclusive, UTC).")
    generated_at: datetime = Field(description="When this report was computed.")
    generated_by_user_id: UUID | None = Field(description="User who requested the report.")

    backup_history: list[BackupHistoryEntryOut] = Field(
        description="Every snapshot of the customer's workloads taken in the period, newest first. Includes "
        "workloads whose VMID was reused since (superseded backup groups)."
    )
    policy_adherence: list[PolicyAdherenceEntryOut] = Field(
        description="Current protection-policy status of each of the customer's current workloads."
    )
    verification_results: VerificationResultsOut = Field(
        description="Verify-state counts over `backup_history`, plus the same rows."
    )
    failed_jobs: list[FailedJobEntryOut] = Field(
        description="Failures in the period, newest first: file-index jobs (failed/cancelled), file-restore jobs "
        "(failed/expired) and PBS tasks with status `error` on the customer's datastores."
    )
    audit_trail: list[AuditTrailEntryOut] = Field(
        description="Audit events attributed to this customer in the period, newest first. Only actions that record "
        "a customer (restore and file access activity) appear here; admin and configuration actions do not."
    )
    encryption_attestation: EncryptionAttestationOut = Field(
        description="TLS trust settings of the PBS instances holding the customer's backups."
    )
    restore_test_evidence: list[RestoreTestEvidenceEntryOut] = Field(
        description="One row per tested workload of each Recovery Lab run in the period, newest first."
    )
    management_summary: ManagementSummaryOut = Field(description="Traffic light, KPI rates and charts for the period.")
    access_control: list[AccessControlEntryOut] = Field(
        description="RESURGAM role assignments that give access to this customer: its customer-scoped ones plus "
        "every global one."
    )
    pbs_datastore_access: list[PbsDatastoreAccessEntryOut] = Field(
        description="PBS-native ACL grants on the customer's datastores, as last synced from PBS."
    )
    protection_level: ProtectionLevelOut = Field(description="Protection tier of the customer and of each workload.")
    offsite_status: list[OffsiteStatusEntryOut] = Field(
        description="Offsite-copy status of each current workload at generation time."
    )
    three_two_one_one_zero: list[ThreeTwoOneOneZeroOut] = Field(description="One entry per leg of the 3-2-1-1-0 rule.")
    capacity: list[DatastoreCapacityOut] = Field(
        default_factory=list,
        description="Fill level and capacity forecast of each datastore holding the customer's backups, at "
        "generation time, sorted by datastore name.",
    )

    framework: bool = Field(
        default=False, description="Whether the report was requested with `framework=true` (control references added)."
    )
    # Populated only when `framework=True` -- one entry per report
    # section key ("backup_history", "policy_adherence", ...) naming the
    # ISO27001/SOC2/ISO9001 controls it satisfies. Static editorial
    # metadata (`reporting/framework_mapping.py`), not customer-specific.
    section_controls: dict[str, list[FrameworkControlRef]] = Field(
        default={},
        description="Only with `framework=true`, else empty: for each section key of this report (e.g. "
        "`backup_history`), the ISO 27001, SOC 2 and ISO 9001 controls it gives evidence for. Static mapping, the "
        "same for every customer.",
    )
