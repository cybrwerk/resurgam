"""Snapshot-level removal detection (ADR 0040)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

SuspiciousKind = Literal["newest", "protected", "against_retention", "bulk", "group_removed"]


class RemovedBackupOut(BaseModel):
    snapshot_time: datetime = Field(description="When the deleted backup was made (PBS's backup-time).")
    removed_at: datetime = Field(description="When the Collector found it gone from PBS.")
    kind: SuspiciousKind = Field(
        description="Why it is suspicious. Critical: `newest` (the workload's newest backup, while older ones "
        "remain -- prune never removes the newest), `protected` (a protected backup -- prune never removes it, "
        "deleting it needs an unprotect first). Warning: `against_retention` (the prune jobs that cover it would "
        "have kept it), `bulk` (no prune job covers it and half or more of the workload's backups, at least 3, "
        "went in one pass), `group_removed` (every backup of the workload was deleted)."
    )
    size_bytes: int | None = Field(description="Its size as PBS last reported it, in bytes.")
    accepted: bool = Field(description="Covered by an acceptance; it raises no alarm.")


class SnapshotRemovalAcceptanceOut(BaseModel):
    reason: str = Field(description="Why the deletion was accepted.")
    accepted_by: str | None = Field(description="Display name or e-mail of the platform admin who accepted it.")
    accepted_at: datetime = Field(description="When it was accepted.")


class WorkloadRemovalsOut(BaseModel):
    backup_group_id: UUID = Field(description="The workload (backup group).")
    workload_label: str = Field(description="Readable workload name, e.g. 'web01 (101)'.")
    backup_type: str = Field(description="'vm', 'ct' or 'host'.")
    namespace: str = Field(description="PBS namespace of the workload; empty for the root namespace.")
    datastore_id: UUID = Field(description="The datastore the workload is on.")
    datastore_name: str = Field(description="That datastore's name.")
    customer_id: UUID | None = Field(description="The workload's effective customer; null when none.")
    customer_name: str | None = Field(description="Display name of customer_id.")
    workload_removed: bool = Field(description="PBS no longer lists the workload at all (every backup is gone).")
    severity: Literal["critical", "warning"] | None = Field(
        description="The highest severity among the deletions not accepted yet; null when all are accepted."
    )
    open_count: int = Field(description="Suspicious deletions not accepted yet.")
    last_acceptance: SnapshotRemovalAcceptanceOut | None = Field(
        description="The latest acceptance for this workload, if any."
    )
    removals: list[RemovedBackupOut] = Field(description="The suspicious deletions, newest detection first.")


class AcceptSnapshotRemovalsRequest(BaseModel):
    backup_group_ids: list[UUID] = Field(
        min_length=1,
        max_length=500,
        description="Workloads whose open suspicious deletions are accepted -- everything detected up to now. "
        "Deletions found later raise an alarm again.",
    )
    reason: str = Field(
        min_length=3,
        max_length=2000,
        description="Why the deletions are fine, e.g. 'VM decommissioned, ticket 4711'. Kept in the audit log.",
    )

    @field_validator("reason")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("reason must have at least 3 characters")
        return value
