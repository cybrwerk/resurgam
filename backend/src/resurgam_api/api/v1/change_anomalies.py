"""Change anomaly detection (ADR 0035): suspicious backups per workload, their
acceptance as normal change, and the thresholds."""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from resurgam_api.auth.dependency import get_current_user, require_role
from resurgam_api.auth.models import AuthenticatedUser
from resurgam_api.auth.scope import visible_customer_ids
from resurgam_api.db import get_db
from resurgam_api.errors import ResurgamApiError
from resurgam_api.instance_settings import get_or_create_instance_settings
from resurgam_api.inventory.change_anomaly import GroupAnomaly, SuspiciousBackup, thresholds, visible_anomalies
from resurgam_api.inventory.workload_label import workload_label
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.change_anomaly import ChangeAnomalyAcceptance
from resurgam_api.models.datastore import Datastore
from resurgam_api.models.identity import RoleKey, User
from resurgam_api.models.tenancy import Customer
from resurgam_api.schemas.change_anomaly import (
    AcceptChangeAnomalyRequest,
    ChangeAnomaliesOut,
    ChangeAnomalyAcceptanceOut,
    ChangeAnomalyOut,
    ChangeAnomalyThresholds,
    SuspiciousBackupOut,
)

router = APIRouter(prefix="/change-anomalies", tags=["change-anomalies"])

_require_platform_admin = require_role(RoleKey.PLATFORM_ADMIN)


def _backup_out(backup: SuspiciousBackup, users: dict[uuid.UUID, str | None]) -> SuspiciousBackupOut:
    acceptance = None
    if backup.accepted is not None:
        acceptance = ChangeAnomalyAcceptanceOut(
            reason=backup.accepted.reason,
            accepted_by=users.get(backup.accepted.created_by_user_id),
            accepted_at=backup.accepted.created_at,
        )
    return SuspiciousBackupOut(
        snapshot_time=backup.snapshot_time,
        severity=backup.severity,
        signals=backup.signals,
        changed_bytes=backup.changed_bytes,
        changed_bytes_per_day=backup.changed_bytes_per_day,
        baseline_bytes_per_day=backup.baseline_bytes_per_day,
        factor=backup.factor,
        compression_ratio=backup.compression_ratio,
        baseline_compression_ratio=backup.baseline_compression_ratio,
        acceptance=acceptance,
    )


def _anomaly_outs(db: Session, found: list[tuple[GroupAnomaly, uuid.UUID | None]]) -> list[ChangeAnomalyOut]:
    datastores = {d.id: d.name for d in db.query(Datastore).all()}
    customers = {c.id: c.name for c in db.query(Customer).all()}
    user_ids = {b.accepted.created_by_user_id for a, _ in found for b in a.backups if b.accepted is not None}
    users = (
        {u.id: u.display_name or u.email for u in db.query(User).filter(User.id.in_(user_ids)).all()}
        if user_ids
        else {}
    )
    return [
        ChangeAnomalyOut(
            backup_group_id=a.group.id,
            workload_label=workload_label(a.group),
            backup_type=a.group.backup_type,
            datastore_id=a.group.datastore_id,
            datastore_name=datastores.get(a.group.datastore_id, "?"),
            customer_id=customer_id,
            customer_name=customers.get(customer_id) if customer_id else None,
            severity=a.severity,
            open_count=len(a.open),
            first_open_at=a.open[0].snapshot_time if a.open else None,
            last_good_snapshot_time=a.last_good_snapshot_time,
            backups=[_backup_out(b, users) for b in a.backups],
        )
        for a, customer_id in found
    ]


@router.get("", response_model=ChangeAnomaliesOut, summary="Suspicious backups per workload")
def list_change_anomalies(
    db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)
) -> ChangeAnomaliesOut:
    """Workloads whose backups in the last 14 days changed far more than usual or
    stopped compressing -- possible ransomware. Same customer scope as every
    other workload view."""
    now = datetime.now(UTC)
    out = _anomaly_outs(db, visible_anomalies(db, visible_customer_ids(user), now))
    rank = {"critical": 0, "warning": 1, None: 2}
    out.sort(key=lambda a: (rank[a.severity], -max(b.snapshot_time.timestamp() for b in a.backups)))
    limits = thresholds(db)
    return ChangeAnomaliesOut(
        thresholds=ChangeAnomalyThresholds(factor=limits.factor, min_changed_bytes=limits.min_changed_bytes),
        anomalies=out,
    )


@router.post("/acceptances", response_model=ChangeAnomalyOut, status_code=201, summary="Accept a suspicious backup")
def accept_change_anomaly(
    body: AcceptChangeAnomalyRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> ChangeAnomalyOut:
    """Accept a suspicious backup as a normal change (a planned upgrade, a
    database reload). `platform_admin` only. Append-only and audited; the
    backup raises no alarm afterwards, later backups are still checked."""
    now = datetime.now(UTC)
    found = {a.group.id: (a, c) for a, c in visible_anomalies(db, None, now)}
    entry = found.get(body.backup_group_id)
    backup = next((b for b in entry[0].backups if b.snapshot_time == body.snapshot_time), None) if entry else None
    if backup is None:
        raise ResurgamApiError(
            code="not_found",
            message="No suspicious backup of this workload at that time.",
            status_code=404,
        )
    if backup.accepted is not None:
        raise ResurgamApiError(code="already_accepted", message="This backup is already accepted.", status_code=409)
    row = ChangeAnomalyAcceptance(
        backup_group_id=body.backup_group_id,
        snapshot_time=backup.snapshot_time,
        reason=body.reason,
        created_by_user_id=user.user_id,
        created_at=now,
    )
    db.add(row)
    db.flush()
    group = entry[0].group
    db.add(
        AuditEvent(
            actor_user_id=user.user_id,
            action="change_anomaly_accepted",
            target_type="backup_group",
            target_id=group.id,
            correlation_id=getattr(request.state, "correlation_id", None),
            detail={
                "workload": workload_label(group),
                "snapshot_time": backup.snapshot_time.isoformat(),
                "signals": backup.signals,
                "factor": backup.factor,
                "compression_ratio": backup.compression_ratio,
                "reason": body.reason,
            },
        )
    )
    db.commit()
    after = [(a, c) for a, c in visible_anomalies(db, None, now) if a.group.id == group.id]
    return _anomaly_outs(db, after)[0]


@router.put("/thresholds", response_model=ChangeAnomalyThresholds, summary="Set the anomaly thresholds")
def update_change_anomaly_thresholds(
    body: ChangeAnomalyThresholds,
    request: Request,
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> ChangeAnomalyThresholds:
    """Set how much more than usual a backup must change, and its minimum
    size, to count as suspicious. `platform_admin` only; audited."""
    settings = get_or_create_instance_settings(db)
    before = thresholds(db)
    settings.anomaly_change_factor = body.factor
    settings.anomaly_min_changed_bytes = body.min_changed_bytes
    db.add(
        AuditEvent(
            actor_user_id=user.user_id,
            action="change_anomaly_thresholds_updated",
            target_type="instance_settings",
            target_id=None,
            correlation_id=getattr(request.state, "correlation_id", None),
            detail={
                "before": {"factor": before.factor, "min_changed_bytes": before.min_changed_bytes},
                "after": body.model_dump(),
            },
        )
    )
    db.commit()
    return body
