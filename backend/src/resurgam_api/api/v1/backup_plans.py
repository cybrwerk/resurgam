"""Backup plans (ADR 0041): RESURGAM-managed PVE backup jobs and PBS prune jobs,
with preview/apply, adoption of existing jobs and drift handling."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from resurgam_api.auth.dependency import get_current_user, require_role
from resurgam_api.auth.models import AuthenticatedUser
from resurgam_api.auth.scope import visible_customer_ids
from resurgam_api.backup_plans import service
from resurgam_api.backup_plans.service import PlanError
from resurgam_api.config import Settings, get_settings
from resurgam_api.connectivity import pbs_api, pve_api
from resurgam_api.db import get_db
from resurgam_api.errors import ResurgamApiError
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.backup_plan import BackupPlan, BackupPlanJob
from resurgam_api.models.datastore import Datastore
from resurgam_api.models.identity import RoleKey
from resurgam_api.models.inventory import ProtectionPolicy
from resurgam_api.models.pbs import PbsInstance
from resurgam_api.models.pve import PveCluster
from resurgam_api.models.tenancy import Customer
from resurgam_api.schemas.backup_plan import (
    AdoptBackupJobRequest,
    ApplyBackupPlanRequest,
    BackupPlanIn,
    BackupPlanOut,
    BackupPlanPreviewOut,
    CreateBackupPlanRequest,
    FieldDiffOut,
    JobPreviewOut,
    ManagedJobOut,
    RetentionEffectOut,
    WorkloadRetentionOut,
)

router = APIRouter(prefix="/backup-plans", tags=["backup-plans"])
_require_platform_admin = require_role(RoleKey.PLATFORM_ADMIN)
_PLAN_ID = Path(description="Backup plan ID.")
_KIND = Path(description="`vzdump` (the PVE backup job) or `prune` (the PBS prune job).")

PLAN_FIELDS = tuple(BackupPlanIn.model_fields)


def plan_severity(jobs: list[BackupPlanJob]) -> str | None:
    """Critical when the backup job is gone or switched off: nothing is backed up."""
    drifted = [j for j in jobs if j.drift_state]
    if not drifted:
        return None
    if any(j.kind == "vzdump" and j.drift_state in ("missing", "disabled") for j in drifted):
        return "critical"
    return "warning"


def _raise(exc: PlanError):
    raise ResurgamApiError(code=exc.code, message=exc.message, status_code=exc.status_code) from exc


def _out(db: Session, plan: BackupPlan) -> BackupPlanOut:
    jobs = db.query(BackupPlanJob).filter_by(plan_id=plan.id).order_by(BackupPlanJob.kind.desc()).all()
    customer = db.get(Customer, plan.customer_id)
    cluster = db.get(PveCluster, plan.pve_cluster_id)
    datastore = db.get(Datastore, plan.datastore_id) if plan.datastore_id else None
    severity = plan_severity(jobs)
    return BackupPlanOut(
        **{f: getattr(plan, f) for f in PLAN_FIELDS},
        id=plan.id,
        customer_id=plan.customer_id,
        customer_name=customer.name if customer else None,
        pve_cluster_name=cluster.display_name if cluster else None,
        datastore_id=plan.datastore_id,
        datastore_name=datastore.name if datastore else None,
        namespace=plan.namespace,
        status="draft" if plan.applied_at is None else ("drift" if severity else "applied"),
        severity=severity,
        applied_at=plan.applied_at,
        checked_at=plan.checked_at,
        check_error=plan.check_error,
        covered_vmids=list(plan.resolved_vmids or []),
        jobs=[
            ManagedJobOut(
                kind=j.kind,
                remote_id=j.remote_id,
                applied_at=j.applied_at,
                drift_state=j.drift_state,
                drift=[FieldDiffOut(**d) for d in j.drift or []],
                drift_since=j.drift_since,
            )
            for j in jobs
        ],
    )


def _get_plan(db: Session, plan_id: uuid.UUID, user: AuthenticatedUser) -> BackupPlan:
    plan = db.get(BackupPlan, plan_id)
    visible = visible_customer_ids(user)
    if plan is None or (visible is not None and plan.customer_id not in visible):
        raise ResurgamApiError(code="not_found", message="Backup plan not found.", status_code=404)
    return plan


def _check_refs(db: Session, customer_id: uuid.UUID, body: BackupPlanIn) -> None:
    if db.get(Customer, customer_id) is None:
        raise ResurgamApiError(code="customer_not_found", message="Customer not found.", status_code=422)
    cluster = db.get(PveCluster, body.pve_cluster_id)
    if cluster is None or cluster.disabled:
        raise ResurgamApiError(code="cluster_not_found", message="PVE cluster not found or disabled.", status_code=422)
    if body.protection_policy_id is not None:
        policy = db.get(ProtectionPolicy, body.protection_policy_id)
        if policy is None or policy.customer_id != customer_id:
            raise ResurgamApiError(
                code="policy_not_found",
                message="The Protection Policy doesn't exist or belongs to another customer.",
                status_code=422,
            )


def _name_free(db: Session, customer_id: uuid.UUID, name: str, plan_id: uuid.UUID | None = None) -> None:
    clash = db.query(BackupPlan).filter_by(customer_id=customer_id, name=name).first()
    if clash is not None and clash.id != plan_id:
        raise ResurgamApiError(
            code="name_taken", message="The customer already has a plan with this name.", status_code=409
        )


def _set_fields(plan: BackupPlan, body: BackupPlanIn) -> None:
    for name in PLAN_FIELDS:
        value = getattr(body, name)
        if name == "tags":
            value = sorted({t.strip().lower() for t in value if t.strip()})
        if name in ("vmids", "exclude_vmids"):
            value = sorted(set(value))
        setattr(plan, name, value)
    # Only the selection mode's own fields are kept.
    if plan.selection_mode != "vmids":
        plan.vmids = []
    if plan.selection_mode != "pool":
        plan.pool = None
    if plan.selection_mode != "tags":
        plan.tags = []


@router.get("", response_model=list[BackupPlanOut], summary="List backup plans")
def list_backup_plans(
    db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)
) -> list[BackupPlanOut]:
    """Every backup plan the caller may see (customer scope), with its drift state from the last check."""
    query = db.query(BackupPlan)
    visible = visible_customer_ids(user)
    if visible is not None:
        query = query.filter(BackupPlan.customer_id.in_(visible))
    return [_out(db, p) for p in query.order_by(BackupPlan.name).all()]


@router.post("", response_model=BackupPlanOut, status_code=201, summary="Create a backup plan (draft)")
def create_backup_plan(
    body: CreateBackupPlanRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> BackupPlanOut:
    """Creates a plan as a draft: nothing is written to PVE or PBS until it is previewed and applied. The storage
    is checked against PVE right away -- it must be a PBS storage whose datastore RESURGAM knows (422 otherwise).
    `platform_admin` only."""
    _check_refs(db, body.customer_id, body)
    _name_free(db, body.customer_id, body.name)
    plan = BackupPlan(customer_id=body.customer_id, resolved_vmids=[])
    _set_fields(plan, body)
    try:
        service.resolve_target(db, settings, plan)
    except PlanError as exc:
        _raise(exc)
    db.add(plan)
    db.flush()
    db.add(
        AuditEvent(
            actor_user_id=user.user_id,
            action="backup_plan_created",
            target_type="backup_plan",
            target_id=str(plan.id),
            correlation_id=getattr(request.state, "correlation_id", None),
            detail={"plan": plan.name, "customer_id": str(plan.customer_id)},
        )
    )
    db.commit()
    return _out(db, plan)


@router.post("/adopt", response_model=BackupPlanOut, status_code=201, summary="Adopt an existing PVE backup job")
def adopt_backup_job(
    body: AdoptBackupJobRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> BackupPlanOut:
    """Builds a plan from an existing PVE backup job, and the PBS prune job on its namespace if there is exactly
    one, without changing either on PVE/PBS. What the plan renders differently (RESURGAM's job comment; retention
    held in the PVE job, which moves to a PBS prune job) shows up in the preview as pending changes. A job with
    `prune-backups` whose namespace has no prune job gets that retention as the plan's. `platform_admin` only."""
    cluster = db.get(PveCluster, body.pve_cluster_id)
    if cluster is None or cluster.disabled:
        raise ResurgamApiError(code="cluster_not_found", message="PVE cluster not found or disabled.", status_code=422)
    if db.get(Customer, body.customer_id) is None:
        raise ResurgamApiError(code="customer_not_found", message="Customer not found.", status_code=422)
    _name_free(db, body.customer_id, body.name)
    try:
        plan = service.adopt_job(
            db,
            settings,
            cluster=cluster,
            vzdump_job_id=body.job_id,
            customer_id=body.customer_id,
            name=body.name,
            protection_policy_id=body.protection_policy_id,
            user_id=user.user_id,
            cid=getattr(request.state, "correlation_id", None),
        )
    except PlanError as exc:
        db.rollback()
        _raise(exc)
    return _out(db, plan)


@router.get("/{plan_id}", response_model=BackupPlanOut, summary="One backup plan")
def get_backup_plan(
    plan_id: Annotated[uuid.UUID, _PLAN_ID],
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> BackupPlanOut:
    """One plan with its managed jobs and drift. Same customer scope as the list (404 outside it)."""
    return _out(db, _get_plan(db, plan_id, user))


@router.put("/{plan_id}", response_model=BackupPlanOut, summary="Change a backup plan")
def update_backup_plan(
    plan_id: Annotated[uuid.UUID, _PLAN_ID],
    body: BackupPlanIn,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> BackupPlanOut:
    """Changes the plan in RESURGAM only. PVE/PBS keep the applied jobs until the next preview + apply; until
    then the preview lists the change as pending. `platform_admin` only."""
    plan = _get_plan(db, plan_id, user)
    _check_refs(db, plan.customer_id, body)
    _name_free(db, plan.customer_id, body.name, plan.id)
    if body.pve_cluster_id != plan.pve_cluster_id and plan.applied_at is not None:
        raise ResurgamApiError(
            code="cluster_fixed",
            message="An applied plan can't move to another cluster; create a new plan.",
            status_code=409,
        )
    before = {f: getattr(plan, f) for f in PLAN_FIELDS}
    _set_fields(plan, body)
    try:
        service.resolve_target(db, settings, plan)
    except PlanError as exc:
        db.rollback()
        _raise(exc)
    changed = {f: str(getattr(plan, f)) for f in PLAN_FIELDS if getattr(plan, f) != before[f]}
    db.add(
        AuditEvent(
            actor_user_id=user.user_id,
            action="backup_plan_updated",
            target_type="backup_plan",
            target_id=str(plan.id),
            correlation_id=getattr(request.state, "correlation_id", None),
            detail={"plan": plan.name, "changed": changed},
        )
    )
    db.commit()
    return _out(db, plan)


@router.delete("/{plan_id}", status_code=204, summary="Delete a backup plan")
def delete_backup_plan(
    plan_id: Annotated[uuid.UUID, _PLAN_ID],
    request: Request,
    remove_jobs: bool = Query(
        False,
        description="Also delete the plan's PVE backup job and PBS prune job. Default: they stay on PVE/PBS as "
        "ordinary, unmanaged jobs and keep running.",
    ),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> None:
    """Deletes the plan. The jobs keep running unless `remove_jobs=true`. Existing backups are never touched.
    `platform_admin` only."""
    plan = _get_plan(db, plan_id, user)
    jobs = db.query(BackupPlanJob).filter_by(plan_id=plan.id).all()
    removed = []
    if remove_jobs:
        timeout = settings.connectivity_timeout_seconds
        for job in jobs:
            try:
                if job.kind == "vzdump":
                    cluster = db.get(PveCluster, plan.pve_cluster_id)
                    trust, token = service.cluster_access(db, settings, cluster)
                    pve_api.delete_vzdump_job(cluster.host, cluster.port, trust, token, timeout, job_id=job.remote_id)
                else:
                    instance = db.get(PbsInstance, job.pbs_instance_id)
                    trust, token = service.pbs_access(db, settings, instance)
                    pbs_api.delete_prune_job(instance.host, instance.port, trust, token, timeout, job_id=job.remote_id)
            except (pve_api.PveWriteError, pbs_api.PbsWriteError) as exc:
                raise ResurgamApiError(
                    code="write_failed", message=f"Deleting the {job.kind} job failed: {exc}", status_code=502
                ) from exc
            removed.append(job.remote_id)
    db.add(
        AuditEvent(
            actor_user_id=user.user_id,
            action="backup_plan_deleted",
            target_type="backup_plan",
            target_id=str(plan.id),
            correlation_id=getattr(request.state, "correlation_id", None),
            detail={
                "plan": plan.name,
                "removed_jobs": removed,
                "kept_jobs": [j.remote_id for j in jobs if j.remote_id not in removed],
            },
        )
    )
    db.delete(plan)
    db.commit()


def _preview_out(state: service.PlanState) -> BackupPlanPreviewOut:
    return BackupPlanPreviewOut(
        preview_hash=state.hash,
        jobs=[
            JobPreviewOut(
                kind=j.kind,
                remote_id=j.remote_id,
                action=j.action,
                changes=[FieldDiffOut(**c) for c in j.changes],
                drift_state=j.drift_state,
            )
            for j in state.jobs
        ],
        covered_vmids=state.covered,
        conflicts=state.conflicts,
        warnings=state.warnings,
        retention=RetentionEffectOut(
            workloads=state.retention.workloads,
            backups=state.retention.backups,
            removed=state.retention.removed,
            per_workload=[
                WorkloadRetentionOut(workload=w, kept=k, removed=r) for w, k, r in state.retention.per_workload[:50]
            ],
        )
        if state.retention
        else None,
        can_apply=not state.conflicts and any(j.action != "none" for j in state.jobs),
    )


@router.get("/{plan_id}/preview", response_model=BackupPlanPreviewOut, summary="Preview what apply would write")
def preview_backup_plan(
    plan_id: Annotated[uuid.UUID, _PLAN_ID],
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(get_current_user),
) -> BackupPlanPreviewOut:
    """Reads PVE and PBS and compares them with the plan: per job what apply would create, change or delete,
    field by field; conflicts that block apply (another prune job on the namespace, an empty selection); and, when
    the retention changes, how many existing backups the next prune would delete. Reads only. Visible to anyone
    who sees the plan."""
    plan = _get_plan(db, plan_id, user)
    try:
        state = service.preview(db, settings, plan)
    except PlanError as exc:
        _raise(exc)
    db.rollback()  # resolve_target may have refreshed the target; a preview stores nothing
    return _preview_out(state)


@router.post("/{plan_id}/apply", response_model=BackupPlanPreviewOut, summary="Apply the plan to PVE and PBS")
def apply_backup_plan(
    plan_id: Annotated[uuid.UUID, _PLAN_ID],
    body: ApplyBackupPlanRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> BackupPlanPreviewOut:
    """Writes exactly what the preview with `preview_hash` showed: 409 if anything changed since or a conflict
    exists. Audited with every field written. Returns the state afterwards. `platform_admin` only."""
    plan = _get_plan(db, plan_id, user)
    try:
        state = service.apply(
            db,
            settings,
            plan,
            expected_hash=body.preview_hash,
            user_id=user.user_id,
            cid=getattr(request.state, "correlation_id", None),
        )
    except PlanError as exc:
        _raise(exc)
    return _preview_out(state)


@router.post("/{plan_id}/jobs/{kind}/restore", response_model=BackupPlanOut, summary="Undo drift on PVE/PBS")
def restore_backup_plan_job(
    plan_id: Annotated[uuid.UUID, _PLAN_ID],
    kind: Annotated[Literal["vzdump", "prune"], _KIND],
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> BackupPlanOut:
    """Writes the job back as RESURGAM last applied it (recreating it if it was deleted, re-enabling it if it was
    switched off). 409 without drift. Audited. `platform_admin` only."""
    plan = _get_plan(db, plan_id, user)
    try:
        service.restore(
            db, settings, plan, kind, user_id=user.user_id, cid=getattr(request.state, "correlation_id", None)
        )
    except PlanError as exc:
        _raise(exc)
    return _out(db, plan)


@router.post("/{plan_id}/jobs/{kind}/adopt-live", response_model=BackupPlanOut, summary="Accept drift into the plan")
def adopt_live_backup_plan_job(
    plan_id: Annotated[uuid.UUID, _PLAN_ID],
    kind: Annotated[Literal["vzdump", "prune"], _KIND],
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> BackupPlanOut:
    """Takes the values changed on PVE/PBS into the plan, so they are no longer drift. Fields RESURGAM always
    sets itself (its comment, `prune-backups keep-all=1`) then show as pending changes for the next apply. 409
    without drift, for a deleted job (restore it instead) and for a VMID list changed on a tag-selected plan.
    Audited. `platform_admin` only."""
    plan = _get_plan(db, plan_id, user)
    try:
        service.adopt_live(
            db, settings, plan, kind, user_id=user.user_id, cid=getattr(request.state, "correlation_id", None)
        )
    except PlanError as exc:
        _raise(exc)
    return _out(db, plan)
