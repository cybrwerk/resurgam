"""YARA malware scan of backups (ADR 0036): scans, hits, accepting false
positives, scheduled workloads, settings and rules."""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, File, Path, Query, Request, UploadFile
from sqlalchemy.orm import Session

from resurgam_api.auth.dependency import get_current_user, require_role
from resurgam_api.auth.models import AuthenticatedUser
from resurgam_api.auth.scope import (
    effective_group_customer_id,
    require_restore_access,
    restore_visible_customer_ids,
    visible_customer_ids,
)
from resurgam_api.config import Settings, get_settings
from resurgam_api.db import get_db
from resurgam_api.errors import ResurgamApiError
from resurgam_api.inventory.workload_label import workload_label
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.datastore import Datastore, DatastoreCustomerAssignment
from resurgam_api.models.identity import RoleKey, User
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.pve import PveCluster
from resurgam_api.models.tenancy import Customer
from resurgam_api.models.yara import (
    YaraHitAcceptance,
    YaraRuleset,
    YaraScan,
    YaraScanHit,
    YaraScanStatus,
    YaraScanWorkload,
)
from resurgam_api.schemas.yara import (
    YaraHitAcceptanceOut,
    YaraHitAcceptRequest,
    YaraHitOut,
    YaraRulesetOut,
    YaraRuleSourceDeleteOut,
    YaraRuleSourceOut,
    YaraRulesOut,
    YaraScanCreateRequest,
    YaraScanDetailOut,
    YaraScanOut,
    YaraScansOut,
    YaraScheduleRequest,
    YaraSettingsBody,
    YaraSettingsOut,
    YaraVolumeOut,
    YaraWorkloadOut,
    YaraWorkloadsOut,
)
from resurgam_api.yara import rules as yara_rules
from resurgam_api.yara import scans as yara_scans
from resurgam_api.yara.engine import ENGINE_VERSION, YaraEngineMissing, engine_path

router = APIRouter(prefix="/yara", tags=["yara"])

_require_platform_admin = require_role(RoleKey.PLATFORM_ADMIN)
_HISTORY = 10


def _correlation_id(request: Request) -> str | None:
    return getattr(request.state, "correlation_id", None)


def _user_label(db: Session, user_id: uuid.UUID | None) -> str | None:
    if user_id is None:
        return None
    user = db.get(User, user_id)
    return (user.display_name or user.email) if user else None


def _audit(db: Session, request: Request, user: AuthenticatedUser, action: str, target_type: str, target_id, detail):
    db.add(
        AuditEvent(
            actor_user_id=user.user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            correlation_id=_correlation_id(request),
            detail=detail,
        )
    )


def _rules_error(exc: yara_rules.RulesError) -> ResurgamApiError:
    status = 404 if exc.code == "not_found" else 502 if exc.code == "yara_forge_download" else 400
    return ResurgamApiError(code=exc.code, message=exc.message, status_code=status)


def _engine_missing() -> ResurgamApiError:
    return ResurgamApiError(
        code="yara_engine_missing",
        message="This backend has no YARA-X engine (it ships in the appliance image), so rules cannot be checked.",
        status_code=503,
    )


def _scan_error(exc: yara_scans.ScanError) -> ResurgamApiError:
    return ResurgamApiError(code=exc.code, message=exc.message, status_code=exc.status_code)


# --- shapes -----------------------------------------------------------------------


class _Lookups:
    def __init__(self, db: Session) -> None:
        self.datastores = {d.id: d for d in db.query(Datastore).all()}
        self.customers = {c.id: c.name for c in db.query(Customer).all()}
        self.assignments = {a.datastore_id: a for a in db.query(DatastoreCustomerAssignment).all()}

    def customer_id(self, group: BackupGroup) -> uuid.UUID | None:
        return effective_group_customer_id(group, self.assignments.get(group.datastore_id))

    def customer_name(self, group: BackupGroup) -> str | None:
        customer_id = self.customer_id(group)
        return self.customers.get(customer_id) if customer_id else None

    def datastore_name(self, group: BackupGroup) -> str:
        datastore = self.datastores.get(group.datastore_id)
        return datastore.name if datastore else "?"


def _scan_out(
    db: Session,
    scan: YaraScan,
    group: BackupGroup,
    lookups: _Lookups,
    counts: tuple[int, int],
    rulesets: dict[uuid.UUID, YaraRuleset],
    users: dict[uuid.UUID, str | None],
    cls=YaraScanOut,
    **extra,
):
    ruleset = rulesets.get(scan.ruleset_id)
    return cls(
        id=scan.id,
        backup_group_id=scan.backup_group_id,
        backup_snapshot_id=scan.backup_snapshot_id,
        workload_label=workload_label(group),
        datastore_name=lookups.datastore_name(group),
        customer_name=lookups.customer_name(group),
        snapshot_time=scan.snapshot_time,
        trigger=scan.trigger,
        runner=scan.runner,
        full_scan=scan.full_scan,
        status=scan.status,
        verdict=yara_scans.verdict(scan, counts[0]),
        open_hits=counts[0],
        total_hits=counts[1],
        requested_by=users.get(scan.requested_by_user_id) if scan.requested_by_user_id else None,
        ruleset_id=scan.ruleset_id,
        ruleset_created_at=ruleset.created_at if ruleset else None,
        created_at=scan.created_at,
        claimed_at=scan.claimed_at,
        finished_at=scan.finished_at,
        cancel_requested=scan.cancel_requested_at is not None and scan.status == YaraScanStatus.RUNNING.value,
        error=scan.error,
        progress=scan.progress or {},
        incremental=scan.incremental,
        files_total=scan.files_total,
        files_scanned=scan.files_scanned,
        files_unchanged=scan.files_unchanged,
        files_too_large=scan.files_too_large,
        files_unscannable=scan.files_unscannable,
        files_errors=scan.files_errors,
        bytes_scanned=scan.bytes_scanned,
        time_limit_reached=scan.time_limit_reached,
        volumes=[
            YaraVolumeOut(
                name=v.get("name"),
                archive=v.get("archive"),
                partition=v.get("partition"),
                fstype=v.get("fstype"),
                mounted=bool(v.get("mounted")),
                reason=v.get("reason"),
                detail=v.get("detail"),
            )
            for v in scan.volumes or []
        ],
        teardown_pending=scan.teardown_state == "pending",
        **extra,
    )


def _users(db: Session, ids: set) -> dict[uuid.UUID, str | None]:
    ids = {i for i in ids if i is not None}
    if not ids:
        return {}
    return {u.id: u.display_name or u.email for u in db.query(User).filter(User.id.in_(ids)).all()}


def _ruleset_out(ruleset: YaraRuleset) -> YaraRulesetOut:
    return YaraRulesetOut(
        id=ruleset.id,
        sha256=ruleset.sha256,
        rule_count=ruleset.rule_count,
        engine_version=ruleset.engine_version,
        change=ruleset.change,
        created_at=ruleset.created_at,
        sources=[
            YaraRuleSourceOut(
                namespace=s["namespace"],
                name=s.get("name") or s["namespace"],
                kind=s.get("kind", "upload"),
                sha256=s.get("sha256", ""),
                size=int(s.get("size") or 0),
                rule_count=int(s.get("rule_count") or 0),
                added_at=s.get("added_at"),
                added_by=s.get("added_by"),
                forge_release=s.get("forge_release"),
            )
            for s in ruleset.sources
        ],
    )


def _scan_scope(user: AuthenticatedUser) -> set[uuid.UUID] | None:
    """Scan details show file paths from inside backups: restore-operator scope."""
    return None if user.has_role(RoleKey.PLATFORM_ADMIN) else restore_visible_customer_ids(user)


def _scan_or_404(db: Session, scan_id: uuid.UUID, user: AuthenticatedUser, *, for_update: bool = False):
    query = db.query(YaraScan).filter_by(id=scan_id)
    if for_update:
        query = query.with_for_update()
    scan = query.one_or_none()
    group = db.get(BackupGroup, scan.backup_group_id) if scan else None
    if scan is None or group is None:
        raise ResurgamApiError(code="not_found", message="Scan not found.", status_code=404)
    try:
        require_restore_access(db, user, group)
    except ResurgamApiError:
        raise ResurgamApiError(code="not_found", message="Scan not found.", status_code=404) from None
    return scan, group


# --- scans -------------------------------------------------------------------------


@router.get("/scans", response_model=YaraScansOut, summary="List malware scans")
def list_yara_scans(
    backup_group_id: uuid.UUID | None = Query(default=None, description="Only scans of this workload."),
    limit: int = Query(default=200, ge=1, le=1000, description="At most this many scans, newest first."),
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> YaraScansOut:
    """Scans of the workloads whose backups the caller may restore (`restore_operator`
    of the customer or `platform_admin`), newest first, with verdict and counts."""
    scope = _scan_scope(user)
    query = db.query(YaraScan).order_by(YaraScan.created_at.desc())
    if backup_group_id is not None:
        query = query.filter(YaraScan.backup_group_id == backup_group_id)
    lookups = _Lookups(db)
    groups: dict[uuid.UUID, BackupGroup] = {}
    picked: list[YaraScan] = []
    for scan in query.limit(5000).all():
        group = groups.get(scan.backup_group_id) or db.get(BackupGroup, scan.backup_group_id)
        if group is None:
            continue
        groups[group.id] = group
        if scope is not None and lookups.customer_id(group) not in scope:
            continue
        picked.append(scan)
        if len(picked) >= limit:
            break
    counts = yara_scans.open_hit_counts(db, [s for s in picked if s.status == YaraScanStatus.COMPLETED.value])
    rulesets = {r.id: r for r in db.query(YaraRuleset).filter(YaraRuleset.id.in_({s.ruleset_id for s in picked}))}
    users = _users(db, {s.requested_by_user_id for s in picked})
    return YaraScansOut(
        scans=[
            _scan_out(db, s, groups[s.backup_group_id], lookups, counts.get(s.id, (0, 0)), rulesets, users)
            for s in picked
        ]
    )


@router.get("/scans/{scan_id}", response_model=YaraScanDetailOut, summary="One malware scan with its hits")
def get_yara_scan(
    scan_id: uuid.UUID = Path(description="Scan id."),
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> YaraScanDetailOut:
    """A scan with every hit (open ones first) and its error samples."""
    scan, group = _scan_or_404(db, scan_id, user)
    accepted = yara_scans.acceptance_keys(db, [group.id])
    hits = db.query(YaraScanHit).filter_by(scan_id=scan.id).all()
    users = _users(db, {a.created_by_user_id for a in accepted.values()} | {scan.requested_by_user_id})
    hit_outs = []
    for hit in hits:
        acceptance = accepted.get(yara_scans.hit_key(scan, hit))
        hit_outs.append(
            YaraHitOut(
                id=hit.id,
                path=hit.path,
                rule=hit.rule,
                namespace=hit.namespace,
                tags=list(hit.tags or []),
                description=hit.description,
                unchanged=hit.unchanged,
                acceptance=YaraHitAcceptanceOut(
                    reason=acceptance.reason,
                    accepted_by=users.get(acceptance.created_by_user_id),
                    accepted_at=acceptance.created_at,
                )
                if acceptance
                else None,
            )
        )
    hit_outs.sort(key=lambda h: (h.acceptance is not None, h.path, h.rule))
    open_count = sum(1 for h in hit_outs if h.acceptance is None)
    rulesets = {scan.ruleset_id: db.get(YaraRuleset, scan.ruleset_id)}
    return _scan_out(
        db,
        scan,
        group,
        _Lookups(db),
        (open_count, len(hit_outs)),
        rulesets,
        users,
        cls=YaraScanDetailOut,
        hits=hit_outs,
        error_samples=list(scan.error_samples or []),
    )


@router.post("/scans", response_model=YaraScanOut, status_code=201, summary="Scan a backup for malware")
def create_yara_scan(
    body: YaraScanCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> YaraScanOut:
    """Queues a scan of one backup with the active rules. A VM backup is scanned by the scan
    cluster's lab agent in a disposable, offline helper VM; a container or host backup on the
    appliance itself, read with the Proxmox file-restore tools. Needs restore access
    to the workload (`restore_operator` of its customer or `platform_admin`).
    Audited."""
    snapshot = db.get(BackupSnapshot, body.backup_snapshot_id)
    group = db.get(BackupGroup, snapshot.backup_group_id) if snapshot else None
    if snapshot is None or group is None:
        raise ResurgamApiError(code="not_found", message="Backup not found.", status_code=404)
    require_restore_access(db, user, group)
    try:
        scan = yara_scans.queue_scan(
            db, group, snapshot, trigger="manual", user_id=user.user_id, full_scan=body.full_scan
        )
    except yara_scans.ScanError as exc:
        raise _scan_error(exc) from exc
    yara_scans.record_audit(
        db,
        scan,
        "yara_scan_requested",
        actor_user_id=user.user_id,
        detail={"full_scan": body.full_scan},
        correlation_id=_correlation_id(request),
    )
    db.commit()
    lookups = _Lookups(db)
    rulesets = {scan.ruleset_id: db.get(YaraRuleset, scan.ruleset_id)}
    return _scan_out(db, scan, group, lookups, (0, 0), rulesets, _users(db, {user.user_id}))


@router.post("/scans/{scan_id}/cancel", response_model=YaraScanOut, summary="Cancel a malware scan")
def cancel_yara_scan(
    request: Request,
    scan_id: uuid.UUID = Path(description="Scan id."),
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> YaraScanOut:
    """A queued scan is cancelled at once; a running one is stopped at its next progress
    report (within about a minute on a lab agent, seconds on the appliance). Audited."""
    scan, group = _scan_or_404(db, scan_id, user, for_update=True)
    now = datetime.now(UTC)
    if scan.status == YaraScanStatus.QUEUED.value:
        yara_scans.finish(scan, YaraScanStatus.CANCELLED.value, now=now)
    elif scan.status == YaraScanStatus.RUNNING.value:
        scan.cancel_requested_at = scan.cancel_requested_at or now
    else:
        raise ResurgamApiError(code="yara_scan_finished", message="This scan has already ended.", status_code=409)
    yara_scans.record_audit(
        db, scan, "yara_scan_cancelled", actor_user_id=user.user_id, correlation_id=_correlation_id(request)
    )
    db.commit()
    rulesets = {scan.ruleset_id: db.get(YaraRuleset, scan.ruleset_id)}
    return _scan_out(db, scan, group, _Lookups(db), (0, 0), rulesets, _users(db, {scan.requested_by_user_id}))


@router.post("/hit-acceptances", response_model=YaraHitOut, status_code=201, summary="Accept a hit as false positive")
def accept_yara_hit(
    body: YaraHitAcceptRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> YaraHitOut:
    """Accepts this rule on this path of this workload as a false positive, for
    every scan before and after. `platform_admin` only; append-only and audited."""
    hit = db.get(YaraScanHit, body.hit_id)
    scan = db.get(YaraScan, hit.scan_id) if hit else None
    if hit is None or scan is None:
        raise ResurgamApiError(code="not_found", message="Hit not found.", status_code=404)
    key = yara_scans.hit_key(scan, hit)
    if key in yara_scans.acceptance_keys(db, [scan.backup_group_id]):
        raise ResurgamApiError(code="already_accepted", message="This hit is already accepted.", status_code=409)
    now = datetime.now(UTC)
    row = YaraHitAcceptance(
        backup_group_id=scan.backup_group_id,
        path=hit.path,
        namespace=hit.namespace,
        rule=hit.rule,
        reason=body.reason,
        created_by_user_id=user.user_id,
        created_at=now,
    )
    db.add(row)
    db.flush()
    group = db.get(BackupGroup, scan.backup_group_id)
    _audit(
        db,
        request,
        user,
        "yara_hit_accepted",
        "backup_group",
        scan.backup_group_id,
        {
            "workload": workload_label(group) if group else None,
            "path": hit.path,
            "rule": f"{hit.namespace}:{hit.rule}",
            "scan_id": str(scan.id),
            "reason": body.reason,
        },
    )
    db.commit()
    return YaraHitOut(
        id=hit.id,
        path=hit.path,
        rule=hit.rule,
        namespace=hit.namespace,
        tags=list(hit.tags or []),
        description=hit.description,
        unchanged=hit.unchanged,
        acceptance=YaraHitAcceptanceOut(
            reason=row.reason, accepted_by=_user_label(db, user.user_id), accepted_at=row.created_at
        ),
    )


# --- workloads ---------------------------------------------------------------------


@router.get("/workloads", response_model=YaraWorkloadsOut, summary="Scan state per workload")
def list_yara_workloads(
    db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)
) -> YaraWorkloadsOut:
    """Every visible workload (VM, container or host) that was scanned or is scheduled: the newest
    scan's verdict, the last clean backup and whether it is scheduled. Same
    customer scope as every other workload view."""
    scope = visible_customer_ids(user)
    lookups = _Lookups(db)
    candidate_ids = {row[0] for row in db.query(YaraScan.backup_group_id).distinct()} | {
        row.backup_group_id for row in db.query(YaraScanWorkload).all()
    }
    groups = [
        g
        for g in (db.query(BackupGroup).filter(BackupGroup.id.in_(candidate_ids)).all() if candidate_ids else [])
        if scope is None or lookups.customer_id(g) in scope
    ]
    states = yara_scans.workload_states(db, groups)
    rank = {"hits": 0, "incomplete": 1, None: 2, "clean": 3}
    out = []
    for group in groups:
        state = states[group.id]
        out.append(
            YaraWorkloadOut(
                backup_group_id=group.id,
                workload_label=workload_label(group),
                datastore_name=lookups.datastore_name(group),
                customer_name=lookups.customer_name(group),
                scheduled=state.scheduled,
                latest_scan_id=state.latest.id if state.latest else None,
                latest_snapshot_time=state.latest.snapshot_time if state.latest else None,
                latest_verdict=state.latest_verdict,
                latest_open_hits=state.latest_open_hits,
                last_clean_snapshot_time=state.last_clean_snapshot_time,
                active_scan_id=state.active.id if state.active else None,
                active_scan_status=state.active.status if state.active else None,
            )
        )
    out.sort(key=lambda w: (rank[w.latest_verdict], w.workload_label.lower()))
    return YaraWorkloadsOut(workloads=out)


@router.put("/workloads/{backup_group_id}/schedule", response_model=YaraWorkloadOut, summary="Scan a workload daily")
def set_yara_workload_schedule(
    body: YaraScheduleRequest,
    request: Request,
    backup_group_id: uuid.UUID = Path(description="The workload (backup group)."),
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> YaraWorkloadOut:
    """Switches the daily scan of a workload's newest backup on or off (VM, container or host).
    `platform_admin` only; audited."""
    group = db.get(BackupGroup, backup_group_id)
    if group is None:
        raise ResurgamApiError(code="not_found", message="Workload not found.", status_code=404)
    if group.backup_type not in ("vm", *yara_scans.APPLIANCE_BACKUP_TYPES):
        raise ResurgamApiError(
            code="yara_unsupported_backup_type",
            message=f"Backups of type {group.backup_type} cannot be scanned.",
            status_code=400,
        )
    row = db.get(YaraScanWorkload, group.id)
    if body.scheduled and row is None:
        db.add(YaraScanWorkload(backup_group_id=group.id, created_by_user_id=user.user_id))
    elif not body.scheduled and row is not None:
        db.delete(row)
    _audit(
        db,
        request,
        user,
        "yara_schedule_updated",
        "backup_group",
        group.id,
        {"workload": workload_label(group), "scheduled": body.scheduled},
    )
    db.commit()
    lookups = _Lookups(db)
    state = yara_scans.workload_states(db, [group])[group.id]
    return YaraWorkloadOut(
        backup_group_id=group.id,
        workload_label=workload_label(group),
        datastore_name=lookups.datastore_name(group),
        customer_name=lookups.customer_name(group),
        scheduled=state.scheduled,
        latest_scan_id=state.latest.id if state.latest else None,
        latest_snapshot_time=state.latest.snapshot_time if state.latest else None,
        latest_verdict=state.latest_verdict,
        latest_open_hits=state.latest_open_hits,
        last_clean_snapshot_time=state.last_clean_snapshot_time,
        active_scan_id=state.active.id if state.active else None,
        active_scan_status=state.active.status if state.active else None,
    )


# --- settings and rules --------------------------------------------------------------


def _settings_out(db: Session) -> YaraSettingsOut:
    settings = yara_rules.get_settings(db)
    cluster = yara_scans.scan_cluster(db, settings)
    return YaraSettingsOut(
        scan_cluster_id=settings.scan_cluster_id,
        forge_package=settings.forge_package,
        forge_auto_update=settings.forge_auto_update,
        scan_on_anomaly=settings.scan_on_anomaly,
        window_start_hour=settings.window_start_hour,
        window_end_hour=settings.window_end_hour,
        helper_cores=settings.helper_cores,
        helper_memory_mb=settings.helper_memory_mb,
        skip_larger_mb=settings.skip_larger_mb,
        file_timeout_seconds=settings.file_timeout_seconds,
        max_scan_hours=settings.max_scan_hours,
        full_rescan_days=settings.full_rescan_days,
        scan_cluster_problems=yara_scans.cluster_problems(cluster),
        appliance_problems=yara_scans.appliance_problems(),
        forge_release=settings.forge_release,
        forge_checked_at=settings.forge_checked_at,
        forge_error=settings.forge_error,
    )


@router.get("/settings", response_model=YaraSettingsOut, summary="Malware scan settings")
def get_yara_settings(
    db: Session = Depends(get_db), user: AuthenticatedUser = Depends(_require_platform_admin)
) -> YaraSettingsOut:
    """The platform's scan settings and what the scan cluster still lacks.
    `platform_admin` only."""
    out = _settings_out(db)
    db.commit()  # the settings row is created on first read
    return out


@router.put("/settings", response_model=YaraSettingsOut, summary="Change the malware scan settings")
def update_yara_settings(
    body: YaraSettingsBody,
    request: Request,
    db: Session = Depends(get_db),
    app_settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> YaraSettingsOut:
    """Saves the settings. Switching the YARA Forge package downloads it at once
    (or removes it, for `off`) and creates a new rule set; a download or compile
    failure refuses the whole change. `platform_admin` only; audited."""
    if body.scan_cluster_id is not None:
        cluster = db.get(PveCluster, body.scan_cluster_id)
        if cluster is None or not cluster.is_lab_compute:
            raise ResurgamApiError(code="not_found", message="Lab cluster not found.", status_code=404)
    settings = yara_rules.get_settings(db, for_update=True)
    before = _settings_out(db).model_dump(mode="json")
    package_changed = body.forge_package != settings.forge_package
    for field, value in body.model_dump().items():
        setattr(settings, field, value)
    settings.updated_at = datetime.now(UTC)
    if package_changed:
        try:
            yara_rules.apply_forge(
                db,
                app_settings.yara_engine_path,
                settings,
                user_id=user.user_id,
                user_label=_user_label(db, user.user_id),
            )
        except YaraEngineMissing:
            db.rollback()
            raise _engine_missing() from None
        except yara_rules.RulesError as exc:
            db.rollback()
            raise _rules_error(exc) from exc
    after = _settings_out(db).model_dump(mode="json")
    _audit(db, request, user, "yara_settings_updated", "yara_settings", None, {"before": before, "after": after})
    db.commit()
    return _settings_out(db)


def _rules_out(db: Session, app_settings: Settings) -> YaraRulesOut:
    rulesets = db.query(YaraRuleset).order_by(YaraRuleset.created_at.desc(), YaraRuleset.id).limit(_HISTORY + 1).all()
    return YaraRulesOut(
        engine_available=engine_path(app_settings.yara_engine_path) is not None,
        engine_version=ENGINE_VERSION,
        active=_ruleset_out(rulesets[0]) if rulesets else None,
        history=[_ruleset_out(r) for r in rulesets[1:]],
    )


@router.get("/rules", response_model=YaraRulesOut, summary="YARA rules")
def get_yara_rules(
    db: Session = Depends(get_db),
    app_settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> YaraRulesOut:
    """The active rule set with its files, earlier sets, and whether the engine
    is available. `platform_admin` only."""
    return _rules_out(db, app_settings)


@router.post("/rules/forge-refresh", response_model=YaraRulesOut, summary="Refresh YARA Forge now")
def refresh_yara_forge(
    request: Request,
    db: Session = Depends(get_db),
    app_settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> YaraRulesOut:
    """Downloads the configured YARA Forge package now; a new rule set is created
    only when the rules changed. `platform_admin` only; audited."""
    settings = yara_rules.get_settings(db, for_update=True)
    if settings.forge_package == "off":
        raise ResurgamApiError(
            code="yara_forge_off", message="Pick a YARA Forge package in the settings first.", status_code=409
        )
    try:
        ruleset = yara_rules.apply_forge(
            db, app_settings.yara_engine_path, settings, user_id=user.user_id, user_label=_user_label(db, user.user_id)
        )
    except YaraEngineMissing:
        db.rollback()
        raise _engine_missing() from None
    except yara_rules.RulesError as exc:
        db.commit()  # keep the recorded error and check time
        raise _rules_error(exc) from exc
    _audit(
        db,
        request,
        user,
        "yara_rules_forge_refreshed",
        "yara_ruleset",
        ruleset.id if ruleset else None,
        {"release": settings.forge_release, "changed": ruleset is not None},
    )
    db.commit()
    return _rules_out(db, app_settings)


@router.post("/rules/uploads", response_model=YaraRulesOut, status_code=201, summary="Upload YARA rules")
async def upload_yara_rules(
    request: Request,
    file: UploadFile = File(description="A `.yar` file (UTF-8, at most 16 MiB). Replaces an upload of the same name."),
    db: Session = Depends(get_db),
    app_settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> YaraRulesOut:
    """Adds a rule file in its own namespace (`own_<file name>`) and creates a new
    rule set, after compiling it together with the other files. Refused with the
    compiler's message when it does not compile. `platform_admin` only; audited."""
    content = await file.read(yara_rules.MAX_UPLOAD_BYTES + 1)
    filename = file.filename or "rules.yar"
    try:
        ruleset = yara_rules.add_upload(
            db,
            app_settings.yara_engine_path,
            filename=filename,
            content=content,
            user_id=user.user_id,
            user_label=_user_label(db, user.user_id),
        )
    except YaraEngineMissing:
        raise _engine_missing() from None
    except yara_rules.RulesError as exc:
        raise _rules_error(exc) from exc
    _audit(
        db,
        request,
        user,
        "yara_rules_uploaded",
        "yara_ruleset",
        ruleset.id,
        {"file": filename[:200], "namespace": yara_rules.upload_namespace(filename), "rules": ruleset.rule_count},
    )
    db.commit()
    return _rules_out(db, app_settings)


@router.delete(
    "/rules/sources/{namespace}", response_model=YaraRuleSourceDeleteOut, summary="Remove an uploaded rule file"
)
def delete_yara_rule_source(
    request: Request,
    namespace: str = Path(description="The rule file's namespace (`own_<file>`)."),
    db: Session = Depends(get_db),
    app_settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(_require_platform_admin),
) -> YaraRuleSourceDeleteOut:
    """Removes an uploaded rule file (YARA Forge is switched off in the settings
    instead) and creates a new rule set. `platform_admin` only; audited."""
    if namespace == yara_rules.FORGE_NAMESPACE:
        raise ResurgamApiError(
            code="yara_forge_source",
            message="Switch YARA Forge off in the settings to remove it.",
            status_code=409,
        )
    try:
        ruleset = yara_rules.remove_source(db, app_settings.yara_engine_path, namespace, user_id=user.user_id)
    except YaraEngineMissing:
        raise _engine_missing() from None
    except yara_rules.RulesError as exc:
        raise _rules_error(exc) from exc
    _audit(db, request, user, "yara_rules_removed", "yara_ruleset", ruleset.id, {"namespace": namespace})
    db.commit()
    return YaraRuleSourceDeleteOut(active=_ruleset_out(ruleset))
