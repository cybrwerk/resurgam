from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ProtectionPolicyCreateRequest(BaseModel):
    customer_id: UUID = Field(
        description="ID of the customer the policy belongs to; it can only be assigned to that customer's backup groups. "
        "400 `customer_not_found` if it does not exist.",
    )
    name: str = Field(
        min_length=1,
        max_length=100,
        description="Policy name, unique per customer (409 `protection_policy_name_taken`), e.g. `Daily 7 days`.",
    )
    expected_interval_hours: int = Field(
        gt=0,
        description="How often a backup is expected, in hours (e.g. `24` for daily). A group whose last backup is older "
        "than this is `warning`.",
    )
    max_time_since_last_backup_hours: int = Field(
        gt=0,
        description="Hard limit in hours: a group whose last backup is older than this (or that has no backup at all) is "
        "`critical`. Must be >= `expected_interval_hours`.",
    )
    expected_verify_deadline_hours: int | None = Field(
        default=None,
        gt=0,
        description="Optional, in hours: if the latest backup is older than this and still has no verify result, the "
        "group is `warning`. `null` = verification is not checked (a failed verify is always `critical`).",
    )
    min_snapshot_count: int = Field(
        default=1,
        ge=0,
        description="Minimum number of snapshots the group should keep (default 1); fewer is `warning`.",
    )
    sync_dr_required: bool = Field(
        default=False,
        description="If `true`, a group with this policy that is not copied by any PBS sync job is reported as an offsite"
        " gap (3-2-1 check). Does not affect the protection status itself.",
    )

    @model_validator(mode="after")
    def _max_time_covers_interval(self) -> "ProtectionPolicyCreateRequest":
        if self.max_time_since_last_backup_hours < self.expected_interval_hours:
            raise ValueError(
                "max_time_since_last_backup_hours must be greater than or equal to expected_interval_hours"
            )
        return self


class ProtectionPolicyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(
        description="Protection policy ID.",
    )
    customer_id: UUID = Field(
        description="Customer the policy belongs to.",
    )
    name: str = Field(
        description="Policy name.",
    )
    expected_interval_hours: int = Field(
        description="Expected backup interval in hours; an older last backup is `warning`.",
    )
    max_time_since_last_backup_hours: int = Field(
        description="Hard limit in hours; an older (or missing) last backup is `critical`.",
    )
    expected_verify_deadline_hours: int | None = Field(
        description="Hours within which the latest backup should be verified; null = not checked.",
    )
    min_snapshot_count: int = Field(
        description="Minimum number of snapshots; fewer is `warning`.",
    )
    sync_dr_required: bool = Field(
        description="Whether groups with this policy must be copied by a PBS sync job (else offsite gap).",
    )
    created_at: datetime = Field(
        description="When the policy was created.",
    )


class AssignProtectionPolicyRequest(BaseModel):
    protection_policy_id: UUID = Field(
        description="ID of the protection policy to evaluate this group against. It must belong to the group's effective "
        "customer (409 `protection_policy_customer_mismatch`).",
    )
