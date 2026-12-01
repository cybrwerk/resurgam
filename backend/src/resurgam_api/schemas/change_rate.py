"""Change rate per workload (ADR 0034)."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

_CHANGED = (
    "Changed data: what changed in the guest since its previous backup, uncompressed, as PBS counted the "
    "uploaded chunks (4 MiB steps for VMs). Full uploads and the oldest known backup are left out."
)
_ADDED = (
    "Added to the datastore: new data on PBS's disk after compression and deduplication "
    "(compressed upload minus the share of chunks the datastore already had; an estimate)."
)


class ChangeRateDayOut(BaseModel):
    day: date = Field(description="The UTC calendar day.")
    changed_bytes: int = Field(description=f"{_CHANGED} Sum of the day's backups, in bytes.")
    added_bytes: int = Field(description=f"{_ADDED} Sum of the day's backups, in bytes.")
    snapshots: int = Field(description="Backups made on this day.")
    snapshots_with_figures: int = Field(description="Of those, backups whose upload statistics RESURGAM has read.")
    not_counted: int = Field(
        description="Of those, backups whose changed data is left out (full upload or oldest known backup); "
        "their added data still counts."
    )


class ChangeRateSnapshotOut(BaseModel):
    snapshot_time: datetime = Field(description="When the backup was made.")
    has_figures: bool = Field(description="Whether RESURGAM has read this backup's upload statistics.")
    changed_bytes: int | None = Field(description=f"{_CHANGED} Null without figures.")
    added_bytes: int | None = Field(description=f"{_ADDED} Null without figures.")
    not_counted_reason: Literal["full_upload", "oldest_known"] | None = Field(
        description="Why this backup's changed data is left out of the totals: 'full_upload' (most uploaded "
        "chunks were already on the datastore -- no usable previous backup to compare against), 'oldest_known' "
        "(the oldest backup RESURGAM knows of this workload, possibly its first). Null = counted."
    )
    covers_hours: float | None = Field(
        description="The time this backup's upload covers, in hours: since the previous backup RESURGAM knows of "
        "(pruned ones included), at most the workload's usual backup interval. Null for the oldest known backup."
    )
    anomaly: Literal["critical", "warning"] | None = Field(
        default=None,
        description="Set when this backup is suspicious (ADR 0035: changed far more than usual and/or stopped "
        "compressing); see GET /change-anomalies for the signals. Null = not suspicious.",
    )
    anomaly_accepted: bool = Field(
        default=False, description="A platform admin accepted this suspicious backup as a normal change."
    )


_PER_DAY = (
    "per day over the time the backups' uploads cover (not calendar days: prune keeps only some older backups, "
    "and each kept one holds just the change since the backup before it), in bytes. Null without figures."
)


class ChangeRateSummaryOut(BaseModel):
    changed_bytes_total: int = Field(
        description="Sum of the changed data of the backups in the window that are still known with figures, in "
        "bytes. Prune removes older backups, so over a long window this is less than what really changed -- use "
        "the per-day figures for sizing."
    )
    added_bytes_total: int = Field(
        description="Sum of the added data of the backups in the window with figures, in bytes (same caveat as "
        "changed_bytes_total)."
    )
    changed_bytes_per_day_7d: int | None = Field(description=f"Changed data of the last 7 days {_PER_DAY}")
    added_bytes_per_day_7d: int | None = Field(description=f"Added data of the last 7 days {_PER_DAY}")
    changed_bytes_per_day_30d: int | None = Field(description=f"Changed data of the last 30 days {_PER_DAY}")
    added_bytes_per_day_30d: int | None = Field(description=f"Added data of the last 30 days {_PER_DAY}")
    added_bytes_24h: int = Field(description="Added data of the backups made in the last 24 hours, in bytes.")
    snapshots_in_window: int = Field(description="Backups made in the requested window that RESURGAM knows of.")
    snapshots_with_figures: int = Field(
        description="Of those, backups with upload statistics. Lower than snapshots_in_window while the "
        "Collector is still reading backups, and for backups pruned before it read them."
    )
    first_figures_at: datetime | None = Field(description="The oldest backup with figures. Null = no figures yet.")
    backup_interval_hours: float | None = Field(
        description="The workload's usual backup interval in hours (median gap between its recent backups). Null "
        "with fewer than two known backups."
    )


class GroupChangeRateOut(BaseModel):
    backup_group_id: UUID = Field(description="The backup group (workload).")
    workload_label: str = Field(description="Readable workload name, e.g. 'web01 (101)'.")
    datastore_id: UUID = Field(description="The datastore the group is on.")
    is_copy: bool = Field(
        description="The group is a copy made by a sync job (or on an offsite-role datastore). A copy carries the "
        "original backup's figures, so it is left out of datastore and customer totals."
    )
    days: int = Field(description="Length of the requested window in days.")
    summary: ChangeRateSummaryOut = Field(description="Totals and averages.")
    daily: list[ChangeRateDayOut] = Field(description="One entry per UTC day of the window, oldest first.")
    snapshots: list[ChangeRateSnapshotOut] = Field(description="Every backup in the window, oldest first.")


class WorkloadChangeOut(BaseModel):
    backup_group_id: UUID = Field(description="The backup group (workload).")
    workload_label: str = Field(description="Readable workload name.")
    is_copy: bool = Field(description="A sync-job copy: shown, but not part of the datastore totals.")
    summary: ChangeRateSummaryOut = Field(description="This workload's totals and averages.")


class DatastoreChangeRateOut(BaseModel):
    datastore_id: UUID = Field(description="The datastore.")
    days: int = Field(description="Length of the requested window in days (for the workloads' window totals).")
    changed_bytes_per_day_7d: int = Field(
        description="Sum of the workloads' changed data per day over the last 7 days, in bytes (copies left out)."
    )
    added_bytes_per_day_7d: int = Field(
        description="Sum of the workloads' added data per day over the last 7 days, in bytes (copies left out)."
    )
    changed_bytes_per_day_30d: int = Field(
        description="Sum of the workloads' changed data per day over the last 30 days, in bytes (copies left out)."
    )
    added_bytes_per_day_30d: int = Field(
        description="Sum of the workloads' added data per day over the last 30 days, in bytes (copies left out). "
        "What the backups bring in per day, before prune and garbage collection free space again."
    )
    added_bytes_24h: int = Field(description="Added data of the last 24 hours, in bytes (copies left out).")
    workloads: int = Field(description="Current workloads on the datastore, copies included.")
    workloads_with_figures: int = Field(description="Of those, workloads with at least one backup with figures.")
    snapshots_pending: int = Field(
        description="Backups on this datastore whose upload statistics the Collector hasn't read yet."
    )
    top: list[WorkloadChangeOut] = Field(
        description="The workloads adding the most data per day (30-day average), largest first, up to `limit`."
    )
