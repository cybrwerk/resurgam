"""Snapshot-level removal detection (ADR 0040): backups deleted on PBS that
prune doesn't explain, and accepting them."""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from resurgam_api.auth.dependency import get_current_user, require_role
from resurgam_api.auth.models import AuthenticatedUser
from resurgam_api.auth.scope import visible_customer_ids
from resurgam_api.db import get_db
from resurgam_api.errors import ResurgamApiError
from resurgam_api.inventory.snapshot_removal import WorkloadRemovals, suspicious_removals
from resurgam_api.inventory.workload_label import workload_label
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.datastore import Datastore
from resurgam_api.models.identity import RoleKey, User
from resurgam_api.models.snapshot_removal import SnapshotRemovalAcceptance
from resurgam_api.models.tenancy import Customer
from resurgam_api.schemas.snapshot_removal import (
    AcceptSnapshotRemovalsRequest,
    RemovedBackupOut,
    SnapshotRemovalAcceptanceOut,
    WorkloadRemovalsOut,
)

router = APIRouter(prefix="/snapshot-removals", tags=["snapshot-removals"])

_require_platform_admin = require_role(RoleKey.PLATFORM_ADMIN)


def _outs(db: Session, entries: list[WorkloadRemovals]) -> list[WorkloadRemovalsOut]:
    if not entries:
        return []
    datastores = {d.id: d.name for d in db.query(Datastore).all()}
    customers = {c.id: c.name for c in db.query(Customer).all()}
    latest: dict[uuid.UUID, SnapshotRemovalAcceptance] = {}
    for row in (
        db.query(SnapshotRemovalAcceptance)
        .filter(SnapshotRemovalAcceptance.backup_group_id.in_([e.group.id for e in entries]))
        .order_by(SnapshotRemovalAcceptance.created_at)
        .all()
    ):
        latest[row.backup_group_id] = row
    user_ids = {a.created_by_user_id for a in latest.values()}
    users = (
        {u.id: u.display_name or u.email for u in db.query(User).filter(User.id.in_(user_ids)).all()}
        if user_ids
        else {}
    )
    out = []
    for entry in entries:
        open_ids = {s.id for s in entry.open}
        acceptance = latest.get(entry.group.id)
        out.append(
            WorkloadRemovalsOut(
                backup_group_id=entry.group.id,
                workload_label=workload_label(entry.group),
                backup_type=entry.group.backup_type,
                namespace=entry.group.namespace or "",
                datastore_id=entry.group.datastore_id,
                datastore_name=datastores.get(entry.group.datastore_id, "?"),
                customer_id=entry.customer_id,
                customer_name=customers.get(entry.customer_id) if entry.customer_id else None,
                workload_removed=entry.group.removed_from_pbs_at is not None,
                severity=entry.severity,  # type: ignore[arg-type]
                open_count=len(open_ids),
                last_acceptance=SnapshotRemovalAcceptanceOut(
                    reason=acceptance.reason,
                    accepted_by=users.get(acceptance.created_by_user_id),
                    accepted_at=acceptance.created_at,
                )
                if acceptance
                else None,
                removals=[
                    RemovedBackupOut(
                        snapshot_time=s.snapshot_time,
                        removed_at=s.removed_from_pbs_at,
                        kind=s.removal_kind,  # type: ignore[arg-type]
                        size_bytes=s.size_bytes,
                        accepted=s.id not in open_ids,
                    )
                    for s in entry.removals
                ],
            )
        )
    rank = {"critical": 0, "warning": 1, None: 2}
    out.sort(key=lambda w: (rank[w.severity], -max(r.removed_at.timestamp() for r in w.removals)))
    return out


@router.get("", response_model=list[WorkloadRemovalsOut], summary="Suspicious backup deletions per workload")
def list_snapshot_removals(
    db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)
) -> list[WorkloadRemovalsOut]:
    """Workloads with backups deleted on PBS that prune doesn't explain: the newest or a protected backup, backups
    the prune jobs would have kept, many at once without a prune job, or every backup of the workload. Open ones
    first, then accepted ones. Backups removed by a prune job or mirrored by a sync job are not listed here (see
    `GET /backup-groups/{id}/snapshots?include_removed=true` for every removed backup). Same customer scope as every
    other workload view."""
    return _outs(db, suspicious_removals(db, visible_customer_ids(user)))


@router.post(
    "/acceptances",
    response_model=list[WorkloadRemovalsOut],
    status_code=201,
    summary="Accept suspicious backup deletions",
)
def accept_snapshot_removals(
    body: AcceptSnapshotRemovalsRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> list[WorkloadRemovalsOut]:
    """Accept the open suspicious deletions of one or more workloads (a decommissioned VM, a deliberately deleted
    bad backup). `platform_admin` only. Append-only and audited per workload; deletions found later raise an alarm
    again. 404 when a listed workload has nothing open. Returns the accepted workloads."""
    found = {e.group.id: e for e in suspicious_removals(db, None)}
    wanted = list(dict.fromkeys(body.backup_group_ids))
    missing = [str(g) for g in wanted if g not in found or not found[g].open]
    if missing:
        raise ResurgamApiError(
            code="not_found",
            message=f"No open suspicious deletions for: {', '.join(missing)}.",
            status_code=404,
        )
    now = datetime.now(UTC)
    for group_id in wanted:
        entry = found[group_id]
        through = max(s.removed_from_pbs_at for s in entry.open)
        db.add(
            SnapshotRemovalAcceptance(
                backup_group_id=group_id,
                removed_through=through,
                reason=body.reason,
                created_by_user_id=user.user_id,
                created_at=now,
            )
        )
        db.add(
            AuditEvent(
                actor_user_id=user.user_id,
                action="snapshot_removal_accepted",
                target_type="backup_group",
                target_id=str(group_id),
                correlation_id=getattr(request.state, "correlation_id", None),
                detail={
                    "workload": workload_label(entry.group),
                    "removals": [
                        {"snapshot_time": s.snapshot_time.isoformat(), "kind": s.removal_kind} for s in entry.open
                    ],
                    "reason": body.reason,
                },
            )
        )
    db.commit()
    after = [e for e in suspicious_removals(db, None) if e.group.id in set(wanted)]
    return _outs(db, after)
