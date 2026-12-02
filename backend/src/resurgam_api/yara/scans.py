"""YARA scans (ADR 0036 §4-§6): queueing, verdicts, the last clean backup, the
automatic triggers and the sweep. Nothing here commits; callers do."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from resurgam_api.inventory.change_anomaly import compute_anomalies
from resurgam_api.inventory.change_rate import _LISTED_TOLERANCE
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.pve import PveCluster
from resurgam_api.models.yara import (
    FINISHED_SCAN_STATUSES,
    YaraHitAcceptance,
    YaraRuleset,
    YaraScan,
    YaraScanHit,
    YaraScanStatus,
    YaraScanWorkload,
    YaraSettings,
)
from resurgam_api.restore_test.lab_readiness import LAB_AGENT_RECENT_WINDOW
from resurgam_api.yara.rules import active_ruleset, get_settings

logger = logging.getLogger("resurgam_api.yara")

PROGRESS_TIMEOUT = timedelta(minutes=30)
QUEUE_TIMEOUT = timedelta(days=7)
TEARDOWN_BACKOFF_MAX = timedelta(minutes=15)
TEARDOWN_MAX_ATTEMPTS = 10
SCHEDULE_INTERVAL = timedelta(hours=20)
# Volume report reasons that leave part of the backup unchecked.
INCOMPLETE_VOLUME_REASONS = frozenset(
    {"encrypted", "unsupported", "mount_failed", "lvm_unreadable", "lvm_activation_failed"}
)
TRIGGER_RANK = {"anomaly": 0, "manual": 1, "schedule": 2}


class ScanError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


# --- readiness ------------------------------------------------------------------


def cluster_problems(cluster: PveCluster | None, *, now: datetime | None = None) -> list[str]:
    """What the scan cluster still lacks (same prerequisites as Disk Mounts)."""
    if cluster is None:
        return ["scan_cluster_missing"]
    now = now or datetime.now(UTC)
    problems = []
    if cluster.disabled:
        problems.append("cluster_disabled")
    if cluster.lab_agent_token_hash is None:
        problems.append("agent_token_missing")
    elif cluster.lab_agent_last_seen_at is None or now - cluster.lab_agent_last_seen_at > LAB_AGENT_RECENT_WINDOW:
        problems.append("agent_not_seen")
    if not cluster.lab_snippet_storage_id:
        problems.append("snippet_storage_missing")
    if cluster.disk_mount_helper_template_vmid is None:
        problems.append("helper_template_missing")
    return problems


def scan_cluster(db: Session, settings: YaraSettings) -> PveCluster | None:
    return db.get(PveCluster, settings.scan_cluster_id) if settings.scan_cluster_id else None


# --- queueing -------------------------------------------------------------------


def open_scan_for(db: Session, snapshot_id: uuid.UUID) -> YaraScan | None:
    return (
        db.query(YaraScan)
        .filter(YaraScan.backup_snapshot_id == snapshot_id)
        .filter(YaraScan.status.in_([YaraScanStatus.QUEUED.value, YaraScanStatus.RUNNING.value]))
        .first()
    )


def queue_scan(
    db: Session,
    group: BackupGroup,
    snapshot: BackupSnapshot,
    *,
    trigger: str,
    user_id: uuid.UUID | None = None,
    full_scan: bool = False,
    now: datetime | None = None,
) -> YaraScan:
    """Queues a scan of one VM backup on the configured scan cluster. Raises
    ScanError when scanning is not set up, the backup is no VM backup, or a scan
    of it is already queued or running."""
    now = now or datetime.now(UTC)
    if group.backup_type != "vm":
        raise ScanError(
            "yara_unsupported_backup_type",
            "Malware scans need a VM backup (disk images). Container and host backups are not scanned yet.",
            400,
        )
    settings = get_settings(db)
    cluster = scan_cluster(db, settings)
    problems = [p for p in cluster_problems(cluster, now=now) if p != "agent_not_seen"]
    if problems:
        raise ScanError(
            "yara_not_configured",
            "Malware scanning is not set up (" + ", ".join(problems) + "). A platform admin picks a scan cluster "
            "that is ready for Disk Mounts under Reporting -> Malware scan.",
        )
    ruleset = active_ruleset(db)
    if ruleset is None or not ruleset.sources:
        raise ScanError(
            "yara_no_rules", "There are no YARA rules yet. A platform admin loads YARA Forge or uploads rules."
        )
    if open_scan_for(db, snapshot.id) is not None:
        raise ScanError("yara_scan_exists", "A scan of this backup is already queued or running.")
    scan = YaraScan(
        id=uuid.uuid4(),
        backup_group_id=group.id,
        backup_snapshot_id=snapshot.id,
        snapshot_time=snapshot.snapshot_time,
        pve_cluster_id=cluster.id,
        target_node=cluster.lab_agent_node,
        ruleset_id=ruleset.id,
        trigger=trigger,
        full_scan=full_scan,
        requested_by_user_id=user_id,
        status=YaraScanStatus.QUEUED.value,
        progress={},
        volumes=[],
        error_samples=[],
        mapped_devices=[],
        data_devices=[],
        created_at=now,
    )
    db.add(scan)
    db.flush()
    return scan


def record_audit(
    db: Session,
    scan: YaraScan,
    action: str,
    *,
    actor_user_id: uuid.UUID | None,
    detail: dict | None = None,
    correlation_id: str | None = None,
) -> None:
    group = db.get(BackupGroup, scan.backup_group_id)
    from resurgam_api.inventory.workload_label import workload_label

    db.add(
        AuditEvent(
            actor_user_id=actor_user_id,
            action=action,
            target_type="yara_scan",
            target_id=scan.id,
            correlation_id=correlation_id,
            detail={
                "workload": workload_label(group) if group else None,
                "backup_group_id": str(scan.backup_group_id),
                "snapshot_time": scan.snapshot_time.isoformat(),
                "trigger": scan.trigger,
                **(detail or {}),
            },
        )
    )


# --- verdicts -------------------------------------------------------------------


def acceptance_keys(db: Session, group_ids: list[uuid.UUID]) -> dict[tuple, YaraHitAcceptance]:
    """(group id, path, namespace, rule) -> the first acceptance."""
    if not group_ids:
        return {}
    keys: dict[tuple, YaraHitAcceptance] = {}
    for row in (
        db.query(YaraHitAcceptance)
        .filter(YaraHitAcceptance.backup_group_id.in_(group_ids))
        .order_by(YaraHitAcceptance.created_at)
        .all()
    ):
        keys.setdefault((row.backup_group_id, row.path, row.namespace, row.rule), row)
    return keys


def hit_key(scan: YaraScan, hit: YaraScanHit) -> tuple:
    return (scan.backup_group_id, hit.path, hit.namespace, hit.rule)


def unchecked_volumes(scan: YaraScan) -> list[dict]:
    return [v for v in scan.volumes or [] if not v.get("mounted") and v.get("reason") in INCOMPLETE_VOLUME_REASONS]


def verdict(scan: YaraScan, open_hits: int) -> str | None:
    """hits | clean | incomplete for a completed scan, else None."""
    if scan.status != YaraScanStatus.COMPLETED.value:
        return None
    if open_hits:
        return "hits"
    if not scan.complete or unchecked_volumes(scan):
        return "incomplete"
    return "clean"


def open_hit_counts(db: Session, scans: list[YaraScan]) -> dict[uuid.UUID, tuple[int, int]]:
    """scan id -> (open hits, all hits)."""
    if not scans:
        return {}
    by_id = {s.id: s for s in scans}
    accepted = acceptance_keys(db, list({s.backup_group_id for s in scans}))
    counts = {s.id: [0, 0] for s in scans}
    for hit in db.query(YaraScanHit).filter(YaraScanHit.scan_id.in_(list(by_id))).all():
        entry = counts[hit.scan_id]
        entry[1] += 1
        if hit_key(by_id[hit.scan_id], hit) not in accepted:
            entry[0] += 1
    return {k: (v[0], v[1]) for k, v in counts.items()}


@dataclass
class WorkloadScanState:
    group_id: uuid.UUID
    # The completed scan of the newest backup that has one.
    latest: YaraScan | None
    latest_verdict: str | None
    latest_open_hits: int
    last_clean_snapshot_time: datetime | None
    scheduled: bool
    active: YaraScan | None


def workload_states(db: Session, groups: list[BackupGroup]) -> dict[uuid.UUID, WorkloadScanState]:
    """Per group: its newest completed scan with the verdict, the last clean
    backup PBS still lists, whether it is scheduled, and a queued/running scan."""
    if not groups:
        return {}
    ids = [g.id for g in groups]
    scans = (
        db.query(YaraScan)
        .filter(YaraScan.backup_group_id.in_(ids))
        .order_by(YaraScan.snapshot_time.desc(), YaraScan.created_at.desc())
        .all()
    )
    completed = [s for s in scans if s.status == YaraScanStatus.COMPLETED.value]
    counts = open_hit_counts(db, completed)
    scheduled = {
        row.backup_group_id for row in db.query(YaraScanWorkload).filter(YaraScanWorkload.backup_group_id.in_(ids))
    }
    snapshots = (
        {
            s.id: s
            for s in db.query(BackupSnapshot)
            .filter(BackupSnapshot.id.in_([s.backup_snapshot_id for s in completed]))
            .all()
        }
        if completed
        else {}
    )
    by_group = {g.id: g for g in groups}
    states: dict[uuid.UUID, WorkloadScanState] = {}
    for gid in ids:
        mine = [s for s in completed if s.backup_group_id == gid]
        latest = mine[0] if mine else None
        group = by_group[gid]
        last_clean = None
        for scan in mine:
            if verdict(scan, counts[scan.id][0]) != "clean":
                continue
            snapshot = snapshots.get(scan.backup_snapshot_id)
            if snapshot is None or group.last_synced_at is None or snapshot.last_synced_at is None:
                continue
            if snapshot.last_synced_at >= group.last_synced_at - _LISTED_TOLERANCE:
                last_clean = scan.snapshot_time
                break
        active = next((s for s in scans if s.backup_group_id == gid and s.status not in FINISHED_SCAN_STATUSES), None)
        states[gid] = WorkloadScanState(
            group_id=gid,
            latest=latest,
            latest_verdict=verdict(latest, counts[latest.id][0]) if latest else None,
            latest_open_hits=counts[latest.id][0] if latest else 0,
            last_clean_snapshot_time=last_clean,
            scheduled=gid in scheduled,
            active=active,
        )
    return states


# --- automatic triggers -----------------------------------------------------------


def in_window(settings: YaraSettings, now_local_hour: int) -> bool:
    start, end = settings.window_start_hour, settings.window_end_hour
    if start == end:
        return True
    if start < end:
        return start <= now_local_hour < end
    return now_local_hour >= start or now_local_hour < end


def _scanned_with(db: Session, snapshot_id: uuid.UUID, ruleset: YaraRuleset) -> bool:
    return (
        db.query(YaraScan.id)
        .filter(YaraScan.backup_snapshot_id == snapshot_id, YaraScan.ruleset_id == ruleset.id)
        .first()
        is not None
    )


def _snapshot_at(db: Session, group_id: uuid.UUID, when: datetime) -> BackupSnapshot | None:
    return db.query(BackupSnapshot).filter_by(backup_group_id=group_id, snapshot_time=when).one_or_none()


def auto_queue(db: Session, *, now: datetime | None = None, local_hour: int | None = None) -> list[YaraScan]:
    """Queues the anomaly scans and the due scheduled scans (ADR 0036 §4)."""
    now = now or datetime.now(UTC)
    local_hour = datetime.now().hour if local_hour is None else local_hour
    settings = get_settings(db)
    cluster = scan_cluster(db, settings)
    ruleset = active_ruleset(db)
    if (
        ruleset is None
        or not ruleset.sources
        or [p for p in cluster_problems(cluster, now=now) if p != "agent_not_seen"]
    ):
        return []
    queued: list[YaraScan] = []

    def add(group: BackupGroup, snapshot: BackupSnapshot, trigger: str) -> None:
        if _scanned_with(db, snapshot.id, ruleset) or open_scan_for(db, snapshot.id) is not None:
            return
        scan = queue_scan(db, group, snapshot, trigger=trigger, now=now)
        record_audit(db, scan, "yara_scan_queued", actor_user_id=None)
        queued.append(scan)

    if settings.scan_on_anomaly:
        groups = db.query(BackupGroup).filter_by(superseded_at=None, removed_from_pbs_at=None, backup_type="vm").all()
        for anomaly in compute_anomalies(db, groups, now).values():
            if not anomaly.open:
                continue
            times = [anomaly.open[0].snapshot_time]
            if anomaly.last_good_snapshot_time is not None:
                times.append(anomaly.last_good_snapshot_time)
            for when in times:
                snapshot = _snapshot_at(db, anomaly.group.id, when)
                if snapshot is not None:
                    add(anomaly.group, snapshot, "anomaly")

    if in_window(settings, local_hour):
        for row in db.query(YaraScanWorkload).all():
            group = db.get(BackupGroup, row.backup_group_id)
            if group is None or group.superseded_at or group.removed_from_pbs_at or group.backup_type != "vm":
                continue
            recent = (
                db.query(YaraScan.id)
                .filter(
                    YaraScan.backup_group_id == group.id,
                    YaraScan.trigger == "schedule",
                    YaraScan.created_at >= now - SCHEDULE_INTERVAL,
                )
                .first()
            )
            if recent is not None:
                continue
            newest = (
                db.query(BackupSnapshot)
                .filter(BackupSnapshot.backup_group_id == group.id)
                .filter(BackupSnapshot.last_synced_at >= (group.last_synced_at or now) - _LISTED_TOLERANCE)
                .order_by(BackupSnapshot.snapshot_time.desc())
                .first()
            )
            if newest is not None:
                add(group, newest, "schedule")
    return queued


# --- lifecycle ------------------------------------------------------------------


def has_resources(scan: YaraScan) -> bool:
    return bool(scan.helper_vmid is not None or scan.mapped_devices or scan.data_devices or scan.snippet_volume)


def finish(
    scan: YaraScan,
    status: str,
    *,
    error: str | None = None,
    cleaned_up: bool = True,
    now: datetime | None = None,
) -> None:
    now = now or datetime.now(UTC)
    scan.status = status
    scan.finished_at = now
    if error is not None:
        scan.error = error[:4000]
    if not cleaned_up and has_resources(scan):
        scan.teardown_state = "pending"
        scan.next_teardown_attempt_at = now
    elif has_resources(scan):
        scan.teardown_state = "done"


def teardown_failed(scan: YaraScan, error: str, *, now: datetime | None = None) -> bool:
    """Records a failed teardown; True when RESURGAM gives up (manual cleanup)."""
    now = now or datetime.now(UTC)
    scan.teardown_attempts += 1
    scan.teardown_error = error[:4000]
    if scan.teardown_attempts >= TEARDOWN_MAX_ATTEMPTS:
        scan.teardown_state = "done"
        scan.next_teardown_attempt_at = None
        return True
    backoff = min(timedelta(minutes=2 ** (scan.teardown_attempts - 1)), TEARDOWN_BACKOFF_MAX)
    scan.next_teardown_attempt_at = now + backoff
    return False


def sweep(db: Session, *, now: datetime | None = None) -> list[tuple[uuid.UUID, str]]:
    """Running scans without progress for 30 minutes fail (with a teardown of
    whatever was recorded); queued scans older than 7 days fail."""
    now = now or datetime.now(UTC)
    changes: list[tuple[uuid.UUID, str]] = []
    for scan in (
        db.query(YaraScan)
        .filter(YaraScan.status.in_([YaraScanStatus.QUEUED.value, YaraScanStatus.RUNNING.value]))
        .with_for_update(skip_locked=True)
        .all()
    ):
        if scan.status == YaraScanStatus.RUNNING.value:
            last = scan.last_progress_at or scan.claimed_at or scan.created_at
            if now - last > PROGRESS_TIMEOUT:
                finish(
                    scan,
                    YaraScanStatus.FAILED.value,
                    error="The lab agent stopped reporting progress (agent restarted or the node is unreachable).",
                    cleaned_up=False,
                    now=now,
                )
                record_audit(db, scan, "yara_scan_failed", actor_user_id=None, detail={"reason": "no_progress"})
                changes.append((scan.id, "no_progress"))
        elif now - scan.created_at > QUEUE_TIMEOUT:
            finish(
                scan,
                YaraScanStatus.FAILED.value,
                error="No lab agent picked up this scan within 7 days.",
                now=now,
            )
            record_audit(db, scan, "yara_scan_failed", actor_user_id=None, detail={"reason": "not_claimed"})
            changes.append((scan.id, "not_claimed"))
    return changes


def failed_in_last_day(db: Session, now: datetime) -> int:
    return (
        db.query(func.count(YaraScan.id))
        .filter(YaraScan.status == YaraScanStatus.FAILED.value, YaraScan.finished_at >= now - timedelta(days=1))
        .scalar()
        or 0
    )
