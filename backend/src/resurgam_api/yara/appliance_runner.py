"""Runs YARA scans of container and host backups on the appliance (ADR 0036, stage 2).

A thread of the file-index worker (`start_thread`), so it has that worker's PBS tools, its
database access and its sandbox (resurgam-file-index-worker.service), and an hours-long scan
never holds up indexing. One scan at a time:

1. claim the next queued appliance scan (anomaly scans first, then oldest);
2. write the job, the rule set and the workload's previous manifest into a private work
   directory and start `python -m resurgam_api.yara.pxar_scan run <dir>` in its own process
   group, with the PBS token in its environment only;
3. every few seconds: copy its progress into the scan row, honour a cancel request, and kill
   the whole group on cancel, after the time limit, or when it stopped writing progress;
4. store the result through the same code the lab agent's result goes through, keep the new
   manifest (`<state dir>/yara/manifests/<group id>.jsonl.gz`) and remove the work directory.

A scan this worker was running when it stopped is failed at the next start: nothing outlives
the process except the work directory, which is removed then too.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import case
from sqlalchemy.orm import Session

from resurgam_api.config import Settings
from resurgam_api.models.datastore import Datastore
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.yara import YaraRuleset, YaraScan, YaraScanRunner, YaraScanStatus
from resurgam_api.schemas.yara import YaraAgentResultRequest
from resurgam_api.yara import scans as yara_scans
from resurgam_api.yara.rules import get_settings as get_yara_settings
from resurgam_api.yara.rules import read_sources

logger = logging.getLogger("resurgam_api.yara.appliance")

POLL_SECONDS = 15.0
WATCH_SECONDS = 5.0
# The child writes progress every 5 s from its own thread; this long without it means it hangs.
STALL_SECONDS = 600.0
# The child stops by itself at the scan time limit; this is the margin before it is killed.
DEADLINE_GRACE_SECONDS = 600.0
WORK_PREFIX = "resurgam-yara-"


def state_dir(settings: Settings) -> Path:
    """systemd's StateDirectory of the worker, or a folder of its own outside the appliance."""
    configured = os.environ.get("STATE_DIRECTORY", "").split(":")[0]
    base = Path(configured) if configured else Path(tempfile.gettempdir()) / "resurgam-file-index-worker"
    return base / "yara" / "manifests"


def manifest_path(settings: Settings, group_id: uuid.UUID) -> Path:
    return state_dir(settings) / f"{group_id}.jsonl.gz"


def claim_next(db: Session, *, now: datetime | None = None) -> YaraScan | None:
    now = now or datetime.now(UTC)
    rank = case(yara_scans.TRIGGER_RANK, value=YaraScan.trigger, else_=9)
    scan = (
        db.query(YaraScan)
        .filter(YaraScan.runner == YaraScanRunner.APPLIANCE.value, YaraScan.status == YaraScanStatus.QUEUED.value)
        .order_by(rank, YaraScan.created_at)
        .with_for_update(skip_locked=True)
        .first()
    )
    if scan is None:
        return None
    scan.status = YaraScanStatus.RUNNING.value
    scan.claimed_at = now
    scan.last_progress_at = now
    scan.progress = {"phase": "starting"}
    yara_scans.record_audit(db, scan, "yara_scan_started", actor_user_id=None)
    db.commit()
    return scan


def fail_orphans(db: Session, *, now: datetime | None = None) -> int:
    """Appliance scans left `running` by a previous run of this worker."""
    now = now or datetime.now(UTC)
    count = 0
    for scan in (
        db.query(YaraScan)
        .filter(YaraScan.runner == YaraScanRunner.APPLIANCE.value, YaraScan.status == YaraScanStatus.RUNNING.value)
        .with_for_update(skip_locked=True)
        .all()
    ):
        scan.progress = {}
        yara_scans.finish(
            scan, YaraScanStatus.FAILED.value, error="The file-index worker restarted during the scan.", now=now
        )
        yara_scans.record_audit(db, scan, "yara_scan_failed", actor_user_id=None, detail={"reason": "worker_restart"})
        count += 1
    db.commit()
    for leftover in Path(tempfile.gettempdir()).glob(WORK_PREFIX + "*"):
        shutil.rmtree(leftover, ignore_errors=True)
    return count


def _end(db: Session, scan_id: uuid.UUID, result: YaraAgentResultRequest) -> None:
    scan = db.query(YaraScan).filter_by(id=scan_id).with_for_update().one()
    if scan.status != YaraScanStatus.RUNNING.value:
        db.commit()
        return
    yara_scans.apply_result(db, scan, result)
    db.commit()


def _failed(error: str) -> YaraAgentResultRequest:
    return YaraAgentResultRequest(status="failed", error=error[:8000], cleaned_up=True)


def _prepare(db: Session, settings: Settings, scan: YaraScan, work: Path) -> tuple[dict, dict[str, str] | None]:
    """Writes job.json, the rules and the previous manifest. Returns (job, child env)."""
    from resurgam_worker.pbs_client._subprocess import _pbs_env

    from resurgam_api.filerestore.browse import (
        FileRestoreError,
        pbs_fingerprint,
        repository_token_and_keyfile,
        snapshot_identifier,
    )

    group = db.get(BackupGroup, scan.backup_group_id)
    snapshot = db.get(BackupSnapshot, scan.backup_snapshot_id)
    datastore = db.get(Datastore, group.datastore_id) if group else None
    if group is None or snapshot is None or datastore is None:
        raise RuntimeError("The backup is no longer in the inventory.")
    try:
        repository, token, keyfile = repository_token_and_keyfile(db, settings, datastore, snapshot)
    except FileRestoreError as exc:
        raise RuntimeError(exc.message) from exc
    ruleset = db.get(YaraRuleset, scan.ruleset_id)
    yara = get_yara_settings(db)

    rules = work / "rules"
    rules.mkdir(mode=0o700)
    for source in read_sources(ruleset):
        (rules / f"{source.namespace}.yar").write_text(source.text, encoding="utf-8")
    job = {
        "scan_id": str(scan.id),
        "snapshot": snapshot_identifier(group, snapshot),
        "namespace": group.namespace or "",
        "repository": repository,
        "keyfile": None,
        "ruleset_sha256": ruleset.sha256,
        "full_scan": scan.full_scan,
        "skip_larger_bytes": yara.skip_larger_mb * 1024 * 1024,
        "file_timeout_seconds": yara.file_timeout_seconds,
        "full_rescan_days": yara.full_rescan_days,
        "max_scan_seconds": yara.max_scan_hours * 3600,
        "now": datetime.now(UTC).isoformat(),
    }
    if keyfile is not None:
        key_path = work / "backup.key"
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(keyfile)
        job["keyfile"] = str(key_path)
    previous = manifest_path(settings, group.id)
    if previous.is_file():
        shutil.copyfile(previous, work / "manifest-in.jsonl.gz")
    (work / "job.json").write_text(json.dumps(job), encoding="utf-8")
    return job, _pbs_env(token, pbs_fingerprint(db, datastore))


def _kill(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def run_scan(
    session_factory,
    settings: Settings,
    scan_id: uuid.UUID,
    *,
    child_command: Callable[[Path], list[str]] | None = None,
    watch_seconds: float = WATCH_SECONDS,
) -> None:
    work = Path(tempfile.mkdtemp(prefix=WORK_PREFIX))
    try:
        with session_factory() as db:
            scan = db.get(YaraScan, scan_id)
            try:
                job, env = _prepare(db, settings, scan, work)
            except Exception as exc:  # noqa: BLE001 -- a scan that can't start fails with the reason
                db.rollback()
                _end(db, scan_id, _failed(str(exc) or type(exc).__name__))
                return
            group_id = scan.backup_group_id
            db.commit()

        command = (
            child_command(work)
            if child_command
            else [sys.executable, "-m", "resurgam_api.yara.pxar_scan", "run", str(work)]
        )
        with open(work / "child.err", "wb") as child_err:
            # Its own process group: a kill also ends the PBS tools it started.
            process = subprocess.Popen(
                command,
                env=env,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=child_err,
            )
        deadline = time.monotonic() + float(job["max_scan_seconds"]) + DEADLINE_GRACE_SECONDS
        last_beat, last_beat_change = None, time.monotonic()
        outcome: YaraAgentResultRequest | None = None
        while process.poll() is None:
            time.sleep(watch_seconds)
            progress = _read_json(work / "progress.json")
            beat = progress.get("at") if progress else None
            if beat != last_beat:
                last_beat, last_beat_change = beat, time.monotonic()
            with session_factory() as db:
                scan = db.query(YaraScan).filter_by(id=scan_id).with_for_update().one()
                if progress:
                    scan.progress = {
                        k: progress[k]
                        for k in ("phase", "files_total", "files_to_scan", "files_done", "bytes_done", "hits")
                        if k in progress
                    }
                    scan.last_progress_at = datetime.now(UTC)
                cancel = scan.cancel_requested_at is not None
                db.commit()
            if cancel:
                _kill(process)
                outcome = YaraAgentResultRequest(status="cancelled", cleaned_up=True)
            elif time.monotonic() > deadline:
                _kill(process)
                outcome = _failed("The scan did not stop at its time limit and was ended.")
            elif time.monotonic() - last_beat_change > STALL_SECONDS:
                _kill(process)
                outcome = _failed("The scan stopped making progress and was ended.")
        if outcome is None:
            raw = _read_json(work / "result.json")
            if raw is None:
                tail = (
                    (work / "child.err").read_text(errors="replace").strip().splitlines()[-1:]
                    if (work / "child.err").exists()
                    else []
                )
                outcome = _failed("The scan process ended without a result." + (f" {tail[0][:500]}" if tail else ""))
            elif raw.get("status") != "ok":
                outcome = _failed(str(raw.get("error") or "The scan failed."))
            else:
                fields = {k: v for k, v in raw.items() if k in YaraAgentResultRequest.model_fields and k != "status"}
                outcome = YaraAgentResultRequest(status="completed", cleaned_up=True, **fields)
                new_manifest = work / "manifest-out.jsonl.gz"
                if new_manifest.is_file():
                    target = manifest_path(settings, group_id)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(new_manifest, target.with_suffix(".tmp"))
                    os.replace(target.with_suffix(".tmp"), target)
        with session_factory() as db:
            _end(db, scan_id, outcome)
    except Exception:
        logger.exception("YARA appliance scan %s crashed", scan_id)
        try:
            with session_factory() as db:
                _end(db, scan_id, _failed("The scan crashed in the file-index worker; see its journal."))
        except Exception:
            logger.exception("could not record the failure of scan %s", scan_id)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def loop(session_factory, settings: Settings, *, stop: threading.Event | None = None) -> None:
    stop = stop or threading.Event()
    while not stop.is_set():
        try:
            with session_factory() as db:
                fail_orphans(db)
            break
        except Exception:
            logger.warning("YARA appliance scans: database not ready, retrying", exc_info=True)
            stop.wait(POLL_SECONDS)
    while not stop.is_set():
        scan_id = None
        try:
            with session_factory() as db:
                scan = claim_next(db)
                scan_id = scan.id if scan else None
        except Exception:
            logger.warning("YARA appliance scans: claiming failed", exc_info=True)
        if scan_id is None:
            stop.wait(POLL_SECONDS)
            continue
        logger.info("YARA appliance scan %s started", scan_id)
        run_scan(session_factory, settings, scan_id)
        logger.info("YARA appliance scan %s ended", scan_id)


def start_thread(session_factory, settings: Settings) -> threading.Thread:
    thread = threading.Thread(target=loop, args=(session_factory, settings), name="yara-appliance", daemon=True)
    thread.start()
    return thread
