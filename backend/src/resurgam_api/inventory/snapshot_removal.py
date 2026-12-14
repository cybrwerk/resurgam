"""Snapshot-level removal detection (ADR 0040).

The Collector marks a snapshot `removed_from_pbs_at` once PBS stops listing it,
and records why it went (`removal_kind`), as far as RESURGAM can tell:

- A PBS prune job (replayed here with PBS's own selection algorithm) or a sync
  job with `remove-vanished` explains it -- normal, no alarm.
- The newest backup of a workload, or a protected one, was deleted -- prune
  never does either, so it raises a critical alarm.
- The prune jobs that cover it would have kept it, a large share of a workload's
  backups went at once without any prune job, or the whole workload's backups
  were deleted -- a warning.

Only removals seen between two consecutive passes are classified: a snapshot
already missing before (a pass that failed, rows from before this check
existed) is marked `historic`, so turning the check on never floods alarms.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func
from sqlalchemy.orm import Session

from resurgam_api.auth.scope import effective_group_customer_id
from resurgam_api.connectivity.models import PbsPruneJob
from resurgam_api.inventory.offsite import build_copy_edges, is_mirrored_copy
from resurgam_api.models.datastore import Datastore, DatastoreCustomerAssignment
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.snapshot_removal import SnapshotRemovalAcceptance


class RemovalKind(str, Enum):
    # No alarm.
    RETENTION = "retention"  # a prune job covering it would remove it
    MIRRORED = "mirrored"  # on a sync target with remove-vanished
    NO_POLICY = "no_policy"  # no prune job covers it, nothing else unusual
    INCOMPLETE = "incomplete"  # still being written when last seen (failed backup)
    HISTORIC = "historic"  # already gone before the previous pass saw it
    # Warning.
    AGAINST_RETENTION = "against_retention"  # every covering prune job would have kept it
    BULK = "bulk"  # no prune job, but half or more of the backups went at once
    GROUP_REMOVED = "group_removed"  # all backups of the workload deleted
    # Critical.
    NEWEST = "newest"  # the newest backup deleted while older ones remain
    PROTECTED = "protected"  # a protected backup deleted


CRITICAL_KINDS = frozenset({RemovalKind.NEWEST.value, RemovalKind.PROTECTED.value})
WARNING_KINDS = frozenset(
    {RemovalKind.AGAINST_RETENTION.value, RemovalKind.BULK.value, RemovalKind.GROUP_REMOVED.value}
)
SUSPICIOUS_KINDS = CRITICAL_KINDS | WARNING_KINDS

# Every snapshot listed in one pass carries the same `last_synced_at`.
_SAME_PASS_TOLERANCE = timedelta(minutes=1)
BULK_MIN_COUNT = 3
BULK_MIN_SHARE = 0.5


# --- PBS prune, replayed -------------------------------------------------------------


@dataclass(frozen=True)
class PruneCandidate:
    backup_time: datetime
    protected: bool = False


def _keep_options(job: PbsPruneJob) -> list[tuple[str, int]]:
    return [
        (rule, count)
        for rule, count in (
            ("last", job.keep_last),
            ("hourly", job.keep_hourly),
            ("daily", job.keep_daily),
            ("weekly", job.keep_weekly),
            ("monthly", job.keep_monthly),
            ("yearly", job.keep_yearly),
        )
        if count is not None and count > 0
    ]


def _bucket(rule: str, when: datetime, tz: ZoneInfo) -> str:
    if rule == "last":
        return when.astimezone(UTC).isoformat()
    local = when.astimezone(tz)
    return local.strftime(
        {"hourly": "%Y/%m/%d/%H", "daily": "%Y/%m/%d", "weekly": "%G/%V", "monthly": "%Y/%m"}.get(rule, "%Y")
    )


def prune_removes(candidates: Iterable[PruneCandidate], job: PbsPruneJob, tz: ZoneInfo) -> set[datetime]:
    """The backup times PBS's prune would remove from one backup group, as in
    `pbs-datastore/src/prune.rs` (`compute_prune_info`/`mark_selections`):
    newest first, keep-last then hourly ... yearly, each rule skipping what an
    earlier rule already decided and the buckets it already kept; buckets in the
    PBS server's local time; protected backups always stay. A job without any
    keep option keeps everything."""
    options = _keep_options(job)
    if not options:
        return set()
    items = sorted(candidates, key=lambda c: c.backup_time, reverse=True)
    mark: dict[datetime, str] = {}
    for rule, keep in options:
        already = {_bucket(rule, c.backup_time, tz) for c in items if mark.get(c.backup_time) == "keep"}
        included: set[str] = set()
        for c in items:
            if c.backup_time in mark:
                continue
            if c.protected:
                mark[c.backup_time] = "protected"
                continue
            key = _bucket(rule, c.backup_time, tz)
            if key in already:
                continue
            if key not in included:
                if len(included) >= keep:
                    break
                included.add(key)
                mark[c.backup_time] = "keep"
            else:
                mark[c.backup_time] = "remove"
    return {c.backup_time for c in items if not c.protected and mark.get(c.backup_time) not in ("keep", "protected")}


def _ns_parts(ns: str | None) -> list[str]:
    return [p for p in (ns or "").split("/") if p]


def job_covers(job: PbsPruneJob, store: str, namespace: str) -> bool:
    """The prune job runs on this datastore and reaches this namespace."""
    if job.disable or job.store != store:
        return False
    job_ns, group_ns = _ns_parts(job.ns), _ns_parts(namespace)
    if group_ns[: len(job_ns)] != job_ns:
        return False
    return job.max_depth is None or len(group_ns) - len(job_ns) <= job.max_depth


def server_zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name) if name else ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


# --- Detection, called by the Collector ------------------------------------------------


GroupKey = tuple[str, str, str]


def previous_pass_times(db: Session, datastore_id: uuid.UUID) -> dict[GroupKey, datetime]:
    """Per PBS backup group, when the last pass saw its backups -- read before
    the pass refreshes anything."""
    rows = (
        db.query(
            BackupGroup.namespace,
            BackupGroup.backup_type,
            BackupGroup.backup_id,
            func.max(BackupSnapshot.last_synced_at),
        )
        .join(BackupSnapshot, BackupSnapshot.backup_group_id == BackupGroup.id)
        .filter(BackupGroup.datastore_id == datastore_id, BackupSnapshot.removed_from_pbs_at.is_(None))
        .group_by(BackupGroup.namespace, BackupGroup.backup_type, BackupGroup.backup_id)
        .all()
    )
    return {(ns or "", t, i): seen for ns, t, i, seen in rows}


def detect_snapshot_removals(
    db: Session,
    datastore: Datastore,
    listed: dict[GroupKey, list[tuple[datetime, bool]]],
    previous: dict[GroupKey, datetime],
    now: datetime,
    *,
    server_timezone: str | None,
    load_prune_jobs: Callable[[], list[PbsPruneJob] | None],
) -> dict[str, int]:
    """Marks and classifies every snapshot of `datastore` that PBS no longer
    lists. `listed` is the complete listing of this pass, (backup time,
    protected) per group. Returns the count of newly marked removals per kind.
    `load_prune_jobs` is only called when there is something to classify."""
    groups = db.query(BackupGroup).filter_by(datastore_id=datastore.id).all()
    key_of = {g.id: (g.namespace or "", g.backup_type, g.backup_id) for g in groups}
    group_of = {g.id: g for g in groups}
    if not groups:
        return {}
    open_snapshots = (
        db.query(BackupSnapshot)
        .filter(BackupSnapshot.backup_group_id.in_(list(key_of)), BackupSnapshot.removed_from_pbs_at.is_(None))
        .all()
    )
    by_key: dict[GroupKey, list[BackupSnapshot]] = defaultdict(list)
    for snapshot in open_snapshots:
        by_key[key_of[snapshot.backup_group_id]].append(snapshot)

    tz = server_zone(server_timezone)
    jobs: list[PbsPruneJob] | None = None
    jobs_loaded = False
    edges = None
    counts: dict[str, int] = defaultdict(int)

    def mark(snapshot: BackupSnapshot, kind: RemovalKind) -> None:
        snapshot.removed_from_pbs_at = now
        snapshot.removal_kind = kind.value
        counts[kind.value] += 1

    for key, snapshots in by_key.items():
        entries = listed.get(key)
        listed_times = {t for t, _ in entries} if entries is not None else set()
        missing = [s for s in snapshots if s.snapshot_time not in listed_times]
        if not missing:
            continue
        seen_before = previous.get(key)
        fresh = [
            s for s in missing if seen_before is not None and s.last_synced_at >= seen_before - _SAME_PASS_TOLERANCE
        ]
        for snapshot in missing:
            if snapshot not in fresh:
                mark(snapshot, RemovalKind.HISTORIC)
        if not fresh:
            continue

        if edges is None:
            edges = build_copy_edges(db)
        mirrored = is_mirrored_copy(group_of[fresh[0].backup_group_id], edges)
        undecided: list[BackupSnapshot] = []
        newest_listed = max(listed_times) if listed_times else None
        for snapshot in fresh:
            if snapshot.size_bytes is None:
                mark(snapshot, RemovalKind.INCOMPLETE)
            elif snapshot.protected:
                mark(snapshot, RemovalKind.PROTECTED)
            elif newest_listed is not None and snapshot.snapshot_time > newest_listed:
                mark(snapshot, RemovalKind.NEWEST)
            elif mirrored:
                mark(snapshot, RemovalKind.MIRRORED)
            elif entries is None:
                mark(snapshot, RemovalKind.GROUP_REMOVED)
            else:
                undecided.append(snapshot)
        if not undecided:
            continue

        if not jobs_loaded:
            jobs, jobs_loaded = load_prune_jobs(), True
        covering = [j for j in jobs or [] if job_covers(j, datastore.name, key[0])]
        if covering:
            # What the prune saw: last pass's backups plus any that arrived
            # since -- the most a prune in between can have removed.
            candidates = {s.snapshot_time: PruneCandidate(s.snapshot_time, s.protected) for s in snapshots}
            for when, protected in entries or []:
                candidates.setdefault(when, PruneCandidate(when, protected))
            removable: set[datetime] = set()
            for job in covering:
                removable |= prune_removes(candidates.values(), job, tz)
            for snapshot in undecided:
                kind = RemovalKind.RETENTION if snapshot.snapshot_time in removable else RemovalKind.AGAINST_RETENTION
                mark(snapshot, kind)
            continue
        seen_last_pass = [
            s for s in snapshots if seen_before is not None and s.last_synced_at >= seen_before - _SAME_PASS_TOLERANCE
        ]
        bulk = len(fresh) >= BULK_MIN_COUNT and len(fresh) >= BULK_MIN_SHARE * len(seen_last_pass)
        for snapshot in undecided:
            mark(snapshot, RemovalKind.BULK if bulk else RemovalKind.NO_POLICY)
    return dict(counts)


# --- Reading back: suspicious removals per workload ------------------------------------


@dataclass
class WorkloadRemovals:
    group: BackupGroup
    customer_id: uuid.UUID | None
    removals: list[BackupSnapshot]  # suspicious ones, newest detection first
    accepted_through: datetime | None

    @property
    def open(self) -> list[BackupSnapshot]:
        return [
            s for s in self.removals if self.accepted_through is None or s.removed_from_pbs_at > self.accepted_through
        ]

    @property
    def severity(self) -> str | None:
        kinds = {s.removal_kind for s in self.open}
        if kinds & CRITICAL_KINDS:
            return "critical"
        return "warning" if kinds else None


def suspicious_removals(
    db: Session, visible: set[uuid.UUID] | None, *, since: datetime | None = None
) -> list[WorkloadRemovals]:
    """Every workload with suspicious removals the caller may see (`visible`
    None = all), with how far they were accepted. `since` limits to removals
    detected after it."""
    query = (
        db.query(BackupSnapshot, BackupGroup)
        .join(BackupGroup, BackupSnapshot.backup_group_id == BackupGroup.id)
        .filter(BackupSnapshot.removal_kind.in_(SUSPICIOUS_KINDS))
    )
    if since is not None:
        query = query.filter(BackupSnapshot.removed_from_pbs_at >= since)
    rows = query.all()
    if not rows:
        return []
    assignments = {a.datastore_id: a for a in db.query(DatastoreCustomerAssignment).all()}
    by_group: dict[uuid.UUID, WorkloadRemovals] = {}
    for snapshot, group in rows:
        entry = by_group.get(group.id)
        if entry is None:
            customer_id = effective_group_customer_id(group, assignments.get(group.datastore_id))
            if visible is not None and customer_id not in visible:
                continue
            entry = by_group[group.id] = WorkloadRemovals(group, customer_id, [], None)
        entry.removals.append(snapshot)
    accepted = dict(
        db.query(SnapshotRemovalAcceptance.backup_group_id, func.max(SnapshotRemovalAcceptance.removed_through))
        .filter(SnapshotRemovalAcceptance.backup_group_id.in_(list(by_group)))
        .group_by(SnapshotRemovalAcceptance.backup_group_id)
        .all()
    )
    for group_id, entry in by_group.items():
        entry.accepted_through = accepted.get(group_id)
        entry.removals.sort(key=lambda s: (s.removed_from_pbs_at, s.snapshot_time), reverse=True)
    return list(by_group.values())
