"""Change rate per workload (ADR 0034): what each backup group changed and
added to its datastore, from PBS's per-snapshot upload statistics.

- *Changed* = `upload_bytes`: what changed in the guest since the previous
  snapshot, uncompressed.
- *Added* = `upload_compressed_bytes x (1 - duplicates / count)`: new data on
  the datastore's disk after compression and deduplication (an estimate: the
  duplicates aren't known per chunk).

A full upload, or the oldest snapshot RESURGAM knows of a group, is left out of
the changed figures (its upload is the whole used disk, not a change) but
still counts as added data.

Per-day averages divide by the time the uploads cover, not by calendar days:
prune keeps only some older backups, and each kept one holds just the change
since the backup before it. That time is the gap to the previous backup
RESURGAM knows of (it keeps rows of pruned backups), capped at the group's
usual interval for history from before RESURGAM watched it.
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from resurgam_api.inventory.offsite import copy_group_ids
from resurgam_api.inventory.workload_label import workload_label
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot

# A full upload: at least half of at least this many uploaded chunks were
# already on the datastore (no usable previous snapshot to compare against).
FULL_UPLOAD_MIN_CHUNKS = 16
FULL_UPLOAD_DUPLICATE_SHARE = 0.5

# How many recent gaps between backups give a group's usual interval.
_INTERVAL_SAMPLE = 60

NOT_COUNTED_FULL_UPLOAD = "full_upload"
NOT_COUNTED_OLDEST = "oldest_known"

_DAY = timedelta(days=1)
# A backup seen in the group's last sync carries (about) the same last_synced_at.
_LISTED_TOLERANCE = timedelta(minutes=1)


def added_bytes(snapshot: BackupSnapshot) -> int | None:
    """New data this snapshot put on the datastore's disk, or None without figures."""
    if snapshot.upload_stats_state != "ok" or snapshot.upload_compressed_bytes is None:
        return None
    count = snapshot.upload_chunk_count or 0
    if count <= 0:
        return 0
    duplicates = min(snapshot.upload_duplicate_chunks or 0, count)
    return round(snapshot.upload_compressed_bytes * (count - duplicates) / count)


def is_full_upload(snapshot: BackupSnapshot) -> bool:
    count = snapshot.upload_chunk_count or 0
    if count < FULL_UPLOAD_MIN_CHUNKS:
        return False
    return (snapshot.upload_duplicate_chunks or 0) >= count * FULL_UPLOAD_DUPLICATE_SHARE


@dataclass
class SnapshotChange:
    snapshot_time: datetime
    has_figures: bool
    changed_bytes: int | None
    added_bytes: int | None
    compressed_bytes: int | None
    # None = counts as change; else NOT_COUNTED_FULL_UPLOAD / NOT_COUNTED_OLDEST.
    not_counted_reason: str | None
    # The time this backup's upload covers: since the previous backup RESURGAM
    # knows of, at most the group's usual backup interval. None for the oldest.
    covers: timedelta | None = None
    # Whether PBS listed the backup at the group's last sync (False = pruned
    # since): the Collector refreshes `last_synced_at` of every listed one.
    listed: bool = True


@dataclass
class DailyChange:
    day: date
    changed_bytes: int = 0
    added_bytes: int = 0
    snapshots: int = 0
    snapshots_with_figures: int = 0
    not_counted: int = 0


@dataclass
class GroupChangeRate:
    group_id: uuid.UUID
    is_copy: bool
    days: list[DailyChange]
    snapshots: list[SnapshotChange]
    changed_bytes_total: int = 0
    added_bytes_total: int = 0
    changed_bytes_per_day_7d: int | None = None
    added_bytes_per_day_7d: int | None = None
    changed_bytes_per_day_30d: int | None = None
    added_bytes_per_day_30d: int | None = None
    added_bytes_24h: int = 0
    snapshots_in_window: int = 0
    snapshots_with_figures: int = 0
    first_figures_at: datetime | None = None
    backup_interval: timedelta | None = None


def _snapshot_change(snapshot: BackupSnapshot, oldest_time: datetime | None) -> SnapshotChange:
    has = snapshot.upload_stats_state == "ok" and snapshot.upload_bytes is not None
    reason = None
    if has:
        if oldest_time is not None and snapshot.snapshot_time <= oldest_time:
            reason = NOT_COUNTED_OLDEST
        elif is_full_upload(snapshot):
            reason = NOT_COUNTED_FULL_UPLOAD
    return SnapshotChange(
        snapshot_time=snapshot.snapshot_time,
        has_figures=has,
        changed_bytes=snapshot.upload_bytes if has else None,
        added_bytes=added_bytes(snapshot) if has else None,
        compressed_bytes=snapshot.upload_compressed_bytes if has else None,
        not_counted_reason=reason,
    )


def typical_interval(times: list[datetime]) -> timedelta | None:
    """The group's usual backup interval: the median gap between its most
    recent backups (sorted `times`, pruned ones included -- RESURGAM keeps
    their rows). None with fewer than two backups."""
    recent = times[-(_INTERVAL_SAMPLE + 1) :]
    gaps = sorted(b - a for a, b in itertools.pairwise(recent) if b > a)
    if not gaps:
        return None
    # The lower median: a large gap (pruned before RESURGAM watched) mustn't win a tie.
    return gaps[(len(gaps) - 1) // 2]


def _rate(changes: list[SnapshotChange], attr: str) -> int | None:
    """Bytes per day over the time the backups' uploads cover -- not over
    calendar days: prune thins out older backups, and each kept one still
    holds only the change since the backup before it."""
    covered = sum((c.covers for c in changes if c.covers is not None and getattr(c, attr) is not None), timedelta())
    if covered <= timedelta():
        return None
    total = sum(getattr(c, attr) for c in changes if c.covers is not None and getattr(c, attr) is not None)
    return round(total / (covered / _DAY))


def compute_change_rates(
    db: Session,
    groups: list[BackupGroup],
    now: datetime,
    days: int = 30,
    copies: set[uuid.UUID] | None = None,
) -> dict[uuid.UUID, GroupChangeRate]:
    """Change rate of every group in `groups` over the last `days` (the 7- and
    30-day averages always look 30 days back, whatever `days` is)."""
    if not groups:
        return {}
    copies = copies or set()
    ids = [g.id for g in groups]
    since = now - timedelta(days=max(days, 30))
    window_start = now - timedelta(days=days)
    first_figures = dict(
        db.query(BackupSnapshot.backup_group_id, func.min(BackupSnapshot.snapshot_time))
        .filter(BackupSnapshot.backup_group_id.in_(ids), BackupSnapshot.upload_stats_state == "ok")
        .group_by(BackupSnapshot.backup_group_id)
        .all()
    )
    # Every known backup time, pruned ones included: what each upload covers
    # is the time since the one before it.
    all_times: dict[uuid.UUID, list[datetime]] = {}
    for group_id, snapshot_time in (
        db.query(BackupSnapshot.backup_group_id, BackupSnapshot.snapshot_time)
        .filter(BackupSnapshot.backup_group_id.in_(ids))
        .order_by(BackupSnapshot.snapshot_time)
        .all()
    ):
        all_times.setdefault(group_id, []).append(snapshot_time)
    rows = (
        db.query(BackupSnapshot)
        .filter(BackupSnapshot.backup_group_id.in_(ids), BackupSnapshot.snapshot_time > since)
        .order_by(BackupSnapshot.snapshot_time)
        .all()
    )
    by_group: dict[uuid.UUID, list[BackupSnapshot]] = {}
    for row in rows:
        by_group.setdefault(row.backup_group_id, []).append(row)

    today = now.astimezone(UTC).date()
    first_day = today - timedelta(days=days - 1)
    result: dict[uuid.UUID, GroupChangeRate] = {}
    for group in groups:
        times = all_times.get(group.id, [])
        previous = {b: a for a, b in itertools.pairwise(times)}
        interval = typical_interval(times)
        daily = {first_day + timedelta(days=i): DailyChange(day=first_day + timedelta(days=i)) for i in range(days)}
        rate = GroupChangeRate(group_id=group.id, is_copy=group.id in copies, days=list(daily.values()), snapshots=[])
        rate.first_figures_at = first_figures.get(group.id)
        rate.backup_interval = interval
        changes: list[SnapshotChange] = []
        for snapshot in by_group.get(group.id, []):
            change = _snapshot_change(snapshot, times[0] if times else None)
            change.listed = snapshot.last_synced_at >= group.last_synced_at - _LISTED_TOLERANCE
            before = previous.get(snapshot.snapshot_time)
            if before is not None and interval is not None:
                change.covers = min(snapshot.snapshot_time - before, interval)
            changes.append(change)
            if change.has_figures and now - snapshot.snapshot_time <= _DAY:
                rate.added_bytes_24h += change.added_bytes or 0
            if snapshot.snapshot_time <= window_start:
                continue
            rate.snapshots.append(change)
            rate.snapshots_in_window += 1
            day = daily.get(snapshot.snapshot_time.astimezone(UTC).date())
            if day is None:
                continue
            day.snapshots += 1
            if not change.has_figures:
                continue
            rate.snapshots_with_figures += 1
            day.snapshots_with_figures += 1
            day.added_bytes += change.added_bytes or 0
            rate.added_bytes_total += change.added_bytes or 0
            if change.not_counted_reason is None:
                day.changed_bytes += change.changed_bytes or 0
                rate.changed_bytes_total += change.changed_bytes or 0
            else:
                day.not_counted += 1
        for window, changed_attr, added_attr in (
            (timedelta(days=7), "changed_bytes_per_day_7d", "added_bytes_per_day_7d"),
            (timedelta(days=30), "changed_bytes_per_day_30d", "added_bytes_per_day_30d"),
        ):
            recent = [c for c in changes if c.has_figures and now - c.snapshot_time <= window]
            counted = [c for c in recent if c.not_counted_reason is None]
            setattr(rate, changed_attr, _rate(counted, "changed_bytes"))
            setattr(rate, added_attr, _rate(recent, "added_bytes"))
        result[group.id] = rate
    return result


def datastore_change_24h(db: Session, now: datetime) -> dict[uuid.UUID, dict]:
    """Per datastore, for monitoring: data added in the last 24 h (copies left
    out) and the workload that added the most. Datastores without any figures
    yet are missing from the result."""
    groups = db.query(BackupGroup).filter_by(superseded_at=None, removed_from_pbs_at=None).all()
    rates = compute_change_rates(db, groups, now, days=1, copies=copy_group_ids(db, groups))
    result: dict[uuid.UUID, dict] = {}
    for group in groups:
        rate = rates[group.id]
        if rate.first_figures_at is None or rate.is_copy:
            continue
        entry = result.setdefault(
            group.datastore_id,
            {
                "change_added_bytes_24h": 0,
                "change_top_workload_added_bytes_24h": None,
                "change_top_workload": None,
            },
        )
        entry["change_added_bytes_24h"] += rate.added_bytes_24h
        top = entry["change_top_workload_added_bytes_24h"]
        has_backup = any(s.has_figures and now - s.snapshot_time <= _DAY for s in rate.snapshots)
        if has_backup and (top is None or rate.added_bytes_24h > top):
            entry["change_top_workload_added_bytes_24h"] = rate.added_bytes_24h
            entry["change_top_workload"] = workload_label(group)
    return result
