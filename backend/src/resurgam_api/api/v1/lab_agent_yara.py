"""`resurgam-lab-agent`'s YARA scan backchannel (ADR 0036 §1/§6).

Same auth as every `/lab-agent/*` endpoint (the cluster-scoped agent token); a
scan on another cluster is a 404. The agent lists jobs, claims one scan at a
time, downloads the engine and the rule set, reports every resource as it
creates it (and its progress, whose answer carries a cancel request), then the
result, and the outcome of any later teardown.
"""

import re
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, Path
from fastapi.responses import FileResponse, Response
from sqlalchemy import or_
from sqlalchemy.orm import Session

from resurgam_api.api.v1.lab_agent import _require_lab_agent, _resolve_encryption_keyfile
from resurgam_api.config import Settings, get_settings
from resurgam_api.db import get_db
from resurgam_api.disk_mounts.snapshot_disks import snapshot_path
from resurgam_api.errors import ResurgamApiError
from resurgam_api.models.datastore import Datastore
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.pbs import PbsInstance
from resurgam_api.models.pve import PveCluster
from resurgam_api.models.yara import YaraRuleset, YaraScan, YaraScanHit, YaraScanStatus
from resurgam_api.schemas.yara import (
    YaraAgentClaimOut,
    YaraAgentJobOut,
    YaraAgentProgressOut,
    YaraAgentProgressRequest,
    YaraAgentResultRequest,
    YaraAgentTeardownRequest,
)
from resurgam_api.yara import scans as yara_scans
from resurgam_api.yara.engine import engine_path, engine_sha256
from resurgam_api.yara.helper_config import helper_name, render_user_data, snippet_filename
from resurgam_api.yara.rules import get_settings as get_yara_settings

router = APIRouter(prefix="/lab-agent", tags=["yara"])

_LOOP_DEVICE_RE = re.compile(r"/dev/loop[0-9]{1,5}")
_PROGRESS_KEYS = ("phase", "files_total", "files_to_scan", "files_done", "bytes_done", "hits", "status")


def _scan_for_agent(db: Session, scan_id: uuid.UUID, cluster: PveCluster) -> YaraScan:
    scan = db.query(YaraScan).filter_by(id=scan_id).with_for_update().one_or_none()
    if scan is None or scan.pve_cluster_id != cluster.id:
        raise ResurgamApiError(code="not_found", message="Job not found.", status_code=404)
    return scan


def _snapshot_path_for(db: Session, scan: YaraScan) -> str:
    group = db.get(BackupGroup, scan.backup_group_id)
    return snapshot_path(group.backup_type, group.backup_id, scan.snapshot_time)


@router.get("/yara-scan-jobs", response_model=list[YaraAgentJobOut], summary="YARA scan jobs for this agent")
def list_yara_scan_jobs(
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, description="`Bearer <lab agent token>`."),
) -> list[YaraAgentJobOut]:
    """Queued scans (anomaly scans first, then oldest) and due teardowns on the
    authenticated agent's cluster. A scan must be claimed before acting on it."""
    cluster = _require_lab_agent(db, authorization)
    now = datetime.now(UTC)
    scans = (
        db.query(YaraScan)
        .filter(YaraScan.pve_cluster_id == cluster.id)
        .filter(
            or_(
                YaraScan.status == YaraScanStatus.QUEUED.value,
                (YaraScan.teardown_state == "pending")
                & or_(YaraScan.next_teardown_attempt_at.is_(None), YaraScan.next_teardown_attempt_at <= now),
            )
        )
        .all()
    )
    scans.sort(
        key=lambda s: (
            s.status == YaraScanStatus.QUEUED.value,  # teardowns first
            yara_scans.TRIGGER_RANK.get(s.trigger, 9),
            s.created_at,
        )
    )
    return [
        YaraAgentJobOut(
            id=s.id,
            kind="scan" if s.status == YaraScanStatus.QUEUED.value else "teardown",
            target_node=s.target_node,
            helper_name=helper_name(str(s.id)),
            helper_vmid=s.helper_vmid,
            mapped_devices=list(s.mapped_devices or []),
            data_devices=list(s.data_devices or []),
            snippet_volume=s.snippet_volume,
            snapshot_path=_snapshot_path_for(db, s),
        )
        for s in scans
    ]


@router.post("/yara-scan-jobs/{scan_id}/claim", response_model=YaraAgentClaimOut, summary="Start a YARA scan")
def claim_yara_scan_job(
    scan_id: uuid.UUID = Path(description="Scan id."),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    authorization: str | None = Header(default=None, description="`Bearer <lab agent token>`."),
) -> YaraAgentClaimOut:
    """`queued` -> `running` (row-locked). Refused with 409 `busy` while another
    scan runs on this cluster: one scan at a time per agent."""
    cluster = _require_lab_agent(db, authorization)
    scan = _scan_for_agent(db, scan_id, cluster)
    if scan.status != YaraScanStatus.QUEUED.value:
        raise ResurgamApiError(code="not_queued", message="This scan is not queued.", status_code=409)
    running = (
        db.query(YaraScan.id)
        .filter(YaraScan.pve_cluster_id == cluster.id, YaraScan.status == YaraScanStatus.RUNNING.value)
        .first()
    )
    if running is not None:
        raise ResurgamApiError(code="busy", message="Another scan is running on this cluster.", status_code=409)
    engine = engine_path(settings.yara_engine_path)
    problem = None
    if cluster.disk_mount_helper_template_vmid is None or not cluster.lab_snippet_storage_id:
        problem = "The cluster's share helper template or snippet storage is no longer configured."
    elif engine is None:
        problem = "This RESURGAM backend has no YARA-X engine."
    if problem:
        yara_scans.finish(scan, YaraScanStatus.FAILED.value, error=problem)
        yara_scans.record_audit(db, scan, "yara_scan_failed", actor_user_id=None, detail={"reason": "not_configured"})
        db.commit()
        raise ResurgamApiError(code="not_configured", message=problem, status_code=409)

    group = db.get(BackupGroup, scan.backup_group_id)
    datastore = db.get(Datastore, group.datastore_id)
    pbs = db.get(PbsInstance, datastore.pbs_instance_id)
    ruleset = db.get(YaraRuleset, scan.ruleset_id)
    yara_settings = get_yara_settings(db)
    claim = YaraAgentClaimOut(
        id=scan.id,
        backup_group_id=scan.backup_group_id,
        target_node=scan.target_node,
        helper_name=helper_name(str(scan.id)),
        helper_template_vmid=cluster.disk_mount_helper_template_vmid,
        pbs_host=pbs.host,
        pbs_port=pbs.port,
        pbs_datastore=datastore.name,
        pbs_namespace=group.namespace or "",
        snapshot_path=_snapshot_path_for(db, scan),
        snippet_storage=cluster.lab_snippet_storage_id,
        snippet_filename=snippet_filename(str(scan.id)),
        user_data=render_user_data(str(scan.id), hostname=helper_name(str(scan.id))),
        ruleset_id=ruleset.id,
        ruleset_sha256=ruleset.sha256,
        engine_sha256=engine_sha256(engine),
        helper_cores=yara_settings.helper_cores,
        helper_memory_mb=yara_settings.helper_memory_mb,
        skip_larger_bytes=yara_settings.skip_larger_mb * 1024 * 1024,
        file_timeout_seconds=yara_settings.file_timeout_seconds,
        max_scan_seconds=yara_settings.max_scan_hours * 3600,
        full_rescan_days=yara_settings.full_rescan_days,
        full_scan=scan.full_scan,
        encryption_keyfile=_resolve_encryption_keyfile(db, settings, db.get(BackupSnapshot, scan.backup_snapshot_id)),
    )
    now = datetime.now(UTC)
    scan.status = YaraScanStatus.RUNNING.value
    scan.claimed_at = now
    scan.last_progress_at = now
    scan.progress = {"phase": "starting"}
    yara_scans.record_audit(db, scan, "yara_scan_started", actor_user_id=None)
    db.commit()
    return claim


@router.get("/yara/engine", summary="The YARA-X engine binary", response_class=FileResponse)
def download_yara_engine(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    authorization: str | None = Header(default=None, description="`Bearer <lab agent token>`."),
):
    """The `yr` binary the backend ships (passed into the helper VM, never run on
    the node). Its SHA-256 is in the `X-Resurgam-Sha256` header and the claim."""
    _require_lab_agent(db, authorization)
    engine = engine_path(settings.yara_engine_path)
    if engine is None:
        raise ResurgamApiError(code="yara_engine_missing", message="No YARA-X engine here.", status_code=404)
    return FileResponse(
        engine,
        media_type="application/octet-stream",
        filename="yr",
        headers={"X-Resurgam-Sha256": engine_sha256(engine)},
    )


@router.get("/yara/rulesets/{ruleset_id}", summary="A YARA rule set bundle")
def download_yara_ruleset(
    ruleset_id: uuid.UUID = Path(description="Rule set id from the claim."),
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, description="`Bearer <lab agent token>`."),
) -> Response:
    """The rule set as a gzip'd tar of `<namespace>.yar` files. Only sets that a
    scan on this agent's cluster uses."""
    cluster = _require_lab_agent(db, authorization)
    used = (
        db.query(YaraScan.id).filter(YaraScan.pve_cluster_id == cluster.id, YaraScan.ruleset_id == ruleset_id).first()
    )
    ruleset = db.get(YaraRuleset, ruleset_id) if used else None
    if ruleset is None:
        raise ResurgamApiError(code="not_found", message="Rule set not found.", status_code=404)
    return Response(
        content=ruleset.bundle,
        media_type="application/gzip",
        headers={"X-Resurgam-Ruleset-Sha256": ruleset.sha256},
    )


@router.post("/yara-scan-jobs/{scan_id}/progress", response_model=YaraAgentProgressOut, summary="Report scan progress")
def report_yara_scan_progress(
    body: YaraAgentProgressRequest,
    scan_id: uuid.UUID = Path(description="Scan id."),
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, description="`Bearer <lab agent token>`."),
) -> YaraAgentProgressOut:
    """Records a resource the agent just created and/or the helper's progress.
    The answer tells the agent whether the scan was cancelled."""
    cluster = _require_lab_agent(db, authorization)
    scan = _scan_for_agent(db, scan_id, cluster)
    if scan.status != YaraScanStatus.RUNNING.value:
        raise ResurgamApiError(code="not_running", message="This scan is not running.", status_code=409)
    if body.helper_vmid is not None:
        scan.helper_vmid = body.helper_vmid
    if body.mapped_device is not None:
        archive = str(body.mapped_device.get("archive") or "")
        device = str(body.mapped_device.get("device") or "")
        if not _LOOP_DEVICE_RE.fullmatch(device) or not archive.endswith(".img.fidx"):
            raise ResurgamApiError(code="invalid_device", message="Unexpected mapped device.", status_code=422)
        scan.mapped_devices = [*(scan.mapped_devices or []), {"archive": archive[:200], "device": device}]
    if body.data_device is not None:
        role = str(body.data_device.get("role") or "")
        device = str(body.data_device.get("device") or "")
        if role not in ("input", "output") or not _LOOP_DEVICE_RE.fullmatch(device):
            raise ResurgamApiError(code="invalid_device", message="Unexpected data device.", status_code=422)
        scan.data_devices = [*(scan.data_devices or []), {"role": role, "device": device}]
    if body.snippet_volume is not None:
        scan.snippet_volume = body.snippet_volume
    if body.progress is not None:
        scan.progress = {
            k: body.progress[k]
            for k in _PROGRESS_KEYS
            if k in body.progress and isinstance(body.progress[k], int | str) and len(str(body.progress[k])) <= 40
        }
    scan.last_progress_at = datetime.now(UTC)
    cancel = scan.cancel_requested_at is not None
    db.commit()
    return YaraAgentProgressOut(cancel=cancel)


@router.post("/yara-scan-jobs/{scan_id}/result", status_code=204, summary="Report a scan's result")
def report_yara_scan_result(
    body: YaraAgentResultRequest,
    scan_id: uuid.UUID = Path(description="Scan id."),
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, description="`Bearer <lab agent token>`."),
) -> None:
    """Ends a running scan: completed (with counts, volumes and hits), failed or
    cancelled. `cleaned_up=false` leaves a teardown job for the agent."""
    cluster = _require_lab_agent(db, authorization)
    scan = _scan_for_agent(db, scan_id, cluster)
    if scan.status != YaraScanStatus.RUNNING.value:
        raise ResurgamApiError(code="not_running", message="This scan is not running.", status_code=409)
    now = datetime.now(UTC)
    if body.status == "completed":
        for name in (
            "incremental",
            "files_total",
            "files_scanned",
            "files_unchanged",
            "files_too_large",
            "files_unscannable",
            "files_errors",
            "bytes_scanned",
            "time_limit_reached",
        ):
            setattr(scan, name, getattr(body, name))
        scan.volumes = [
            {
                k: v.get(k)
                for k in ("name", "archive", "partition", "fstype", "mounted", "reason", "detail", "size_bytes")
            }
            for v in body.volumes
            if isinstance(v, dict)
        ]
        for missing in body.missing_disks:
            if isinstance(missing, dict):
                scan.volumes.append(
                    {
                        "name": None,
                        "archive": missing.get("archive"),
                        "mounted": False,
                        "reason": "mount_failed",
                        "detail": "The disk did not show up in the helper VM.",
                    }
                )
        scan.error_samples = [str(line)[:300] for line in body.error_samples]
        scan.complete = not (
            body.time_limit_reached or (body.files_errors or 0) or (body.files_unscannable or 0) or body.hits_truncated
        )
        for hit in body.hits:
            db.add(
                YaraScanHit(
                    scan_id=scan.id,
                    path=hit.path,
                    rule=hit.rule,
                    namespace=hit.namespace,
                    tags=hit.tags,
                    description=hit.description,
                    unchanged=hit.unchanged,
                )
            )
        if body.hits_truncated:
            scan.error = f"More than {len(body.hits)} hits; only the first {len(body.hits)} are listed."
    scan.progress = {}
    yara_scans.finish(scan, body.status, error=body.error, cleaned_up=body.cleaned_up, now=now)
    yara_scans.record_audit(
        db,
        scan,
        f"yara_scan_{body.status}",
        actor_user_id=None,
        detail={"hits": len(body.hits), "cleaned_up": body.cleaned_up} if body.status == "completed" else None,
    )
    db.commit()


@router.post("/yara-scan-jobs/{scan_id}/teardown-status", status_code=204, summary="Report a teardown")
def report_yara_scan_teardown(
    body: YaraAgentTeardownRequest,
    scan_id: uuid.UUID = Path(description="Scan id."),
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, description="`Bearer <lab agent token>`."),
) -> None:
    """`done`: everything recorded is gone. `failed`: retried with backoff (1, 2,
    4 ... 15 min), given up after 10 attempts."""
    cluster = _require_lab_agent(db, authorization)
    scan = _scan_for_agent(db, scan_id, cluster)
    if scan.teardown_state != "pending":
        raise ResurgamApiError(code="no_teardown", message="No teardown is pending.", status_code=409)
    if body.status == "done":
        scan.teardown_state = "done"
        scan.next_teardown_attempt_at = None
        scan.teardown_error = None
    else:
        gave_up = yara_scans.teardown_failed(scan, body.error or "teardown failed")
        if gave_up:
            yara_scans.record_audit(
                db, scan, "yara_scan_teardown_given_up", actor_user_id=None, detail={"error": scan.teardown_error}
            )
    db.commit()
