import uuid
from datetime import UTC, datetime, timedelta
from enum import Enum

from sqlalchemy import func
from sqlalchemy.orm import Session

from resurgam_api.api.v1.datastores import get_datastore_assignment
from resurgam_api.auth.scope import effective_group_customer_id
from resurgam_api.instant_recovery import lifecycle as ir_lifecycle
from resurgam_api.inventory.backup_gaps import compute_guest_gaps, compute_offsite_gaps
from resurgam_api.inventory.change_anomaly import visible_anomalies
from resurgam_api.inventory.offsite import OffsiteStatus, lag_thresholds, offsite_severity
from resurgam_api.inventory.protection import evaluate_protection_status
from resurgam_api.inventory.snapshot_removal import RemovalKind, suspicious_removals
from resurgam_api.inventory.usage import (
    FORECAST_CRITICAL_DAYS,
    FORECAST_WARNING_DAYS,
    compute_capacity_forecast,
    load_daily_peaks,
)
from resurgam_api.inventory.workload_label import workload_label
from resurgam_api.models.datastore import Datastore
from resurgam_api.models.encryption_key import EncryptionKey
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot, ProtectionPolicy, ProtectionStatus
from resurgam_api.models.pbs import PbsInstance
from resurgam_api.models.pve import PveCluster
from resurgam_api.models.restore import RestorePlan, RestorePlanExecutionStatus, RestorePlanMethod
from resurgam_api.models.tenancy import Customer
from resurgam_api.models.usage import UsageMeasurement
from resurgam_api.schemas.alarm import AlarmOut

# Same thresholds as the frontend's Capacity & Trends page
# (usagePercentTone) — kept in sync deliberately, not derived from a
# shared constant, since there is no shared config layer between the two
# yet.
_USAGE_WARNING_PERCENT = 80.0
_USAGE_CRITICAL_PERCENT = 95.0


class AlarmType(str, Enum):
    """Not from the manifest by name, but the underlying signals are —
    manifest §9.2's Dashboard names "überfällige Backups" (protection
    alarms) and "Datastore-Auslastung" (usage alarms) explicitly.
    Instance-unreachable and task-failure signals are deliberately not
    included here: both are already visible inline (PBS Instances page's
    health badge; task history's own status column), so a duplicate
    alarm would just restate what's already shown, not add a signal.
    """

    PROTECTION_CRITICAL = "protection_critical"
    PROTECTION_WARNING = "protection_warning"
    DATASTORE_USAGE_CRITICAL = "datastore_usage_critical"
    DATASTORE_USAGE_WARNING = "datastore_usage_warning"
    # Capacity forecast: at the last 30 days' net growth the datastore is full
    # in <= 14 / <= 30 days. Only raised when it is more severe than the
    # usage alarm above for the same datastore, which would otherwise say
    # the same thing twice.
    DATASTORE_FULL_SOON_CRITICAL = "datastore_full_soon_critical"
    DATASTORE_FULL_SOON_WARNING = "datastore_full_soon_warning"
    # Instant Recovery (ADR 0030 §6): a VM still runs from its backup after the
    # cluster's `instant_recovery_alarm_hours`; the overlay storage is 80 % full;
    # a failed Instant Recovery left a VM, overlays or mappings behind; a VM is
    # paused because its backup can't be read.
    INSTANT_RECOVERY_RUNNING_LONG = "instant_recovery_running_long"
    INSTANT_RECOVERY_OVERLAY_STORAGE = "instant_recovery_overlay_storage"
    INSTANT_RECOVERY_FAILED = "instant_recovery_failed"
    INSTANT_RECOVERY_INTERRUPTED = "instant_recovery_interrupted"
    # Backup encryption (ADR 0031): a group's newest backup uses a different key
    # than the one before it (or switched between encrypted and unencrypted).
    BACKUP_KEY_CHANGED = "backup_key_changed"
    # ADR 0031 stage 2: current backups use a key that is not in the key store;
    # a stored key has no confirmed copy outside RESURGAM.
    ENCRYPTION_KEY_MISSING = "encryption_key_missing"
    ENCRYPTION_KEY_COPY_UNCONFIRMED = "encryption_key_copy_unconfirmed"
    # ADR 0032: 3-2-1 gaps. One alarm per PVE cluster / per source datastore
    # and customer, not per VM, so a missing sync job doesn't flood the list.
    GUEST_NOT_BACKED_UP = "guest_not_backed_up"
    OFFSITE_COPY_MISSING = "offsite_copy_missing"
    OFFSITE_COPY_LAGGING_CRITICAL = "offsite_copy_lagging_critical"
    OFFSITE_COPY_LAGGING_WARNING = "offsite_copy_lagging_warning"
    OFFSITE_COPY_GAP = "offsite_copy_gap"
    # ADR 0035: a workload's backups changed far more than usual and/or stopped
    # compressing (possible ransomware). One per workload.
    CHANGE_ANOMALY_CRITICAL = "change_anomaly_critical"
    CHANGE_ANOMALY_WARNING = "change_anomaly_warning"
    YARA_HITS = "yara_hits"
    # ADR 0040: backups deleted from PBS that prune doesn't explain. One per
    # datastore and customer, so a deleted namespace doesn't flood the list.
    SNAPSHOT_REMOVAL_CRITICAL = "snapshot_removal_critical"
    SNAPSHOT_REMOVAL_WARNING = "snapshot_removal_warning"
    # ADR 0041: a RESURGAM-managed job was changed, deleted or switched off
    # on PVE/PBS. Critical when the backup job itself is gone or off.
    BACKUP_PLAN_DRIFT_CRITICAL = "backup_plan_drift_critical"
    BACKUP_PLAN_DRIFT_WARNING = "backup_plan_drift_warning"
    # PVE 9.3 token policy: RESURGAM's API token for a PVE cluster or PBS
    # instance expires in <= 30 / <= 7 days, or has expired. Platform admins only.
    API_TOKEN_EXPIRING_WARNING = "api_token_expiring_warning"
    API_TOKEN_EXPIRING_CRITICAL = "api_token_expiring_critical"
    API_TOKEN_EXPIRED = "api_token_expired"
    # ADR 0037 §5: auto-extend is on for a PVE cluster but its last check failed.
    API_TOKEN_AUTO_EXTEND_FAILED = "api_token_auto_extend_failed"


class AlarmSeverity(str, Enum):
    CRITICAL = "critical"
    WARNING = "warning"


def _protection_alarms(db: Session, visible: set[uuid.UUID] | None) -> list[AlarmOut]:
    alarms: list[AlarmOut] = []
    # A superseded generation (a reused VMID's frozen prior identity)
    # keeps whatever protection_policy_id it had before it closed --
    # without this filter it would raise a permanent, never-resolvable
    # "overdue backup" alarm forever.
    groups = (
        db.query(BackupGroup)
        .filter(BackupGroup.protection_policy_id.isnot(None), BackupGroup.superseded_at.is_(None))
        .all()
    )

    for group in groups:
        policy = db.get(ProtectionPolicy, group.protection_policy_id)
        snapshot_count = db.query(BackupSnapshot).filter_by(backup_group_id=group.id, removed_from_pbs_at=None).count()
        status = evaluate_protection_status(policy, group, snapshot_count)
        if status not in (ProtectionStatus.CRITICAL, ProtectionStatus.WARNING):
            continue

        assignment = get_datastore_assignment(db, group.datastore_id)
        customer_id = effective_group_customer_id(group, assignment)
        if visible is not None and customer_id not in visible:
            continue

        alarm_type = (
            AlarmType.PROTECTION_CRITICAL if status == ProtectionStatus.CRITICAL else AlarmType.PROTECTION_WARNING
        )
        severity = AlarmSeverity.CRITICAL if status == ProtectionStatus.CRITICAL else AlarmSeverity.WARNING
        label = group.resolved_name or f"{group.backup_type}/{group.backup_id}"
        alarms.append(
            AlarmOut(
                type=alarm_type.value,
                severity=severity.value,
                customer_id=customer_id,
                message=f"{label}: protection status {status.value}",
                entity_type="backup_group",
                entity_id=group.id,
            )
        )
    return alarms


def _usage_alarms(db: Session, visible: set[uuid.UUID] | None, now: datetime) -> list[AlarmOut]:
    alarms: list[AlarmOut] = []
    datastores = db.query(Datastore).all()

    for datastore in datastores:
        assignment = get_datastore_assignment(db, datastore.id)
        customer_id = assignment.customer_id if assignment else None
        if visible is not None and customer_id not in visible:
            continue

        latest = (
            db.query(UsageMeasurement)
            .filter_by(datastore_id=datastore.id)
            .order_by(UsageMeasurement.captured_at.desc())
            .first()
        )
        if latest is None or not latest.total_bytes:
            continue
        percent = latest.used_bytes / latest.total_bytes * 100

        usage_rank = 0
        if percent >= _USAGE_CRITICAL_PERCENT:
            usage_rank = 2
            alarm_type, severity = AlarmType.DATASTORE_USAGE_CRITICAL, AlarmSeverity.CRITICAL
        elif percent >= _USAGE_WARNING_PERCENT:
            usage_rank = 1
            alarm_type, severity = AlarmType.DATASTORE_USAGE_WARNING, AlarmSeverity.WARNING

        if usage_rank:
            alarms.append(
                AlarmOut(
                    type=alarm_type.value,
                    severity=severity.value,
                    customer_id=customer_id,
                    message=(
                        f"{datastore.name}: local S3 cache filesystem {round(percent, 1)}% used"
                        if datastore.is_s3
                        else f"{datastore.name}: {round(percent, 1)}% used"
                    ),
                    entity_type="datastore",
                    entity_id=datastore.id,
                )
            )
        if usage_rank == 2 or datastore.is_s3:
            # No "full in N days" for S3 (ADR 0033): the bucket has no fixed
            # size, and the cache's own growth says nothing about it.
            continue

        forecast = compute_capacity_forecast(load_daily_peaks(db, datastore.id, now), latest.available_bytes, now)
        if forecast.days_until_full is None or forecast.days_until_full > FORECAST_WARNING_DAYS:
            continue
        if forecast.days_until_full <= FORECAST_CRITICAL_DAYS:
            forecast_rank, alarm_type, severity = 2, AlarmType.DATASTORE_FULL_SOON_CRITICAL, AlarmSeverity.CRITICAL
        else:
            forecast_rank, alarm_type, severity = 1, AlarmType.DATASTORE_FULL_SOON_WARNING, AlarmSeverity.WARNING
        if forecast_rank <= usage_rank:
            continue
        alarms.append(
            AlarmOut(
                type=alarm_type.value,
                severity=severity.value,
                customer_id=customer_id,
                message=(
                    f"{datastore.name}: full in about {max(round(forecast.days_until_full), 0)} days at "
                    f"+{_format_bytes(forecast.growth_bytes_per_day or 0)}/day ({round(percent, 1)}% used)"
                ),
                entity_type="datastore",
                entity_id=datastore.id,
            )
        )
    return alarms


def _format_bytes(value: int) -> str:
    """Same units as the frontend's `formatBytes` (1024-based, "GB"), so the
    alarm text and the Capacity & Trends page show the same figure."""
    size = float(abs(value))
    units = ("B", "KB", "MB", "GB", "TB")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    formatted = f"{size:.0f} {units[index]}" if index == 0 else f"{size:.1f} {units[index]}"
    return f"-{formatted}" if value < 0 else formatted


def _instant_recovery_alarms(db: Session, visible: set[uuid.UUID] | None, now: datetime) -> list[AlarmOut]:
    alarms: list[AlarmOut] = []
    plans = (
        db.query(RestorePlan)
        .filter(
            RestorePlan.method == RestorePlanMethod.INSTANT.value,
            RestorePlan.execution_status.in_(
                [*ir_lifecycle.RUNNING_FROM_BACKUP_STATUSES, RestorePlanExecutionStatus.FAILED.value]
            ),
        )
        .all()
    )
    for plan in plans:
        if visible is not None and plan.customer_id not in visible:
            continue
        label = f"{plan.temp_name} (VM {plan.target_vmid})"

        def add(alarm_type: AlarmType, severity: AlarmSeverity, message: str, plan=plan) -> None:
            alarms.append(
                AlarmOut(
                    type=alarm_type.value,
                    severity=severity.value,
                    customer_id=plan.customer_id,
                    message=message,
                    entity_type="restore_plan",
                    entity_id=plan.id,
                )
            )

        if plan.execution_status == RestorePlanExecutionStatus.FAILED.value:
            if plan.ir_vm_created or plan.ir_mapped_devices:
                add(
                    AlarmType.INSTANT_RECOVERY_FAILED,
                    AlarmSeverity.CRITICAL,
                    f"{label}: Instant Recovery failed and left the VM or its backup mapping behind -- "
                    "check it, then Discard.",
                )
            continue

        if plan.ir_interrupted_since is not None:
            add(
                AlarmType.INSTANT_RECOVERY_INTERRUPTED,
                AlarmSeverity.CRITICAL,
                f"{label}: the VM is paused after a disk error -- open the Instant Recovery for what to do."
                if plan.ir_interruption_kind == "disk_error"
                else f"{label}: the VM can't read its backup from PBS and is paused. It continues by itself once PBS "
                "is reachable again.",
            )

        cluster = db.get(PveCluster, plan.pve_cluster_id)
        hours = cluster.instant_recovery_alarm_hours if cluster else 24
        if plan.ir_running_since is not None and plan.ir_running_since <= now - timedelta(hours=hours):
            running_for = int((now - plan.ir_running_since).total_seconds() // 3600)
            add(
                AlarmType.INSTANT_RECOVERY_RUNNING_LONG,
                AlarmSeverity.WARNING,
                f"{label}: runs from its backup for {running_for} h -- move it to storage or discard it.",
            )
        percent = ir_lifecycle.overlay_storage_percent(plan)
        if percent is not None and percent >= ir_lifecycle.OVERLAY_STORAGE_ALARM_PERCENT:
            add(
                AlarmType.INSTANT_RECOVERY_OVERLAY_STORAGE,
                AlarmSeverity.CRITICAL,
                f"{label}: the overlay storage on {plan.target_node} is {round(percent, 1)}% full -- when it is "
                "full the VM can't write any more. Move it to storage now.",
            )
    return alarms


def _short_fp(fingerprint: str | None) -> str:
    return ":".join(fingerprint.split(":")[:4]) + ":…" if fingerprint else "no key"


def _encryption_alarms(db: Session, visible: set[uuid.UUID] | None) -> list[AlarmOut]:
    """ADR 0031: the newest backup of a group was made with a different key
    (or without one) than the backup before it -- restoring older and newer
    backups then needs different keys. Only snapshots whose crypt mode is
    known (synced since migration 0071) take part."""
    ranked = (
        db.query(
            BackupSnapshot.backup_group_id.label("group_id"),
            BackupSnapshot.crypt_mode.label("crypt_mode"),
            BackupSnapshot.key_fingerprint.label("fingerprint"),
            func.row_number()
            .over(partition_by=BackupSnapshot.backup_group_id, order_by=BackupSnapshot.snapshot_time.desc())
            .label("rank"),
        )
        .join(BackupGroup, BackupGroup.id == BackupSnapshot.backup_group_id)
        .filter(BackupGroup.superseded_at.is_(None), BackupGroup.removed_from_pbs_at.is_(None))
        .subquery()
    )
    rows = db.query(ranked).filter(ranked.c.rank <= 2).all()
    newest: dict[uuid.UUID, dict[int, tuple[str | None, str | None]]] = {}
    for row in rows:
        newest.setdefault(row.group_id, {})[row.rank] = (row.crypt_mode, row.fingerprint)

    alarms: list[AlarmOut] = []
    for group_id, pair in newest.items():
        if 1 not in pair or 2 not in pair:
            continue
        (mode_new, fp_new), (mode_old, fp_old) = pair[1], pair[2]
        if mode_new is None or mode_old is None or fp_new == fp_old:
            continue
        group = db.get(BackupGroup, group_id)
        customer_id = effective_group_customer_id(group, get_datastore_assignment(db, group.datastore_id))
        if visible is not None and customer_id not in visible:
            continue
        label = group.resolved_name or f"{group.backup_type}/{group.backup_id}"
        alarms.append(
            AlarmOut(
                type=AlarmType.BACKUP_KEY_CHANGED.value,
                severity=AlarmSeverity.WARNING.value,
                customer_id=customer_id,
                message=(
                    f"{label}: the newest backup uses {_short_fp(fp_new)}, the one before used {_short_fp(fp_old)} "
                    "-- older and newer backups now need different keys to restore. Keep both keys."
                ),
                entity_type="backup_group",
                entity_id=group.id,
            )
        )
    return alarms


def _key_store_alarms(db: Session, visible: set[uuid.UUID] | None) -> list[AlarmOut]:
    """ADR 0031 stage 2. One `encryption_key_missing` alarm per datastore and
    missing key (not per backup group -- one missing key would otherwise raise
    hundreds), and for platform admins one `encryption_key_copy_unconfirmed`
    per stored key nobody confirmed a safe copy of."""
    stored = {row[0] for row in db.query(EncryptionKey.fingerprint)}
    rows = (
        db.query(BackupGroup.datastore_id, BackupSnapshot.key_fingerprint, func.count(func.distinct(BackupGroup.id)))
        .join(BackupGroup, BackupGroup.id == BackupSnapshot.backup_group_id)
        .filter(
            BackupSnapshot.key_fingerprint.isnot(None),
            BackupGroup.superseded_at.is_(None),
            BackupGroup.removed_from_pbs_at.is_(None),
        )
        .group_by(BackupGroup.datastore_id, BackupSnapshot.key_fingerprint)
        .all()
    )
    alarms: list[AlarmOut] = []
    for datastore_id, fingerprint, group_count in rows:
        if fingerprint.lower() in stored:
            continue
        assignment = get_datastore_assignment(db, datastore_id)
        customer_id = assignment.customer_id if assignment else None
        if visible is not None and customer_id not in visible:
            continue
        datastore = db.get(Datastore, datastore_id)
        alarms.append(
            AlarmOut(
                type=AlarmType.ENCRYPTION_KEY_MISSING.value,
                severity=AlarmSeverity.CRITICAL.value,
                customer_id=customer_id,
                message=(
                    f"{group_count} backup group(s) in datastore {datastore.name if datastore else datastore_id} "
                    f"are encrypted with key {_short_fp(fingerprint)}, which RESURGAM does not have -- they cannot "
                    "be indexed, browsed or restored here. Upload the key under Administration -> Encryption keys."
                ),
                entity_type="datastore",
                entity_id=datastore_id,
            )
        )
    if visible is None:
        for key in db.query(EncryptionKey).filter(EncryptionKey.copy_confirmed_at.is_(None)).all():
            name = f" ({key.label})" if key.label else ""
            alarms.append(
                AlarmOut(
                    type=AlarmType.ENCRYPTION_KEY_COPY_UNCONFIRMED.value,
                    severity=AlarmSeverity.WARNING.value,
                    customer_id=key.customer_id,
                    message=(
                        f"Encryption key {_short_fp(key.fingerprint)}{name}: no copy outside RESURGAM is confirmed. "
                        "Print the key sheet or download the keyfile, store it safely and confirm the copy."
                    ),
                    entity_type="encryption_key",
                    entity_id=key.id,
                )
            )
    return alarms


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _backup_gap_alarms(db: Session, visible: set[uuid.UUID] | None, now: datetime) -> list[AlarmOut]:
    alarms: list[AlarmOut] = []
    if visible is None:
        by_cluster: dict[uuid.UUID, list[str]] = {}
        for item in compute_guest_gaps(db, now):
            if item.exception is None:
                by_cluster.setdefault(item.gap.pve_cluster_id, []).append(
                    f"{item.gap.vmid}" + (f" ({item.gap.name})" if item.gap.name else "")
                )
        for cluster_id, guests in by_cluster.items():
            cluster = db.get(PveCluster, cluster_id)
            shown = ", ".join(guests[:5]) + (", ..." if len(guests) > 5 else "")
            alarms.append(
                AlarmOut(
                    type=AlarmType.GUEST_NOT_BACKED_UP.value,
                    severity=AlarmSeverity.WARNING.value,
                    customer_id=None,
                    message=(
                        f"{cluster.display_name if cluster else '?'}: {_plural(len(guests), 'guest')} "
                        f"in no enabled backup job: {shown}"
                    ),
                    entity_type="pve_cluster",
                    entity_id=cluster_id,
                )
            )

    warning_hours, critical_hours = lag_thresholds(db)
    # (alarm type, datastore, customer) -> workload labels
    buckets: dict[tuple[AlarmType, uuid.UUID, uuid.UUID | None], list[str]] = {}
    for gap in compute_offsite_gaps(db, visible, now):
        severity = offsite_severity(
            gap.status, gap.evaluation.lag_hours, warning_hours, critical_hours, dr_required=gap.evaluation.dr_required
        )
        if severity is None:
            continue
        if gap.status == OffsiteStatus.MISSING:
            alarm_type = AlarmType.OFFSITE_COPY_MISSING
        elif gap.status == OffsiteStatus.LAGGING:
            alarm_type = (
                AlarmType.OFFSITE_COPY_LAGGING_CRITICAL
                if severity == "critical"
                else AlarmType.OFFSITE_COPY_LAGGING_WARNING
            )
        else:
            alarm_type = AlarmType.OFFSITE_COPY_GAP
        group = gap.evaluation.group
        buckets.setdefault((alarm_type, group.datastore_id, gap.customer_id), []).append(
            group.resolved_name or f"{group.backup_type}/{group.backup_id}"
        )

    texts = {
        AlarmType.OFFSITE_COPY_MISSING: "no offsite copy arrived",
        AlarmType.OFFSITE_COPY_LAGGING_CRITICAL: f"offsite copy more than {critical_hours} h behind",
        AlarmType.OFFSITE_COPY_LAGGING_WARNING: f"offsite copy more than {warning_hours} h behind",
        AlarmType.OFFSITE_COPY_GAP: "no checked offsite copy (same PBS only, target not connected, or no sync job though the policy requires Sync/DR)",
    }
    for (alarm_type, datastore_id, customer_id), labels in buckets.items():
        datastore = db.get(Datastore, datastore_id)
        shown = ", ".join(sorted(labels)[:5]) + (", ..." if len(labels) > 5 else "")
        critical = alarm_type in (AlarmType.OFFSITE_COPY_MISSING, AlarmType.OFFSITE_COPY_LAGGING_CRITICAL)
        alarms.append(
            AlarmOut(
                type=alarm_type.value,
                severity=(AlarmSeverity.CRITICAL if critical else AlarmSeverity.WARNING).value,
                customer_id=customer_id,
                message=(
                    f"{datastore.name if datastore else '?'}: {_plural(len(labels), 'workload')} "
                    f"with {texts[alarm_type]}: {shown}"
                ),
                entity_type="datastore",
                entity_id=datastore_id,
            )
        )
    return alarms


def _change_anomaly_alarms(db: Session, visible: set[uuid.UUID] | None, now: datetime) -> list[AlarmOut]:
    """ADR 0035: one alarm per workload with suspicious backups not accepted yet."""
    alarms: list[AlarmOut] = []
    for anomaly, customer_id in visible_anomalies(db, visible, now):
        newest = anomaly.newest_open
        if newest is None:
            continue
        critical = anomaly.severity == "critical"
        label = anomaly.group.resolved_name or f"{anomaly.group.backup_type}/{anomaly.group.backup_id}"
        what = []
        if "volume" in newest.signals:
            what.append(
                f"{_format_bytes(newest.changed_bytes)} changed"
                + (f", {newest.factor}x the usual" if newest.factor is not None else ", usually nothing")
            )
        if "incompressible" in newest.signals:
            what.append(
                f"the data no longer compresses ({round(newest.compression_ratio * 100)} %, usually "
                f"{round(newest.baseline_compression_ratio * 100)} %)"
            )
        good = (
            f" Last backup before it: {anomaly.last_good_snapshot_time:%Y-%m-%d %H:%M} UTC."
            if anomaly.last_good_snapshot_time
            else ""
        )
        alarms.append(
            AlarmOut(
                type=(AlarmType.CHANGE_ANOMALY_CRITICAL if critical else AlarmType.CHANGE_ANOMALY_WARNING).value,
                severity=(AlarmSeverity.CRITICAL if critical else AlarmSeverity.WARNING).value,
                customer_id=customer_id,
                message=(
                    f"{label}: backup of {newest.snapshot_time:%Y-%m-%d %H:%M} UTC -- {' and '.join(what)}. "
                    f"Possible ransomware; check the guest, or accept it as a normal change.{good}"
                ),
                entity_type="backup_group",
                entity_id=anomaly.group.id,
            )
        )
    return alarms


_REMOVAL_PHRASES = {
    RemovalKind.NEWEST.value: "newest backup deleted",
    RemovalKind.PROTECTED.value: "protected backup deleted",
    RemovalKind.AGAINST_RETENTION.value: "deleted although the prune jobs keep it",
    RemovalKind.BULK.value: "many backups deleted at once",
    RemovalKind.GROUP_REMOVED.value: "all backups deleted",
}


def _snapshot_removal_alarms(db: Session, visible: set[uuid.UUID] | None) -> list[AlarmOut]:
    """ADR 0040: one alarm per datastore and customer with suspicious backup
    deletions not accepted yet."""
    by_scope: dict[tuple[uuid.UUID, uuid.UUID | None], list] = {}
    for entry in suspicious_removals(db, visible):
        if entry.open:
            by_scope.setdefault((entry.group.datastore_id, entry.customer_id), []).append(entry)
    if not by_scope:
        return []
    names = {d.id: d.name for d in db.query(Datastore).filter(Datastore.id.in_({k[0] for k in by_scope})).all()}
    alarms: list[AlarmOut] = []
    for (datastore_id, customer_id), entries in by_scope.items():
        critical = any(e.severity == "critical" for e in entries)
        entries.sort(key=lambda e: (e.severity != "critical", workload_label(e.group)))
        parts = []
        for entry in entries[:5]:
            kinds = []
            for snapshot in entry.open:
                phrase = _REMOVAL_PHRASES[snapshot.removal_kind]
                if phrase not in kinds:
                    kinds.append(phrase)
            parts.append(f"{workload_label(entry.group)} ({', '.join(kinds)})")
        more = f" and {_plural(len(entries) - 5, 'more workload')}" if len(entries) > 5 else ""
        count = sum(len(e.open) for e in entries)
        alarms.append(
            AlarmOut(
                type=(AlarmType.SNAPSHOT_REMOVAL_CRITICAL if critical else AlarmType.SNAPSHOT_REMOVAL_WARNING).value,
                severity=(AlarmSeverity.CRITICAL if critical else AlarmSeverity.WARNING).value,
                customer_id=customer_id,
                message=(
                    f"Datastore {names.get(datastore_id, '?')}: {_plural(count, 'backup')} deleted on PBS that "
                    f"prune doesn't explain -- {'; '.join(parts)}{more}. Check who deleted them, or accept the "
                    "deletion under Deleted backups."
                ),
                entity_type="datastore",
                entity_id=datastore_id,
            )
        )
    return alarms


_DRIFT_PHRASES = {"missing": "deleted", "disabled": "switched off", "changed": "changed"}
_JOB_NAMES = {"vzdump": "PVE backup job", "prune": "PBS prune job"}


def _backup_plan_alarms(db: Session, visible: set[uuid.UUID] | None) -> list[AlarmOut]:
    """ADR 0041: one alarm per backup plan whose managed jobs drifted."""
    from resurgam_api.api.v1.backup_plans import plan_severity
    from resurgam_api.models.backup_plan import BackupPlan, BackupPlanJob

    drifted = db.query(BackupPlanJob).filter(BackupPlanJob.drift_state.isnot(None)).all()
    by_plan: dict[uuid.UUID, list[BackupPlanJob]] = {}
    for job in drifted:
        by_plan.setdefault(job.plan_id, []).append(job)
    alarms = []
    for plan_id, jobs in by_plan.items():
        plan = db.get(BackupPlan, plan_id)
        if plan is None or (visible is not None and plan.customer_id not in visible):
            continue
        critical = plan_severity(jobs) == "critical"
        parts = []
        for job in sorted(jobs, key=lambda j: j.kind, reverse=True):
            what = _DRIFT_PHRASES[job.drift_state]
            fields = ", ".join(d["field"] for d in job.drift or [])
            parts.append(
                f"{_JOB_NAMES[job.kind]} {job.remote_id} {what}"
                + (f" ({fields})" if fields and job.drift_state == "changed" else "")
            )
        alarms.append(
            AlarmOut(
                type=(AlarmType.BACKUP_PLAN_DRIFT_CRITICAL if critical else AlarmType.BACKUP_PLAN_DRIFT_WARNING).value,
                severity=(AlarmSeverity.CRITICAL if critical else AlarmSeverity.WARNING).value,
                customer_id=plan.customer_id,
                message=(
                    f"Backup plan {plan.name}: {'; '.join(parts)} on PVE/PBS, outside RESURGAM. "
                    "Restore RESURGAM's version or adopt the change under Jobs -> Backup Plans."
                ),
                entity_type="backup_plan",
                entity_id=plan.id,
            )
        )
    return alarms


def _yara_alarms(db: Session, visible: set[uuid.UUID] | None) -> list[AlarmOut]:
    """ADR 0036: one critical alarm per workload whose newest scanned backup has
    YARA hits not accepted as false positives."""
    from resurgam_api.auth.scope import effective_group_customer_id
    from resurgam_api.models.datastore import DatastoreCustomerAssignment
    from resurgam_api.models.yara import YaraScan
    from resurgam_api.yara.scans import workload_states

    group_ids = [row[0] for row in db.query(YaraScan.backup_group_id).distinct()]
    if not group_ids:
        return []
    assignments = {a.datastore_id: a for a in db.query(DatastoreCustomerAssignment).all()}
    groups = []
    customers = {}
    for group in db.query(BackupGroup).filter(BackupGroup.id.in_(group_ids)).all():
        customer_id = effective_group_customer_id(group, assignments.get(group.datastore_id))
        if visible is None or customer_id in visible:
            groups.append(group)
            customers[group.id] = customer_id
    alarms: list[AlarmOut] = []
    states = workload_states(db, groups)
    for group in groups:
        state = states[group.id]
        if state.latest_verdict != "hits":
            continue
        label = group.resolved_name or f"{group.backup_type}/{group.backup_id}"
        clean = (
            f" Last clean backup: {state.last_clean_snapshot_time:%Y-%m-%d %H:%M} UTC."
            if state.last_clean_snapshot_time
            else " No clean backup is known."
        )
        alarms.append(
            AlarmOut(
                type=AlarmType.YARA_HITS.value,
                severity=AlarmSeverity.CRITICAL.value,
                customer_id=customers[group.id],
                message=(
                    f"{label}: the malware scan of the backup of {state.latest.snapshot_time:%Y-%m-%d %H:%M} UTC "
                    f"found {state.latest_open_hits} YARA hit(s). Check the files, or accept false positives.{clean}"
                ),
                entity_type="backup_group",
                entity_id=group.id,
            )
        )
    return alarms


API_TOKEN_WARNING_DAYS = 30
API_TOKEN_CRITICAL_DAYS = 7


def _api_token_alarms(db: Session, visible: set[uuid.UUID] | None, now: datetime) -> list[AlarmOut]:
    """One alarm per PVE cluster / PBS instance whose API token expires within
    30 days or has expired (platform admins only: connections have no customer).
    Disabled connections are skipped."""
    if visible is not None:
        return []
    alarms: list[AlarmOut] = []
    entries = [("PVE cluster", "pve_cluster", c) for c in db.query(PveCluster).filter(PveCluster.disabled.is_(False))]
    entries += [
        ("PBS instance", "pbs_instance", i) for i in db.query(PbsInstance).filter(PbsInstance.disabled.is_(False))
    ]
    for label, entity_type, entity in entries:
        expires_at = entity.api_token_expires_at
        if expires_at is None:
            continue
        left = expires_at - now
        when = f"{expires_at:%Y-%m-%d %H:%M} UTC"
        if left <= timedelta(0):
            alarm_type, severity = AlarmType.API_TOKEN_EXPIRED, AlarmSeverity.CRITICAL
            message = (
                f"The API token of {label} '{entity.display_name}' expired on {when}; RESURGAM can no longer reach it. "
                "Renew the token: edit the entry and let RESURGAM create a new one."
            )
        elif left <= timedelta(days=API_TOKEN_WARNING_DAYS):
            critical = left <= timedelta(days=API_TOKEN_CRITICAL_DAYS)
            alarm_type = AlarmType.API_TOKEN_EXPIRING_CRITICAL if critical else AlarmType.API_TOKEN_EXPIRING_WARNING
            severity = AlarmSeverity.CRITICAL if critical else AlarmSeverity.WARNING
            days = left.days
            in_text = "less than a day" if days == 0 else _plural(days, "day")
            message = (
                f"The API token of {label} '{entity.display_name}' expires in {in_text} ({when}). Renew it before "
                "then: edit the entry and let RESURGAM create a new token."
            )
        else:
            continue
        alarms.append(
            AlarmOut(
                type=alarm_type.value,
                severity=severity.value,
                customer_id=None,
                message=message,
                entity_type=entity_type,
                entity_id=entity.id,
            )
        )
    for cluster in db.query(PveCluster).filter(
        PveCluster.disabled.is_(False),
        PveCluster.api_token_auto_extend.is_(True),
        PveCluster.api_token_auto_extend_error.isnot(None),
    ):
        alarms.append(
            AlarmOut(
                type=AlarmType.API_TOKEN_AUTO_EXTEND_FAILED.value,
                severity=AlarmSeverity.WARNING.value,
                customer_id=None,
                message=(
                    f"RESURGAM could not extend the API token of PVE cluster '{cluster.display_name}': "
                    f"{cluster.api_token_auto_extend_error} The expiry alarms still apply; renew the token by hand "
                    "if needed."
                ),
                entity_type="pve_cluster",
                entity_id=cluster.id,
            )
        )
    return alarms


def _attach_customer_names(db: Session, alarms: list[AlarmOut]) -> None:
    """Every alarm carries a bare `customer_id` from the two collectors
    above; this resolves each to a display name + the three-letter
    match_code (the project's existing short reference for a customer,
    manifest-adjacent — see `Customer.match_code`) in one bulk query
    rather than one lookup per alarm.
    """
    customer_ids = {a.customer_id for a in alarms if a.customer_id is not None}
    if not customer_ids:
        return
    customers = {c.id: c for c in db.query(Customer).filter(Customer.id.in_(customer_ids)).all()}
    for alarm in alarms:
        customer = customers.get(alarm.customer_id) if alarm.customer_id else None
        if customer is not None:
            alarm.customer_name = customer.name
            alarm.customer_match_code = customer.match_code


def compute_alarms(db: Session, visible: set[uuid.UUID] | None) -> list[AlarmOut]:
    """Manifest §9.2's Dashboard alarm states: overdue/critical backups
    and datastore capacity — computed fresh on every call from already
    -synced data, never stored (same "computed on read" pattern as
    `evaluate_protection_status`/`compute_usage_changes`). `visible=None`
    means platform_admin (no filtering); otherwise each alarm's
    *effective* customer must be in `visible`, same scope rule as every
    other customer-scoped endpoint.
    """
    now = datetime.now(UTC)
    alarms = (
        _protection_alarms(db, visible)
        + _usage_alarms(db, visible, now)
        + _instant_recovery_alarms(db, visible, now)
        + _encryption_alarms(db, visible)
        + _key_store_alarms(db, visible)
        + _backup_gap_alarms(db, visible, now)
        + _change_anomaly_alarms(db, visible, now)
        + _snapshot_removal_alarms(db, visible)
        + _backup_plan_alarms(db, visible)
        + _yara_alarms(db, visible)
        + _api_token_alarms(db, visible, now)
    )
    _attach_customer_names(db, alarms)
    return alarms
