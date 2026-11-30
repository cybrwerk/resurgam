"""Change anomaly detection (ADR 0035): backups that changed far more than
usual, or whose data no longer compresses -- the signs of ransomware
encrypting a guest. Computed on read from the change rate (ADR 0034).
"""

from __future__ import annotations

import statistics
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from resurgam_api.auth.scope import effective_group_customer_id
from resurgam_api.instance_settings import get_instance_settings
from resurgam_api.inventory.change_rate import SnapshotChange, compute_change_rates
from resurgam_api.inventory.offsite import copy_group_ids
from resurgam_api.models.change_anomaly import ChangeAnomalyAcceptance
from resurgam_api.models.datastore import DatastoreCustomerAssignment
from resurgam_api.models.inventory import BackupGroup

DEFAULT_FACTOR = 5.0
DEFAULT_MIN_CHANGED_BYTES = 1024**3
# Suspicious backups are reported for this long; the baseline is the same
# length before each of them.
ALARM_WINDOW = timedelta(days=14)
BASELINE_WINDOW = timedelta(days=14)
MIN_BASELINE_BACKUPS = 4
# Fewer than MIN_BASELINE_BACKUPS in BASELINE_WINDOW (weekly backups, say):
# the baseline is the last MIN_BASELINE_BACKUPS backups, at most this far back.
BASELINE_MAX_WINDOW = timedelta(days=60)
# Uploaded data compressing to at least this share of its size is close to
# random (encrypted); the baseline's median must be at most the second figure.
INCOMPRESSIBLE_RATIO = 0.9
BASELINE_COMPRESSIBLE_RATIO = 0.75

SIGNAL_VOLUME = "volume"
SIGNAL_INCOMPRESSIBLE = "incompressible"

_DAY = timedelta(days=1)


@dataclass
class Thresholds:
    factor: float
    min_changed_bytes: int


def thresholds(db: Session) -> Thresholds:
    settings = get_instance_settings(db)
    return Thresholds(
        factor=(settings.anomaly_change_factor if settings else None) or DEFAULT_FACTOR,
        min_changed_bytes=(settings.anomaly_min_changed_bytes if settings else None) or DEFAULT_MIN_CHANGED_BYTES,
    )


@dataclass
class SuspiciousBackup:
    snapshot_time: datetime
    signals: list[str]
    changed_bytes: int
    changed_bytes_per_day: int
    baseline_bytes_per_day: int
    # changed per day / baseline median per day; None when the baseline is 0.
    factor: float | None
    compression_ratio: float
    baseline_compression_ratio: float
    accepted: ChangeAnomalyAcceptance | None = None

    @property
    def severity(self) -> str:
        return "critical" if len(self.signals) > 1 else "warning"


@dataclass
class GroupAnomaly:
    group: BackupGroup
    # Every suspicious backup in the alarm window, oldest first, accepted ones included.
    backups: list[SuspiciousBackup]
    # The newest backup before the first unaccepted suspicious one that PBS still lists.
    last_good_snapshot_time: datetime | None = None
    open: list[SuspiciousBackup] = field(default_factory=list)

    @property
    def newest_open(self) -> SuspiciousBackup | None:
        return self.open[-1] if self.open else None

    @property
    def severity(self) -> str | None:
        if not self.open:
            return None
        return "critical" if any(b.severity == "critical" for b in self.open) else "warning"


def _per_day(change: SnapshotChange) -> float | None:
    if change.covers is None or change.covers <= timedelta() or change.changed_bytes is None:
        return None
    return change.changed_bytes / (change.covers / _DAY)


def _ratio(change: SnapshotChange) -> float | None:
    if not change.changed_bytes or change.compressed_bytes is None:
        return None
    return change.compressed_bytes / change.changed_bytes


def check_backups(changes: list[SnapshotChange], now: datetime, limits: Thresholds) -> list[SuspiciousBackup]:
    """The suspicious backups among `changes` (one group's backups, oldest
    first) made in the alarm window. Pure: no database access."""
    usable = [c for c in changes if c.has_figures and c.not_counted_reason is None]
    found: list[SuspiciousBackup] = []
    for change in usable:
        if now - change.snapshot_time > ALARM_WINDOW or (change.changed_bytes or 0) < limits.min_changed_bytes:
            continue
        earlier = [
            c for c in usable if change.snapshot_time - BASELINE_MAX_WINDOW <= c.snapshot_time < change.snapshot_time
        ]
        baseline = [c for c in earlier if c.snapshot_time >= change.snapshot_time - BASELINE_WINDOW]
        if len(baseline) < MIN_BASELINE_BACKUPS:
            baseline = earlier[-MIN_BASELINE_BACKUPS:]
        rates = [r for r in (_per_day(c) for c in baseline) if r is not None]
        ratios = [r for r in (_ratio(c) for c in baseline) if r is not None]
        rate = _per_day(change)
        ratio = _ratio(change)
        if rate is None or ratio is None or len(rates) < MIN_BASELINE_BACKUPS:
            continue
        baseline_rate = statistics.median(rates)
        baseline_ratio = statistics.median(ratios) if len(ratios) >= MIN_BASELINE_BACKUPS else None
        signals = []
        if rate >= limits.factor * baseline_rate:
            signals.append(SIGNAL_VOLUME)
        if (
            baseline_ratio is not None
            and ratio >= INCOMPRESSIBLE_RATIO
            and baseline_ratio <= BASELINE_COMPRESSIBLE_RATIO
        ):
            signals.append(SIGNAL_INCOMPRESSIBLE)
        if signals:
            found.append(
                SuspiciousBackup(
                    snapshot_time=change.snapshot_time,
                    signals=signals,
                    changed_bytes=change.changed_bytes or 0,
                    changed_bytes_per_day=round(rate),
                    baseline_bytes_per_day=round(baseline_rate),
                    factor=round(rate / baseline_rate, 1) if baseline_rate > 0 else None,
                    compression_ratio=round(ratio, 3),
                    baseline_compression_ratio=round(baseline_ratio, 3) if baseline_ratio is not None else 0.0,
                )
            )
    return found


def compute_anomalies(db: Session, groups: list[BackupGroup], now: datetime) -> dict[uuid.UUID, GroupAnomaly]:
    """Anomalies of the current, non-copy groups among `groups`, keyed by group
    id. Groups without any suspicious backup in the alarm window are missing."""
    current = [g for g in groups if g.superseded_at is None and g.removed_from_pbs_at is None]
    if not current:
        return {}
    copies = copy_group_ids(db, current)
    current = [g for g in current if g.id not in copies]
    days = (ALARM_WINDOW + BASELINE_MAX_WINDOW).days + 1
    rates = compute_change_rates(db, current, now, days=days)
    limits = thresholds(db)
    acceptances: dict[tuple[uuid.UUID, datetime], ChangeAnomalyAcceptance] = {}
    for row in (
        db.query(ChangeAnomalyAcceptance)
        .filter(ChangeAnomalyAcceptance.backup_group_id.in_([g.id for g in current]))
        .order_by(ChangeAnomalyAcceptance.created_at)
        .all()
    ):
        acceptances.setdefault((row.backup_group_id, row.snapshot_time), row)

    result: dict[uuid.UUID, GroupAnomaly] = {}
    for group in current:
        changes = rates[group.id].snapshots
        suspicious = check_backups(changes, now, limits)
        if not suspicious:
            continue
        for backup in suspicious:
            backup.accepted = acceptances.get((group.id, backup.snapshot_time))
        anomaly = GroupAnomaly(group=group, backups=suspicious, open=[b for b in suspicious if b.accepted is None])
        if anomaly.open:
            first = anomaly.open[0].snapshot_time
            before = [c for c in changes if c.snapshot_time < first and c.listed]
            anomaly.last_good_snapshot_time = before[-1].snapshot_time if before else None
        result[group.id] = anomaly
    return result


def visible_anomalies(
    db: Session, visible: set[uuid.UUID] | None, now: datetime
) -> list[tuple[GroupAnomaly, uuid.UUID | None]]:
    """Every anomaly the caller may see, with the workload's effective customer."""
    assignments = {a.datastore_id: a for a in db.query(DatastoreCustomerAssignment).all()}
    groups = db.query(BackupGroup).filter_by(superseded_at=None, removed_from_pbs_at=None).all()
    scoped = []
    for group in groups:
        customer_id = effective_group_customer_id(group, assignments.get(group.datastore_id))
        if visible is None or customer_id in visible:
            scoped.append((group, customer_id))
    customers = {g.id: c for g, c in scoped}
    anomalies = compute_anomalies(db, [g for g, _ in scoped], now)
    return [(a, customers[gid]) for gid, a in anomalies.items()]
