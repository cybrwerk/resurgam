"""Change anomaly detection (ADR 0035)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class ChangeAnomalyAcceptanceOut(BaseModel):
    reason: str = Field(description="Why the backup's change was accepted as normal.")
    accepted_by: str | None = Field(description="Display name or e-mail of the platform admin who accepted it.")
    accepted_at: datetime = Field(description="When it was accepted.")


class SuspiciousBackupOut(BaseModel):
    snapshot_time: datetime = Field(description="When the suspicious backup was made.")
    severity: Literal["critical", "warning"] = Field(
        description="'critical' when both signals fired, 'warning' for one of them."
    )
    signals: list[Literal["volume", "incompressible"]] = Field(
        description="'volume': changed data per day at least `factor` times the usual (median of the 14 days "
        "before) and at least `min_changed_bytes`. 'incompressible': the uploaded data compresses to 90 % or more "
        "of its size while the usual is 75 % or less -- encrypted data looks like that."
    )
    changed_bytes: int = Field(description="Data changed in the guest in this backup, uncompressed, in bytes.")
    changed_bytes_per_day: int = Field(description="The same per day of the time the backup covers, in bytes.")
    baseline_bytes_per_day: int = Field(
        description="The usual: median changed data per day of the backups in the 14 days before, in bytes."
    )
    factor: float | None = Field(
        description="changed_bytes_per_day / baseline_bytes_per_day; null when the usual is 0."
    )
    compression_ratio: float = Field(
        description="Compressed / uncompressed size of this backup's upload (1.0 = does not compress)."
    )
    baseline_compression_ratio: float = Field(description="The median of that ratio over the 14 days before.")
    acceptance: ChangeAnomalyAcceptanceOut | None = Field(
        description="Set when a platform admin accepted this backup as a normal change; it then raises no alarm."
    )


class ChangeAnomalyOut(BaseModel):
    backup_group_id: UUID = Field(description="The workload (backup group).")
    workload_label: str = Field(description="Readable workload name, e.g. 'web01 (101)'.")
    backup_type: str = Field(description="'vm', 'ct' or 'host'.")
    datastore_id: UUID = Field(description="The datastore the workload is on.")
    datastore_name: str = Field(description="That datastore's name.")
    customer_id: UUID | None = Field(description="The workload's effective customer; null when none.")
    customer_name: str | None = Field(description="Display name of customer_id.")
    severity: Literal["critical", "warning"] | None = Field(
        description="The highest severity of the backups not accepted yet; null when every one was accepted."
    )
    open_count: int = Field(description="Suspicious backups in the last 14 days not accepted yet.")
    first_open_at: datetime | None = Field(description="The oldest of those; null when none is open.")
    last_good_snapshot_time: datetime | None = Field(
        description="Suggested restore point: the newest backup before the first open suspicious one that PBS "
        "still listed at the last sync. Null when there is none (or nothing is open)."
    )
    backups: list[SuspiciousBackupOut] = Field(
        description="Every suspicious backup in the last 14 days, oldest first, accepted ones included."
    )


class ChangeAnomalyThresholds(BaseModel):
    factor: float = Field(
        ge=2.0,
        le=100.0,
        description="A backup is suspicious when its changed data per day is at least this many times the usual "
        "(median of the 14 days before). Default 5.",
    )
    min_changed_bytes: int = Field(
        ge=64 * 1024**2,
        description="And it changed at least this many bytes; smaller backups are never suspicious. Default 1 GiB. "
        "At least 64 MiB.",
    )


class ChangeAnomaliesOut(BaseModel):
    thresholds: ChangeAnomalyThresholds = Field(description="The thresholds in effect.")
    anomalies: list[ChangeAnomalyOut] = Field(
        description="Workloads with suspicious backups in the last 14 days, open ones first (critical before "
        "warning), then newest first."
    )


class AcceptChangeAnomalyRequest(BaseModel):
    backup_group_id: UUID = Field(description="The workload.")
    snapshot_time: datetime = Field(description="The suspicious backup's time, as listed in `backups`.")
    reason: str = Field(
        min_length=10,
        max_length=2000,
        description="Why this change is normal, e.g. 'Windows feature update on 2026-11-28'. At least 10 characters; "
        "kept in the audit log.",
    )

    @field_validator("reason")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 10:
            raise ValueError("reason must be at least 10 characters")
        return value
