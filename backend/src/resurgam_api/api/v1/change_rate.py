"""Change rate per workload (ADR 0034): what each backup changed and added to
its datastore, from PBS's per-snapshot upload statistics."""

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.orm import Session

from resurgam_api.api.v1.datastores import get_datastore_assignment, get_datastore_in_scope_or_404
from resurgam_api.auth.dependency import get_current_user
from resurgam_api.auth.models import AuthenticatedUser
from resurgam_api.auth.scope import effective_group_customer_id, visible_customer_ids
from resurgam_api.db import get_db
from resurgam_api.errors import ResurgamApiError
from resurgam_api.inventory.change_anomaly import compute_anomalies
from resurgam_api.inventory.change_rate import GroupChangeRate, SnapshotChange, compute_change_rates
from resurgam_api.inventory.offsite import copy_group_ids
from resurgam_api.inventory.workload_label import workload_label
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.schemas.change_rate import (
    ChangeRateDayOut,
    ChangeRateSnapshotOut,
    ChangeRateSummaryOut,
    DatastoreChangeRateOut,
    GroupChangeRateOut,
    WorkloadChangeOut,
)

router = APIRouter(tags=["change-rate"])

_DAYS = Query(
    30, ge=1, le=366, description="Window in days, ending now. The 7- and 30-day averages don't depend on it."
)


def _summary(rate: GroupChangeRate) -> ChangeRateSummaryOut:
    return ChangeRateSummaryOut(
        changed_bytes_total=rate.changed_bytes_total,
        added_bytes_total=rate.added_bytes_total,
        changed_bytes_per_day_7d=rate.changed_bytes_per_day_7d,
        added_bytes_per_day_7d=rate.added_bytes_per_day_7d,
        changed_bytes_per_day_30d=rate.changed_bytes_per_day_30d,
        added_bytes_per_day_30d=rate.added_bytes_per_day_30d,
        added_bytes_24h=rate.added_bytes_24h,
        snapshots_in_window=rate.snapshots_in_window,
        snapshots_with_figures=rate.snapshots_with_figures,
        first_figures_at=rate.first_figures_at,
        backup_interval_hours=_hours(rate.backup_interval),
    )


def _hours(value: timedelta | None) -> float | None:
    return None if value is None else round(value / timedelta(hours=1), 2)


def _snapshot_out(change: SnapshotChange, suspicious: dict | None = None) -> ChangeRateSnapshotOut:
    backup = (suspicious or {}).get(change.snapshot_time)
    return ChangeRateSnapshotOut(
        anomaly=backup.severity if backup is not None else None,
        anomaly_accepted=backup is not None and backup.accepted is not None,
        snapshot_time=change.snapshot_time,
        has_figures=change.has_figures,
        changed_bytes=change.changed_bytes,
        added_bytes=change.added_bytes,
        not_counted_reason=change.not_counted_reason,
        covers_hours=_hours(change.covers),
    )


@router.get(
    "/backup-groups/{group_id}/change-rate",
    response_model=GroupChangeRateOut,
    summary="Change rate of one workload",
)
def get_group_change_rate(
    group_id: uuid.UUID = Path(description="The backup group (workload), as listed by /datastores/{id}/backup-groups."),
    days: int = _DAYS,
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> GroupChangeRateOut:
    """Per day and per backup: how much changed in the guest and how much new
    data landed on the datastore. Same customer scope as the group's snapshots."""
    group = db.get(BackupGroup, group_id)
    visible = visible_customer_ids(user)
    if (
        group is not None
        and visible is not None
        and effective_group_customer_id(group, get_datastore_assignment(db, group.datastore_id)) not in visible
    ):
        group = None
    if group is None:
        # 404, not 403: don't confirm existence of an out-of-scope object.
        raise ResurgamApiError(code="not_found", message="Backup group not found.", status_code=404)

    copies = copy_group_ids(db, [group])
    now = datetime.now(UTC)
    rate = compute_change_rates(db, [group], now, days, copies)[group.id]
    anomaly = compute_anomalies(db, [group], now).get(group.id)
    suspicious = {b.snapshot_time: b for b in anomaly.backups} if anomaly else {}
    return GroupChangeRateOut(
        backup_group_id=group.id,
        workload_label=workload_label(group),
        datastore_id=group.datastore_id,
        is_copy=rate.is_copy,
        days=days,
        summary=_summary(rate),
        daily=[ChangeRateDayOut(**vars(d)) for d in rate.days],
        snapshots=[_snapshot_out(s, suspicious) for s in rate.snapshots],
    )


@router.get(
    "/datastores/{datastore_id}/change-rate",
    response_model=DatastoreChangeRateOut,
    summary="Change rate of a datastore and its top workloads",
)
def get_datastore_change_rate(
    datastore_id: uuid.UUID = Path(description="The datastore, as listed by /datastores."),
    days: int = _DAYS,
    limit: int = Query(10, ge=1, le=500, description="How many workloads to list in `top`."),
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> DatastoreChangeRateOut:
    """Change per day over the datastore's current workloads (copies left
    out, they carry the original's figures) and the workloads adding the most
    data per day. A tenant user sees only their own workloads in it."""
    get_datastore_in_scope_or_404(db, datastore_id, user)
    groups = (
        db.query(BackupGroup).filter_by(datastore_id=datastore_id, superseded_at=None, removed_from_pbs_at=None).all()
    )
    visible = visible_customer_ids(user)
    if visible is not None:
        assignment = get_datastore_assignment(db, datastore_id)
        groups = [g for g in groups if effective_group_customer_id(g, assignment) in visible]

    copies = copy_group_ids(db, groups)
    rates = compute_change_rates(db, groups, datetime.now(UTC), days, copies)
    originals = [r for r in rates.values() if not r.is_copy]
    by_id = {g.id: g for g in groups}
    ranked = sorted(rates.values(), key=lambda r: r.added_bytes_per_day_30d or 0, reverse=True)[:limit]
    pending = (
        db.query(BackupSnapshot)
        .filter(BackupSnapshot.backup_group_id.in_(list(by_id)), BackupSnapshot.upload_stats_state.is_(None))
        .count()
        if by_id
        else 0
    )
    return DatastoreChangeRateOut(
        datastore_id=datastore_id,
        days=days,
        changed_bytes_per_day_7d=sum(r.changed_bytes_per_day_7d or 0 for r in originals),
        added_bytes_per_day_7d=sum(r.added_bytes_per_day_7d or 0 for r in originals),
        changed_bytes_per_day_30d=sum(r.changed_bytes_per_day_30d or 0 for r in originals),
        added_bytes_per_day_30d=sum(r.added_bytes_per_day_30d or 0 for r in originals),
        added_bytes_24h=sum(r.added_bytes_24h for r in originals),
        workloads=len(groups),
        workloads_with_figures=sum(1 for r in rates.values() if r.first_figures_at is not None),
        snapshots_pending=pending,
        top=[
            WorkloadChangeOut(
                backup_group_id=r.group_id,
                workload_label=workload_label(by_id[r.group_id]),
                is_copy=r.is_copy,
                summary=_summary(r),
            )
            for r in ranked
        ],
    )
