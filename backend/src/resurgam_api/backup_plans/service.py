"""Backup plans (ADR 0041): preview, apply, adopt, restore and the regular
check (drift, tag selection, coverage). Rendering lives in `render.py`."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from resurgam_api.backup_plans import render
from resurgam_api.collector.backup_gaps import _trust_and_token as cluster_access
from resurgam_api.collector.sync import _get_token, _trust_for
from resurgam_api.config import Settings
from resurgam_api.connectivity import pbs_api, pve_api
from resurgam_api.connectivity.models import PbsPruneJob, RemoteGuest
from resurgam_api.inventory.snapshot_removal import PruneCandidate, job_covers, prune_removes, server_zone
from resurgam_api.inventory.workload_label import workload_label
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.backup_plan import BackupPlan, BackupPlanJob
from resurgam_api.models.datastore import Datastore
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.pbs import PbsInstance
from resurgam_api.models.pve import PveBackupJobReenable, PveCluster

logger = logging.getLogger(__name__)

AUTOMATIC_ACTOR = "Backup plan (automatic)"
_PVE_TO_PBS_TYPE = {"qemu": "vm", "lxc": "ct"}


class PlanError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


# --- Access and target ------------------------------------------------------------------


def pbs_access(db: Session, settings: Settings, instance: PbsInstance):
    return _trust_for(instance), _get_token(db, settings, instance.api_token_secret_ref_id)


def resolve_target(db: Session, settings: Settings, plan: BackupPlan) -> Datastore:
    """Sets the plan's datastore and namespace from PVE's storage config: the
    storage must be a `pbs` storage on a PBS instance and datastore RESURGAM
    knows, or the plan's retention could not be managed."""
    cluster = db.get(PveCluster, plan.pve_cluster_id)
    trust, token = cluster_access(db, settings, cluster)
    config, error = pve_api.get_storage_config(
        cluster.host, cluster.port, trust, token, plan.storage, settings.connectivity_timeout_seconds
    )
    if error is not None or config is None:
        raise PlanError("storage_unreadable", f"Could not read storage {plan.storage!r} on PVE: {error}", 422)
    if config.get("type") != "pbs":
        raise PlanError("storage_not_pbs", f"Storage {plan.storage!r} is not a Proxmox Backup Server storage.", 422)
    server = str(config.get("server") or "").lower()
    instance = next(
        (i for i in db.query(PbsInstance).all() if i.host.lower() == server),
        None,
    )
    if instance is None:
        raise PlanError(
            "pbs_not_connected",
            f"Storage {plan.storage!r} points to PBS {server}, which is not connected to RESURGAM.",
            422,
        )
    datastore = (
        db.query(Datastore)
        .filter_by(pbs_instance_id=instance.id, name=config.get("datastore"), removed_from_pbs_at=None)
        .one_or_none()
    )
    if datastore is None:
        raise PlanError(
            "datastore_not_imported",
            f"Datastore {config.get('datastore')!r} on {instance.display_name} is not imported in RESURGAM.",
            422,
        )
    plan.datastore_id = datastore.id
    plan.namespace = str(config.get("namespace") or "")
    return datastore


# --- Live state ---------------------------------------------------------------------------


@dataclass
class Live:
    vzdump_jobs: dict[str, dict]
    guests: list[RemoteGuest]
    prune_jobs: list[PbsPruneJob]
    pool_members: set[int] | None = None


def load_live(db: Session, settings: Settings, plan: BackupPlan, datastore: Datastore) -> Live:
    cluster = db.get(PveCluster, plan.pve_cluster_id)
    trust, token = cluster_access(db, settings, cluster)
    timeout = settings.connectivity_timeout_seconds
    jobs, error = pve_api.list_vzdump_jobs_raw(cluster.host, cluster.port, trust, token, timeout)
    if error is not None:
        raise PlanError("pve_unreachable", f"Could not read the PVE backup jobs: {error}", 502)
    guests = pve_api.list_guests(cluster.host, cluster.port, trust, token, timeout)
    if not guests.reachable:
        raise PlanError("pve_unreachable", f"Could not read the PVE guests: {guests.error}", 502)
    pool_members = None
    if plan.selection_mode == "pool" and plan.pool:
        members = pve_api.get_pool_members(cluster.host, cluster.port, trust, token, timeout, poolid=plan.pool)
        pool_members = set(members.member_vmids or ()) if members.reachable else None
    instance = db.get(PbsInstance, datastore.pbs_instance_id)
    ptrust, ptoken = pbs_access(db, settings, instance)
    prune = pbs_api.list_prune_jobs(instance.host, instance.port, ptrust, ptoken, timeout)
    if not prune.reachable:
        raise PlanError("pbs_unreachable", f"Could not read the PBS prune jobs: {prune.error}", 502)
    return Live({j["id"]: j for j in jobs or []}, guests.guests or [], prune.jobs or [], pool_members)


# --- State: desired vs applied vs live ----------------------------------------------------------


@dataclass
class JobState:
    kind: str
    remote_id: str
    desired: dict[str, str] | None
    applied: dict[str, str] | None
    live: dict[str, str] | None
    action: str  # create | update | delete | none
    changes: list[dict] = field(default_factory=list)  # live -> desired
    drift_state: str | None = None
    drift: list[dict] = field(default_factory=list)  # applied -> live


@dataclass
class RetentionEffect:
    workloads: int
    backups: int
    removed: int
    per_workload: list[tuple[str, int, int]]  # label, kept, removed (most removed first)


@dataclass
class PlanState:
    jobs: list[JobState]
    covered: list[int]
    conflicts: list[str]
    warnings: list[str]
    retention: RetentionEffect | None
    hash: str = ""


def _row(db: Session, plan: BackupPlan, kind: str) -> BackupPlanJob | None:
    return db.query(BackupPlanJob).filter_by(plan_id=plan.id, kind=kind).one_or_none()


def _timed_disable(db: Session, plan: BackupPlan, job_id: str) -> bool:
    return (
        db.query(PveBackupJobReenable).filter_by(pve_cluster_id=plan.pve_cluster_id, job_id=job_id).first() is not None
    )


def _job_state(kind: str, remote_id: str, desired, row: BackupPlanJob | None, live) -> JobState:
    if desired is None and live is None:
        action = "none"
    elif desired is None:
        action = "delete" if row is not None else "none"
    elif live is None:
        action = "create"
    else:
        action = "update" if render.diff(desired, live) else "none"
    state = JobState(
        kind=kind,
        remote_id=remote_id,
        desired=desired,
        applied=dict(row.applied) if row else None,
        live=live,
        action=action,
        changes=render.diff(desired or {}, live or {}) if action in ("create", "update", "delete") else [],
    )
    return state


def _drift(db: Session, plan: BackupPlan, state: JobState) -> None:
    if state.applied is None:
        return
    if state.live is None:
        state.drift_state, state.drift = "missing", []
        return
    drift = render.diff(state.applied, state.live)
    if state.kind == "vzdump" and _timed_disable(db, plan, state.remote_id):
        # ADR 0018: switched off for a limited time on purpose.
        drift = [d for d in drift if d["field"] != "enabled"]
    disabled = any(d["field"] == "enabled" and d["actual"] == "0" for d in drift) or any(
        d["field"] == "disable" and d["actual"] == "1" for d in drift
    )
    state.drift = drift
    state.drift_state = "disabled" if disabled else ("changed" if drift else None)


def compute_state(db: Session, plan: BackupPlan, datastore: Datastore, live: Live) -> PlanState:
    covered = render.covered_vmids(plan, live.guests, live.pool_members)
    conflicts: list[str] = []
    warnings: list[str] = []

    vz_row = _row(db, plan, "vzdump")
    vz_id = vz_row.remote_id if vz_row else render.job_id(plan)
    vz_desired = render.render_vzdump(plan, covered if plan.selection_mode == "tags" else None)
    vz_live_raw = live.vzdump_jobs.get(vz_id)
    vz = _job_state("vzdump", vz_id, vz_desired, vz_row, render.normalize_vzdump(vz_live_raw) if vz_live_raw else None)
    _drift(db, plan, vz)

    pr_row = _row(db, plan, "prune")
    pr_id = pr_row.remote_id if pr_row else render.job_id(plan)
    pr_desired = render.render_prune(plan, datastore.name)
    pr_live_job = next((j for j in live.prune_jobs if j.id == pr_id), None)
    pr = _job_state("prune", pr_id, pr_desired, pr_row, render.normalize_prune(pr_live_job) if pr_live_job else None)
    _drift(db, plan, pr)

    # Selection.
    if plan.selection_mode == "pool" and live.pool_members is None:
        conflicts.append(f"PVE pool {plan.pool!r} could not be read.")
    if not covered and plan.selection_mode in ("vmids", "tags"):
        what = "no guest has these tags" if plan.selection_mode == "tags" else "no guest is selected"
        if vz.live is None:
            conflicts.append(f"The plan selects nothing ({what}); PVE needs at least one guest.")
        else:
            warnings.append(f"The plan selects nothing right now ({what}); the job keeps its last guest list.")
            vz.desired["vmid"] = vz.live.get("vmid", "")
            vz.changes = [c for c in vz.changes if c["field"] != "vmid"]
            vz.action = "update" if vz.changes else "none"
    known = {g.vmid for g in live.guests}
    unknown = [v for v in plan.vmids or [] if int(v) not in known] if plan.selection_mode == "vmids" else []
    if unknown:
        warnings.append(f"VMIDs not on the cluster: {', '.join(str(v) for v in unknown)}.")

    # Retention: one prune job per namespace (decision A).
    for job in live.prune_jobs:
        if job.id == pr_id or job.disable or not job_covers(job, datastore.name, plan.namespace):
            continue
        if (job.ns or "") == plan.namespace:
            conflicts.append(
                f"PBS prune job {job.id!r} already prunes namespace {plan.namespace or '(root)'} on "
                f"{datastore.name}. Adopt it into this plan, or remove it, so the namespace has one retention."
            )
        else:
            warnings.append(
                f"PBS prune job {job.id!r} on namespace {job.ns or '(root)'} also reaches this namespace "
                "(no max-depth); the shorter retention wins."
            )
    for other in db.query(BackupPlan).filter(
        BackupPlan.id != plan.id, BackupPlan.datastore_id == datastore.id, BackupPlan.namespace == plan.namespace
    ):
        if render.keep_options(other) != render.keep_options(plan):
            conflicts.append(
                f"Plan {other.name!r} uses the same namespace with a different retention. Plans on one namespace "
                "share one prune job; give this plan its own namespace (a separate PVE storage) or the same retention."
            )

    if pr.live is not None and pr.desired is not None and pr.live.get("max-depth") != pr.desired.get("max-depth"):
        # The plan's prune job covers only its own namespace; a prune job that
        # reached deeper stops pruning the namespaces below.
        prefix = f"{plan.namespace}/" if plan.namespace else ""
        below = sorted(
            {
                ns
                for (ns,) in db.query(BackupGroup.namespace)
                .filter(BackupGroup.datastore_id == datastore.id, BackupGroup.removed_from_pbs_at.is_(None))
                .distinct()
                if ns and ns != plan.namespace and ns.startswith(prefix)
            }
        )
        if below:
            warnings.append(
                f"Prune job {pr_id!r} currently also prunes the namespaces below ({', '.join(below)}); with the plan "
                "it prunes only its own namespace, so those need their own plan or prune job."
            )

    retention = None
    if pr.desired is not None and pr.action in ("create", "update"):
        retention = retention_effect(db, plan, datastore, render.prune_job_from_config(pr_id, pr.desired))

    state = PlanState(jobs=[vz, pr], covered=covered, conflicts=conflicts, warnings=warnings, retention=retention)
    state.hash = _hash(state)
    return state


def retention_effect(db: Session, plan: BackupPlan, datastore: Datastore, job: PbsPruneJob) -> RetentionEffect:
    """What the prune job would delete right now from the backups PBS has in
    the plan's namespace -- PBS's own algorithm (ADR 0040)."""
    instance = db.get(PbsInstance, datastore.pbs_instance_id)
    tz = server_zone(instance.server_timezone if instance else None)
    groups = (
        db.query(BackupGroup)
        .filter_by(datastore_id=datastore.id, namespace=plan.namespace, removed_from_pbs_at=None)
        .all()
    )
    by_key: dict[tuple[str, str], list[BackupGroup]] = {}
    for group in groups:
        by_key.setdefault((group.backup_type, group.backup_id), []).append(group)
    per_workload = []
    total = removed_total = 0
    for generations in by_key.values():
        snaps = (
            db.query(BackupSnapshot)
            .filter(
                BackupSnapshot.backup_group_id.in_([g.id for g in generations]),
                BackupSnapshot.removed_from_pbs_at.is_(None),
            )
            .all()
        )
        if not snaps:
            continue
        removed = prune_removes([PruneCandidate(s.snapshot_time, s.protected) for s in snaps], job, tz)
        current = next((g for g in generations if g.superseded_at is None), generations[0])
        per_workload.append((workload_label(current), len(snaps) - len(removed), len(removed)))
        total += len(snaps)
        removed_total += len(removed)
    per_workload.sort(key=lambda w: (-w[2], w[0]))
    return RetentionEffect(len(per_workload), total, removed_total, per_workload)


def _hash(state: PlanState) -> str:
    payload = {
        "jobs": [[j.kind, j.remote_id, j.action, j.desired] for j in state.jobs],
        "conflicts": state.conflicts,
        "removed": state.retention.removed if state.retention else None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def preview(db: Session, settings: Settings, plan: BackupPlan) -> PlanState:
    datastore = resolve_target(db, settings, plan)
    return compute_state(db, plan, datastore, load_live(db, settings, plan, datastore))


# --- Writing -------------------------------------------------------------------------------------


def _write(db: Session, settings: Settings, plan: BackupPlan, datastore: Datastore, job: JobState, target: dict | None):
    """Brings one live job to `target` (None = delete it)."""
    timeout = settings.connectivity_timeout_seconds
    if job.kind == "vzdump":
        cluster = db.get(PveCluster, plan.pve_cluster_id)
        trust, token = cluster_access(db, settings, cluster)
        args = (cluster.host, cluster.port, trust, token, timeout)
        if target is None:
            pve_api.delete_vzdump_job(*args, job_id=job.remote_id)
        elif job.live is None:
            pve_api.create_vzdump_job_config(*args, job_id=job.remote_id, config=target)
        else:
            changes, delete = render.write_plan(job.live, target)
            if delete:
                changes["delete"] = ",".join(delete)
            if changes:
                pve_api.update_vzdump_job(*args, job_id=job.remote_id, changes=changes)
        return
    instance = db.get(PbsInstance, datastore.pbs_instance_id)
    trust, token = pbs_access(db, settings, instance)
    args = (instance.host, instance.port, trust, token, timeout)
    if target is None:
        pbs_api.delete_prune_job(*args, job_id=job.remote_id)
    elif job.live is None:
        pbs_api.create_prune_job(*args, job=render.prune_job_from_config(job.remote_id, target))
    elif job.live.get("store") != target["store"]:
        pbs_api.delete_prune_job(*args, job_id=job.remote_id)
        pbs_api.create_prune_job(*args, job=render.prune_job_from_config(job.remote_id, target))
    else:
        changes, delete = render.write_plan(job.live, target)
        changes.pop("store", None)
        if changes or delete:
            pbs_api.update_prune_job(*args, job_id=job.remote_id, changes=changes, delete=delete)


def _record(db: Session, plan: BackupPlan, datastore: Datastore, job: JobState, config: dict | None, now: datetime):
    row = _row(db, plan, job.kind)
    if config is None:
        if row is not None:
            db.delete(row)
        return
    if row is None:
        row = BackupPlanJob(plan_id=plan.id, kind=job.kind, remote_id=job.remote_id)
        db.add(row)
    row.pbs_instance_id = datastore.pbs_instance_id if job.kind == "prune" else None
    row.applied = config
    row.applied_at = now
    row.drift_state, row.drift, row.drift_since, row.checked_at = None, [], None, now


def _audit(db: Session, plan: BackupPlan, action: str, user_id: uuid.UUID | None, detail: dict, cid=None) -> None:
    db.add(
        AuditEvent(
            actor_user_id=user_id,
            actor_label=None if user_id else AUTOMATIC_ACTOR,
            action=action,
            target_type="backup_plan",
            target_id=str(plan.id),
            correlation_id=cid,
            detail={"plan": plan.name, **detail},
        )
    )


def apply(
    db: Session, settings: Settings, plan: BackupPlan, *, expected_hash: str, user_id: uuid.UUID, cid=None
) -> PlanState:
    """Writes the previewed changes -- only if the preview is still what the
    caller saw (`expected_hash`) and has no conflict."""
    datastore = resolve_target(db, settings, plan)
    state = compute_state(db, plan, datastore, load_live(db, settings, plan, datastore))
    if state.hash != expected_hash:
        raise PlanError("preview_changed", "PVE, PBS or the plan changed since the preview. Preview again.")
    if state.conflicts:
        raise PlanError("plan_conflicts", "Resolve the conflicts first: " + " ".join(state.conflicts))
    now = datetime.now(UTC)
    done = []
    for job in state.jobs:
        if job.action == "none":
            if job.desired is not None and job.live is not None:
                _record(db, plan, datastore, job, job.desired, now)
            continue
        try:
            _write(db, settings, plan, datastore, job, job.desired)
        except (pve_api.PveWriteError, pbs_api.PbsWriteError) as exc:
            db.commit() if done else db.rollback()
            raise PlanError("write_failed", f"Writing the {job.kind} job failed: {exc}", 502) from exc
        _record(db, plan, datastore, job, job.desired, now)
        done.append({"kind": job.kind, "action": job.action, "id": job.remote_id, "changes": job.changes})
        db.flush()
    plan.applied_at = now
    plan.resolved_vmids = state.covered
    _audit(
        db,
        plan,
        "backup_plan_applied",
        user_id,
        {"writes": done, "retention_removes": state.retention.removed if state.retention else 0},
        cid,
    )
    db.commit()
    return compute_state(db, plan, datastore, load_live(db, settings, plan, datastore))


def restore(db: Session, settings: Settings, plan: BackupPlan, kind: str, *, user_id: uuid.UUID, cid=None) -> None:
    """Drift: write what RESURGAM last applied back to PVE/PBS."""
    row = _row(db, plan, kind)
    if row is None:
        raise PlanError("not_managed", f"The plan manages no {kind} job.", 404)
    datastore = db.get(Datastore, plan.datastore_id)
    state = compute_state(db, plan, datastore, load_live(db, settings, plan, datastore))
    job = next(j for j in state.jobs if j.kind == kind)
    if job.drift_state is None:
        raise PlanError("no_drift", "The job matches the plan; nothing to restore.")
    try:
        _write(db, settings, plan, datastore, job, dict(row.applied))
    except (pve_api.PveWriteError, pbs_api.PbsWriteError) as exc:
        raise PlanError("write_failed", f"Writing the {kind} job failed: {exc}", 502) from exc
    row.drift_state, row.drift, row.drift_since = None, [], None
    _audit(db, plan, "backup_plan_drift_restored", user_id, {"kind": kind, "drift": job.drift}, cid)
    db.commit()


def adopt_live(db: Session, settings: Settings, plan: BackupPlan, kind: str, *, user_id: uuid.UUID, cid=None) -> None:
    """Drift: take the live job's values into the plan."""
    row = _row(db, plan, kind)
    if row is None:
        raise PlanError("not_managed", f"The plan manages no {kind} job.", 404)
    datastore = db.get(Datastore, plan.datastore_id)
    live = load_live(db, settings, plan, datastore)
    state = compute_state(db, plan, datastore, live)
    job = next(j for j in state.jobs if j.kind == kind)
    if job.live is None:
        raise PlanError("job_missing", "The job was deleted on PVE/PBS; restore it, or delete the plan.")
    if job.drift_state is None:
        raise PlanError("no_drift", "The job matches the plan; nothing to adopt.")
    if kind == "vzdump":
        if plan.selection_mode == "tags" and any(d["field"] == "vmid" for d in job.drift):
            raise PlanError(
                "tags_selection",
                "This plan selects guests by tag; a VMID list changed on PVE can't be adopted. Restore it, or "
                "change the plan's tags or selection.",
            )
        plan_fields_from_vzdump(plan, job.live)
    else:
        plan_fields_from_prune(plan, job.live)
    row.applied = job.live
    row.drift_state, row.drift, row.drift_since = None, [], None
    _audit(db, plan, "backup_plan_drift_adopted", user_id, {"kind": kind, "drift": job.drift}, cid)
    db.commit()


def plan_fields_from_vzdump(plan: BackupPlan, live: dict[str, str]) -> None:
    plan.schedule = live.get("schedule", plan.schedule)
    plan.storage = live.get("storage", plan.storage)
    plan.mode = live.get("mode", "snapshot")
    plan.notes_template = live.get("notes-template", "")
    plan.mailnotification = live.get("mailnotification")
    plan.mailto = live.get("mailto")
    plan.enabled = live.get("enabled", "1") == "1"
    plan.node = live.get("node")
    if plan.selection_mode == "tags":
        return
    if live.get("all") == "1":
        plan.selection_mode, plan.vmids, plan.pool = "all", [], None
        plan.exclude_vmids = [int(v) for v in live.get("exclude", "").split(",") if v]
    elif live.get("pool"):
        plan.selection_mode, plan.pool, plan.vmids, plan.exclude_vmids = "pool", live["pool"], [], []
    else:
        plan.selection_mode, plan.pool, plan.exclude_vmids = "vmids", None, []
        plan.vmids = [int(v) for v in live.get("vmid", "").split(",") if v]


def plan_fields_from_prune(plan: BackupPlan, live: dict[str, str]) -> None:
    for rule in render.KEEP_RULES:
        value = live.get(f"keep-{rule}")
        setattr(plan, f"keep_{rule}", int(value) if value else None)
    plan.prune_schedule = live.get("schedule", plan.prune_schedule)


def _keep_from_prune_backups(value: str | None) -> dict[str, int]:
    parts = dict(p.split("=", 1) for p in (value or "").split(",") if "=" in p)
    return {k[5:]: int(v) for k, v in parts.items() if k.startswith("keep-") and k != "keep-all" and int(v) > 0}


def adopt_job(
    db: Session,
    settings: Settings,
    *,
    cluster: PveCluster,
    vzdump_job_id: str,
    customer_id: uuid.UUID,
    name: str,
    protection_policy_id: uuid.UUID | None,
    user_id: uuid.UUID,
    cid=None,
) -> BackupPlan:
    """Builds a plan from an existing vzdump job, and the PBS prune job on its
    namespace if there is exactly one, without changing either. What the
    plan would render differently (the managed comment, retention moved out of
    the vzdump job) shows up as pending changes for the next apply."""
    if (
        db.query(BackupPlanJob)
        .join(BackupPlan)
        .filter(
            BackupPlan.pve_cluster_id == cluster.id,
            BackupPlanJob.kind == "vzdump",
            BackupPlanJob.remote_id == vzdump_job_id,
        )
        .first()
    ):
        raise PlanError("already_managed", "This backup job already belongs to a plan.")
    trust, token = cluster_access(db, settings, cluster)
    jobs, error = pve_api.list_vzdump_jobs_raw(
        cluster.host, cluster.port, trust, token, settings.connectivity_timeout_seconds
    )
    if error is not None:
        raise PlanError("pve_unreachable", f"Could not read the PVE backup jobs: {error}", 502)
    raw = next((j for j in jobs or [] if j["id"] == vzdump_job_id), None)
    if raw is None:
        raise PlanError("job_not_found", f"PVE has no backup job {vzdump_job_id!r}.", 404)
    live = render.normalize_vzdump(raw)
    plan = BackupPlan(
        customer_id=customer_id,
        name=name,
        pve_cluster_id=cluster.id,
        selection_mode="vmids",
        vmids=[],
        tags=[],
        exclude_vmids=[],
        schedule=live.get("schedule", ""),
        storage=live.get("storage", ""),
        protection_policy_id=protection_policy_id,
        resolved_vmids=[],
    )
    plan_fields_from_vzdump(plan, live)
    db.add(plan)
    db.flush()
    datastore = resolve_target(db, settings, plan)
    instance = db.get(PbsInstance, datastore.pbs_instance_id)
    ptrust, ptoken = pbs_access(db, settings, instance)
    prune = pbs_api.list_prune_jobs(instance.host, instance.port, ptrust, ptoken, settings.connectivity_timeout_seconds)
    if not prune.reachable:
        raise PlanError("pbs_unreachable", f"Could not read the PBS prune jobs: {prune.error}", 502)
    exact = [
        j for j in prune.jobs or [] if not j.disable and j.store == datastore.name and (j.ns or "") == plan.namespace
    ]
    if len(exact) > 1:
        raise PlanError(
            "several_prune_jobs",
            f"Namespace {plan.namespace or '(root)'} has {len(exact)} PBS prune jobs ({', '.join(j.id for j in exact)}); "
            "keep one and adopt again.",
        )
    now = datetime.now(UTC)
    db.add(BackupPlanJob(plan_id=plan.id, kind="vzdump", remote_id=vzdump_job_id, applied=live, applied_at=now))
    if exact:
        prune_live = render.normalize_prune(exact[0])
        plan_fields_from_prune(plan, prune_live)
        db.add(
            BackupPlanJob(
                plan_id=plan.id,
                kind="prune",
                pbs_instance_id=instance.id,
                remote_id=exact[0].id,
                applied=prune_live,
                applied_at=now,
            )
        )
    else:
        for rule, count in _keep_from_prune_backups(live.get("prune-backups")).items():
            setattr(plan, f"keep_{rule}", count)
    plan.applied_at = now
    _audit(
        db,
        plan,
        "backup_plan_adopted",
        user_id,
        {"vzdump_job": vzdump_job_id, "prune_job": exact[0].id if exact else None},
        cid,
    )
    db.commit()
    return plan


# --- The regular check ---------------------------------------------------------------------------


def _assign_policy(db: Session, plan: BackupPlan, covered: list[int], guests: list[RemoteGuest]) -> None:
    """Decision D: workloads the plan backs up get its Protection Policy,
    unless they already have one."""
    if plan.protection_policy_id is None or plan.datastore_id is None:
        return
    types = {g.vmid: _PVE_TO_PBS_TYPE.get(g.guest_type) for g in guests}
    for vmid in covered:
        group = (
            db.query(BackupGroup)
            .filter_by(
                datastore_id=plan.datastore_id,
                namespace=plan.namespace,
                backup_type=types.get(vmid) or "vm",
                backup_id=str(vmid),
                superseded_at=None,
                removed_from_pbs_at=None,
            )
            .one_or_none()
        )
        if group is not None and group.protection_policy_id is None:
            group.protection_policy_id = plan.protection_policy_id


def check_plan(db: Session, settings: Settings, plan: BackupPlan, live: Live) -> None:
    datastore = db.get(Datastore, plan.datastore_id) if plan.datastore_id else None
    if datastore is None:
        raise PlanError("datastore_missing", "The plan's datastore is no longer in RESURGAM.")
    state = compute_state(db, plan, datastore, live)
    now = datetime.now(UTC)
    vz = next(j for j in state.jobs if j.kind == "vzdump")
    row = _row(db, plan, "vzdump")
    # Tag selection: the plan's own rendering follows the tags, written only
    # while nobody changed the job's VMID list on PVE (decision C).
    if (
        plan.selection_mode == "tags"
        and row is not None
        and vz.live is not None
        and state.covered
        and vz.desired["vmid"] != row.applied.get("vmid")
        and vz.live.get("vmid") == row.applied.get("vmid")
    ):
        cluster = db.get(PveCluster, plan.pve_cluster_id)
        trust, token = cluster_access(db, settings, cluster)
        pve_api.update_vzdump_job(
            cluster.host,
            cluster.port,
            trust,
            token,
            settings.connectivity_timeout_seconds,
            job_id=row.remote_id,
            changes={"vmid": vz.desired["vmid"]},
        )
        _audit(
            db,
            plan,
            "backup_plan_tag_selection_updated",
            None,
            {"from": row.applied.get("vmid"), "to": vz.desired["vmid"]},
        )
        row.applied = {**row.applied, "vmid": vz.desired["vmid"]}
        vz.live = {**vz.live, "vmid": vz.desired["vmid"]}
        vz.applied = dict(row.applied)
        _drift(db, plan, vz)
    for job in state.jobs:
        job_row = _row(db, plan, job.kind)
        if job_row is None:
            continue
        if job.drift_state and not job_row.drift_state:
            job_row.drift_since = now
        if not job.drift_state:
            job_row.drift_since = None
        job_row.drift_state, job_row.drift, job_row.checked_at = job.drift_state, job.drift, now
    plan.resolved_vmids = state.covered
    _assign_policy(db, plan, state.covered, live.guests)
    plan.checked_at, plan.check_error = now, None


def run_due_backup_plan_checks(db: Session, settings: Settings, interval_minutes: int) -> int:
    """Checks every applied plan not checked within the collector interval.
    One plan's failure never stops the others."""
    cutoff = datetime.now(UTC) - timedelta(minutes=interval_minutes)
    plan_ids = list(
        db.execute(
            select(BackupPlan.id).where(
                BackupPlan.applied_at.isnot(None),
                (BackupPlan.checked_at.is_(None)) | (BackupPlan.checked_at <= cutoff),
            )
        ).scalars()
    )
    checked = 0
    for plan_id in plan_ids:
        plan = db.get(BackupPlan, plan_id)
        try:
            datastore = db.get(Datastore, plan.datastore_id) if plan.datastore_id else None
            if datastore is None:
                raise PlanError("datastore_missing", "The plan's datastore is no longer in RESURGAM.")
            check_plan(db, settings, plan, load_live(db, settings, plan, datastore))
            db.commit()
            checked += 1
        except Exception as exc:  # noqa: BLE001 - one plan must not stop the others or the collector
            db.rollback()
            plan = db.get(BackupPlan, plan_id)
            plan.checked_at = datetime.now(UTC)
            plan.check_error = exc.message if isinstance(exc, PlanError) else str(exc)
            db.commit()
            logger.warning("backup plan %s: check failed: %s", plan_id, plan.check_error)
    return checked
