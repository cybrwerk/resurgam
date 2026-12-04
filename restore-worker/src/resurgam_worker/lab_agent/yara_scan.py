"""YARA malware scans on the lab node (ADR 0036).

A scan maps a VM backup's disks read-only, clones the Disk Mounts share helper
template, attaches the disks (`ro=1`) plus two data disks -- a read-only input
(a plain tar: job, `yr`, rules, previous manifest) and a raw output -- and
removes the helper's network. The helper scans and powers itself off; the agent
reads the output disk's tar stream in memory and tears everything down.

This agent never runs `yr` and never mounts anything a guest wrote: the input
is built here, the output is parsed with `tarfile` from a plain file, only two
member names are accepted, each with a size cap.

Every resource is reported to the backend as it comes into existence (VMID,
mapped devices, loop devices, snippet), so a teardown after any crash knows
what to remove.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
from collections.abc import Callable
from datetime import UTC, datetime

from resurgam_worker.lab_agent.client import LabAgentApiError, LabAgentClient, YaraScanClaim, YaraScanJob
from resurgam_worker.lab_agent.config import LabAgentConfig
from resurgam_worker.lab_agent.disk_mount import (
    _delete_snippet,
    _destroy_helper,
    _unmap_if_ours,
    is_own_snippet_volume,
    local_node_name,
    pbs_repository,
)
from resurgam_worker.pbs_client.errors import PbsClientError
from resurgam_worker.pbs_client.map import list_mappings, list_snapshot_archives, map_snapshot, unmap
from resurgam_worker.pve_client.errors import GuestAgentTimeoutError, PveClientError
from resurgam_worker.pve_client.pvesm import resolve_storage_path
from resurgam_worker.pve_client.qm import (
    clone_vm,
    delete_vm_options,
    guest_exec,
    guest_ping,
    list_cluster_vmids,
    next_free_vmid,
    set_vm_options,
    start_vm,
    stop_vm,
    vm_status,
)

logger = logging.getLogger("resurgam_worker.lab_agent.yara_scan")

HELPER_CPU = "host"

STATE_DIR = "/var/lib/resurgam-lab-agent/yara"
SCANS_DIR = f"{STATE_DIR}/scans"
CACHE_DIR = f"{STATE_DIR}/cache"
MANIFEST_DIR = f"{STATE_DIR}/manifests"
HELPER_TAG = "resurgam-yara-scan"
PROGRESS_PATH = "/run/resurgam-yara/progress.json"
INPUT_SERIAL = "rsgmyin"
OUTPUT_SERIAL = "rsgmyout"
INPUT_SLOT = "scsi29"
OUTPUT_SLOT = "scsi30"
MAX_DISKS = 16
OUTPUT_SIZE = 4 * 1024**3
POLL_SECONDS = 60.0
# While the helper boots: how often the guest agent is pinged and the scan's
# cancel flag is read.
AGENT_POLL_SECONDS = 5.0
# Beyond the scan's own time limit: boot, mounting, compiling, writing.
GRACE_SECONDS = 1800.0
MAX_RESULT_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_BYTES = 2 * 1024**3
MAX_HITS = 5000
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_STORAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-_.]{0,62}")
_SNIPPET_FILENAME_RE = re.compile(r"resurgam-[a-z0-9-]{1,80}\.yaml")
_NAMESPACE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")


class YaraScanError(Exception):
    pass


class ScanCancelled(Exception):
    pass


# --- files and checks --------------------------------------------------------------


def _uuid(value: str) -> str:
    if not _UUID_RE.fullmatch(value):
        raise YaraScanError(f"Unexpected id {value!r}.")
    return value


def scan_dir(scan_id: str, base: str = SCANS_DIR) -> str:
    return os.path.join(base, _uuid(scan_id))


def manifest_path(group_id: str, base: str = MANIFEST_DIR) -> str:
    return os.path.join(base, f"{_uuid(group_id)}.jsonl.gz")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def ruleset_sources(bundle: bytes) -> dict[str, bytes]:
    """The `<namespace>.yar` files of a rule set bundle (gzip'd tar)."""
    sources: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(bundle)), mode="r") as tar:
        for member in tar.getmembers():
            namespace = member.name.removesuffix(".yar")
            if member.isfile() and member.name.endswith(".yar") and _NAMESPACE_RE.fullmatch(namespace):
                sources[namespace] = tar.extractfile(member).read()
    return sources


def ruleset_sha256(sources: dict[str, bytes]) -> str:
    """Same identity the backend computes (`yara.rules._bundle`)."""
    digest = hashlib.sha256()
    for namespace in sorted(sources):
        digest.update(namespace.encode() + b"\0" + hashlib.sha256(sources[namespace]).digest())
    return digest.hexdigest()


def _cached(client: LabAgentClient, kind: str, key: str, fetch: Callable[[str], None], cache_dir: str) -> str:
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"{kind}-{key}")
    if not os.path.exists(path):
        tmp = f"{path}.part"
        fetch(tmp)
        os.replace(tmp, path)
    return path


def fetch_engine(client: LabAgentClient, claim: YaraScanClaim, *, cache_dir: str = CACHE_DIR) -> str:
    if not _SHA_RE.fullmatch(claim.engine_sha256):
        raise YaraScanError("The claim's engine hash is malformed.")
    path = _cached(client, "engine", claim.engine_sha256, client.download_yara_engine, cache_dir)
    if sha256_file(path) != claim.engine_sha256:
        os.remove(path)
        raise YaraScanError("The downloaded YARA-X engine does not match its SHA-256.")
    return path


def fetch_ruleset(client: LabAgentClient, claim: YaraScanClaim, *, cache_dir: str = CACHE_DIR) -> dict[str, bytes]:
    path = _cached(
        client,
        "ruleset",
        _uuid(claim.ruleset_id),
        lambda dest: client.download_yara_ruleset(claim.ruleset_id, dest),
        cache_dir,
    )
    with open(path, "rb") as fh:
        sources = ruleset_sources(fh.read())
    if ruleset_sha256(sources) != claim.ruleset_sha256:
        os.remove(path)
        raise YaraScanError("The downloaded rule set does not match its SHA-256.")
    return sources


def job_document(claim: YaraScanClaim, archives: list[str], *, now: datetime) -> dict:
    return {
        "scan_id": claim.id,
        "now": now.isoformat(),
        "disks": [{"index": i, "serial": f"rsgm{i}", "archive": a} for i, a in enumerate(archives, start=1)],
        "threads": claim.helper_cores,
        "skip_larger_bytes": claim.skip_larger_bytes,
        "file_timeout_seconds": claim.file_timeout_seconds,
        "max_scan_seconds": claim.max_scan_seconds,
        "full_rescan_days": claim.full_rescan_days,
        "full_scan": claim.full_scan,
        "ruleset_sha256": claim.ruleset_sha256,
    }


def build_input(
    path: str, job: dict, engine_path: str, sources: dict[str, bytes], previous_manifest: str | None
) -> None:
    """The helper's input disk: a plain (uncompressed) tar, read from the raw
    block device inside the helper. No file system, nothing to mount."""

    def add_bytes(tar: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = mode
        tar.addfile(info, io.BytesIO(data))

    with tarfile.open(path, mode="w", format=tarfile.PAX_FORMAT) as tar:
        add_bytes(tar, "job.json", json.dumps(job).encode())
        info = tar.gettarinfo(engine_path, arcname="yr")
        info.mode = 0o755
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        with open(engine_path, "rb") as fh:
            tar.addfile(info, fh)
        for namespace, data in sorted(sources.items()):
            add_bytes(tar, f"rules/{namespace}.yar", data)
        if previous_manifest and os.path.exists(previous_manifest):
            tar.add(previous_manifest, arcname="manifest.jsonl.gz", recursive=False)


def create_output(path: str, size: int = OUTPUT_SIZE) -> None:
    """A sparse file of zeros: unwritten, it reads as an empty tar archive."""
    with open(path, "wb") as fh:
        fh.truncate(size)


def read_output(path: str) -> tuple[dict | None, bytes | None]:
    """(result, manifest gz bytes) from the helper's output disk, read in memory.
    Only `result.json` and `manifest.jsonl.gz` are accepted, each size-capped."""
    result: dict | None = None
    manifest: bytes | None = None
    try:
        with open(path, "rb") as raw, tarfile.open(fileobj=raw, mode="r|") as tar:
            for member in tar:
                if not member.isfile():
                    continue
                if member.name == "result.json" and member.size <= MAX_RESULT_BYTES:
                    payload = json.loads(tar.extractfile(member).read().decode("utf-8"))
                    result = payload if isinstance(payload, dict) else None
                elif member.name == "manifest.jsonl.gz" and member.size <= MAX_MANIFEST_BYTES:
                    manifest = tar.extractfile(member).read()
    except (tarfile.TarError, ValueError, OSError, EOFError):
        logger.warning("yara-scan: could not read the output disk %s", path, exc_info=True)
    return result, manifest


def result_body(result: dict | None, *, cleaned_up: bool) -> dict:
    """The `POST .../result` body for the helper's result.json."""
    if not result or result.get("status") != "ok":
        error = (result or {}).get("error") or "The helper wrote no result (it crashed or ran out of time)."
        return {"status": "failed", "error": str(error)[:8000], "cleaned_up": cleaned_up}

    def count(name: str) -> int | None:
        value = result.get(name)
        return value if isinstance(value, int) and value >= 0 else None

    hits = []
    for hit in result.get("hits") or []:
        if not isinstance(hit, dict) or not isinstance(hit.get("path"), str) or not isinstance(hit.get("rule"), str):
            continue
        hits.append(
            {
                "path": hit["path"][:8000],
                "namespace": str(hit.get("namespace") or "default")[:80],
                "rule": hit["rule"][:255],
                "tags": [str(t)[:80] for t in (hit.get("tags") or []) if isinstance(t, str)][:20],
                "description": str(hit["description"])[:500] if hit.get("description") else None,
                "unchanged": bool(hit.get("unchanged")),
            }
        )
    return {
        "status": "completed",
        "cleaned_up": cleaned_up,
        "incremental": bool(result.get("incremental")),
        "files_total": count("files_total"),
        "files_scanned": count("files_scanned"),
        "files_unchanged": count("files_unchanged"),
        "files_too_large": count("files_too_large"),
        "files_unscannable": count("files_unscannable"),
        "files_errors": count("files_errors"),
        "bytes_scanned": count("bytes_scanned"),
        "time_limit_reached": bool(result.get("time_limit_reached")),
        "volumes": [v for v in result.get("volumes") or [] if isinstance(v, dict)][:256],
        "missing_disks": [d for d in result.get("missing_disks") or [] if isinstance(d, dict)][:32],
        "hits": hits[:MAX_HITS],
        "hits_truncated": bool(result.get("hits_truncated")) or len(hits) > MAX_HITS,
        "error_samples": [str(line)[:300] for line in result.get("error_samples") or []][:20],
    }


# --- loop devices ---------------------------------------------------------------------


def _losetup(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 - fixed binary + argument list, no shell
        ["losetup", *args], capture_output=True, text=True, timeout=60, check=False
    )


def attach_loop(path: str, *, read_only: bool) -> str:
    args = ["--find", "--show", *(["--read-only"] if read_only else []), path]
    result = _losetup(args)
    device = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"/dev/loop[0-9]{1,5}", device):
        raise YaraScanError(f"losetup failed: {(result.stderr or result.stdout).strip()[:300]}")
    return device


def loop_backing_files() -> dict[str, str]:
    """device -> backing file, from `losetup --list --json`."""
    result = _losetup(["--list", "--json", "--output", "NAME,BACK-FILE"])
    if result.returncode != 0:
        raise YaraScanError(f"losetup --list failed: {result.stderr.strip()[:300]}")
    try:
        devices = json.loads(result.stdout or "{}").get("loopdevices", [])
    except ValueError as exc:
        raise YaraScanError("losetup --list printed no JSON") from exc
    return {d.get("name"): (d.get("back-file") or "").removesuffix(" (deleted)") for d in devices if d.get("name")}


def detach_loop_if_ours(device: str, scans_dir: str = SCANS_DIR, backing: dict[str, str] | None = None) -> None:
    """Detaches `device` only while it is still backed by a file in this agent's
    scan directory -- a loop number reused after a reboot is left alone."""
    backing = loop_backing_files() if backing is None else backing
    back_file = backing.get(device)
    if back_file is None:
        return
    if not back_file.startswith(scans_dir.rstrip("/") + "/"):
        logger.warning("yara-scan: %s is backed by %r, not a scan file -- leaving it alone", device, back_file)
        return
    result = _losetup(["--detach", device])
    if result.returncode != 0:
        raise YaraScanError(f"losetup --detach {device} failed: {result.stderr.strip()[:300]}")


# --- helper VM --------------------------------------------------------------------------


def helper_description(claim: YaraScanClaim) -> str:
    return (
        f"RESURGAM malware scan {claim.id} -- created and removed automatically by resurgam-lab-agent. "
        "Scans a backup's disks read-only, offline; do not edit."
    )


def helper_options(claim: YaraScanClaim, snippet_volume: str, data: dict[str, str]) -> dict[str, str]:
    """`qm set` options for the clone before it boots: cloud-init, size, and the
    input and output disks (plain devices without partitions, so they can never
    be taken for the helper's own root). The backup's disks follow in
    `disk_options` once the helper has booted."""
    return {
        "cicustom": f"user={snippet_volume}",
        "tags": HELPER_TAG,
        "agent": "enabled=1",
        "hotplug": "disk,usb",
        # `yr` dies with SIGILL on a reduced CPU model: live 2026-12-01 both kvm64
        # (the template has no `cpu` line) and x86-64-v2-AES. The helper is a
        # throwaway VM that never migrates, so it gets the node's own CPU.
        "cpu": HELPER_CPU,
        "cores": str(claim.helper_cores),
        "memory": str(claim.helper_memory_mb),
        INPUT_SLOT: f"{data['input']},ro=1,serial={INPUT_SERIAL},backup=0",
        OUTPUT_SLOT: f"{data['output']},serial={OUTPUT_SERIAL},backup=0",
    }


def disk_options(devices: dict[str, str], archives: list[str]) -> dict[str, str]:
    """The backup's disks, read-only, hot-plugged once the guest agent answers.
    Found live 2026-12-01: a backup of a VM made from the same cloud image as the
    helper (here: the helper template itself) carries the same root PARTUUID;
    attached at boot, the kernel mounted the backup's read-only partition as the
    helper's root and cloud-init never ran. The helper's script waits for them."""
    return {
        f"scsi{index}": f"{devices[archive]},ro=1,serial=rsgm{index},backup=0"
        for index, archive in enumerate(archives, start=1)
    }


def _read_progress(vmid: int) -> dict | None:
    try:
        status = guest_exec(vmid, ["cat", PROGRESS_PATH], timeout_seconds=30, poll_interval_seconds=1)
    except PveClientError:
        return None
    if status.get("exitcode") != 0:
        return None
    try:
        payload = json.loads(status.get("out-data") or "")
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _report(client: LabAgentClient, claim: YaraScanClaim, **fields: object) -> None:
    """Reports progress; raises ScanCancelled when the operator cancelled."""
    if client.report_yara_progress(claim.id, **fields):
        raise ScanCancelled()


def wait_for_helper_agent(
    claim: YaraScanClaim,
    vmid: int,
    client: LabAgentClient,
    *,
    timeout_seconds: float,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Waits for the freshly booted helper's guest agent, reading the cancel
    flag on every poll so a cancel does not wait for the boot to finish."""
    deadline = monotonic() + timeout_seconds
    while not guest_ping(vmid):
        _report(client, claim)
        if monotonic() >= deadline:
            raise GuestAgentTimeoutError(vmid, timeout_seconds)
        sleep(AGENT_POLL_SECONDS)


def wait_for_helper(
    claim: YaraScanClaim,
    vmid: int,
    client: LabAgentClient,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> str:
    """Waits until the helper powered itself off. Returns `done`, or `timeout`
    after the scan's time limit plus a grace period. Raises ScanCancelled."""
    deadline = monotonic() + claim.max_scan_seconds + GRACE_SECONDS
    while True:
        sleep(POLL_SECONDS)
        status = vm_status(vmid)
        if status != "running":
            return "done"
        progress = _read_progress(vmid)
        if client.report_yara_progress(claim.id, progress=progress):
            raise ScanCancelled()
        if monotonic() >= deadline:
            return "timeout"


# --- the scan -----------------------------------------------------------------------------


def run_scan(
    job: YaraScanJob,
    config: LabAgentConfig,
    client: LabAgentClient,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    scans_dir: str = SCANS_DIR,
    cache_dir: str = CACHE_DIR,
    manifest_dir: str = MANIFEST_DIR,
) -> None:
    claim = client.claim_yara_scan_job(job.id)
    logger.info("yara-scan: claimed %s (helper %s)", claim.id, claim.helper_name)
    pbs_token_id, _, pbs_secret = config.pbs_token.partition(":")
    repository = pbs_repository(pbs_token_id, claim)
    namespace = claim.pbs_namespace or ""
    workdir = scan_dir(claim.id, scans_dir)

    devices: dict[str, str] = {}
    data: dict[str, str] = {}
    vmid: int | None = None
    snippet_path: str | None = None
    outcome: dict
    manifest: bytes | None = None
    try:
        node = local_node_name(config)
        if claim.target_node and claim.target_node != node:
            raise YaraScanError(
                f"This scan targets node {claim.target_node!r}, but resurgam-lab-agent runs on {node!r}."
            )
        os.makedirs(workdir, exist_ok=True)
        engine = fetch_engine(client, claim, cache_dir=cache_dir)
        sources = fetch_ruleset(client, claim, cache_dir=cache_dir)
        archives = list_snapshot_archives(
            repository, claim.snapshot_path, namespace=namespace, token=pbs_secret, keyfile=claim.encryption_keyfile
        )
        if not archives:
            raise YaraScanError("The backup has no disk images.")
        if len(archives) > MAX_DISKS:
            raise YaraScanError(f"The backup has {len(archives)} disks; at most {MAX_DISKS} are scanned.")

        input_path = os.path.join(workdir, "input.tar")
        output_path = os.path.join(workdir, "output.raw")
        previous = manifest_path(claim.backup_group_id, manifest_dir)
        build_input(input_path, job_document(claim, archives, now=datetime.now(UTC)), engine, sources, previous)
        create_output(output_path)
        for role, path, read_only in (("input", input_path, True), ("output", output_path, False)):
            data[role] = attach_loop(path, read_only=read_only)
            _report(client, claim, data_device={"role": role, "device": data[role]})

        for archive in archives:
            mapped = map_snapshot(
                repository,
                claim.snapshot_path,
                archive,
                namespace=namespace,
                token=pbs_secret,
                keyfile=claim.encryption_keyfile,
            )
            devices[archive] = mapped.device_path
            _report(client, claim, mapped_device={"archive": archive, "device": mapped.device_path})

        vmid = next_free_vmid()
        _report(client, claim, helper_vmid=vmid)
        try:
            clone_vm(claim.helper_template_vmid, vmid, name=claim.helper_name, description=helper_description(claim))
        except PveClientError:
            logger.info("yara-scan: linked clone failed, trying a full clone", exc_info=True)
            if vmid in list_cluster_vmids():
                raise
            clone_vm(
                claim.helper_template_vmid,
                vmid,
                name=claim.helper_name,
                description=helper_description(claim),
                full=True,
            )

        if not _STORAGE_RE.fullmatch(claim.snippet_storage) or not _SNIPPET_FILENAME_RE.fullmatch(
            claim.snippet_filename
        ):
            raise YaraScanError("The claim's snippet storage or file name is malformed; refusing to write it.")
        snippet_volume = f"{claim.snippet_storage}:snippets/{claim.snippet_filename}"
        snippet_path = resolve_storage_path(snippet_volume)
        _report(client, claim, snippet_volume=snippet_volume)
        os.makedirs(os.path.dirname(snippet_path), exist_ok=True)
        with open(snippet_path, "w", encoding="utf-8") as fh:
            fh.write(claim.user_data)

        set_vm_options(vmid, helper_options(claim, snippet_volume, data))
        # Offline: no network card at all.
        delete_vm_options(vmid, ["net0"])
        start_vm(vmid)
        wait_for_helper_agent(
            claim,
            vmid,
            client,
            timeout_seconds=config.disk_mount_ready_timeout_seconds,
            sleep=sleep,
            monotonic=monotonic,
        )
        set_vm_options(vmid, disk_options(devices, archives))
        state = wait_for_helper(claim, vmid, client, sleep=sleep, monotonic=monotonic)
        if state == "timeout":
            stop_vm(vmid)
        result, manifest = read_output(output_path)
        if state == "timeout" and result is None:
            result = {"status": "failed", "error": "The scan helper did not finish within its time limit."}
        outcome = result_body(result, cleaned_up=False)
    except ScanCancelled:
        logger.info("yara-scan: %s cancelled", claim.id)
        outcome = {"status": "cancelled", "cleaned_up": False}
    except Exception as exc:  # whatever failed, tear down what this run created
        logger.warning("yara-scan: %s failed: %s", claim.id, exc, exc_info=True)
        outcome = {"status": "failed", "error": str(exc)[:8000], "cleaned_up": False}

    cleaned = _cleanup(claim.helper_name, vmid, devices, data, snippet_path, workdir, scans_dir)
    outcome["cleaned_up"] = cleaned
    if outcome["status"] == "completed" and manifest:
        try:
            os.makedirs(manifest_dir, exist_ok=True)
            target = manifest_path(claim.backup_group_id, manifest_dir)
            with open(f"{target}.tmp", "wb") as fh:
                fh.write(manifest)
            os.replace(f"{target}.tmp", target)
        except OSError:
            logger.warning("yara-scan: could not keep the manifest of %s", claim.id, exc_info=True)
    try:
        client.report_yara_result(claim.id, outcome)
    except LabAgentApiError:
        logger.warning("yara-scan: could not report the result of %s", claim.id, exc_info=True)


def _cleanup(
    helper_name: str,
    vmid: int | None,
    devices: dict[str, str],
    data: dict[str, str],
    snippet_path: str | None,
    workdir: str,
    scans_dir: str,
) -> bool:
    """Undoes what this run created; True if everything is gone. Mapped and
    loop devices stay while the helper VM may still have them attached."""
    clean = True
    if vmid is not None:
        try:
            _destroy_helper(vmid, helper_name)
        except Exception:  # keep tearing down the rest whatever went wrong
            logger.warning("yara-scan: could not remove helper VM %s", vmid, exc_info=True)
            clean = False
    if clean:
        for device in devices.values():
            try:
                unmap(device)
            except PbsClientError:
                logger.warning("yara-scan: could not unmap %s", device, exc_info=True)
                clean = False
        for device in data.values():
            try:
                detach_loop_if_ours(device, scans_dir)
            except YaraScanError:
                logger.warning("yara-scan: could not detach %s", device, exc_info=True)
                clean = False
    if snippet_path:
        try:
            os.remove(snippet_path)
        except FileNotFoundError:
            pass
        except OSError:
            clean = False
    if clean:
        shutil.rmtree(workdir, ignore_errors=True)
    return clean


def teardown(job: YaraScanJob, client: LabAgentClient, *, scans_dir: str = SCANS_DIR) -> None:
    """Removes what a scan recorded: the helper VM (only if it still carries the
    scan's name), each PBS mapping (only if it still maps the scan's snapshot),
    each loop device (only if still backed by a scan file), the snippet and the
    scan's work directory."""
    errors: list[str] = []
    helper_gone = True
    if job.helper_vmid is not None:
        try:
            _destroy_helper(job.helper_vmid, job.helper_name)
        except PveClientError as exc:
            errors.append(f"helper VM {job.helper_vmid}: {exc}")
            helper_gone = False
    if not helper_gone and (job.mapped_devices or job.data_devices):
        errors.append("disks left attached until the helper VM is removed")
    else:
        if job.mapped_devices:
            try:
                mappings = list_mappings()
            except PbsClientError as exc:
                errors.append(f"could not list mappings: {exc}")
                mappings = None
            if mappings is not None:
                for entry in job.mapped_devices:
                    device = str(entry.get("device") or "")
                    if device:
                        try:
                            _unmap_if_ours(device, str(entry.get("archive") or ""), job.snapshot_path, mappings)
                        except PbsClientError as exc:
                            errors.append(f"{device}: {exc}")
        if job.data_devices:
            try:
                backing = loop_backing_files()
            except YaraScanError as exc:
                errors.append(str(exc))
                backing = None
            if backing is not None:
                for entry in job.data_devices:
                    device = str(entry.get("device") or "")
                    if device:
                        try:
                            detach_loop_if_ours(device, scans_dir, backing)
                        except YaraScanError as exc:
                            errors.append(str(exc))
    if job.snippet_volume:
        try:
            if is_own_snippet_volume(job.snippet_volume):
                _delete_snippet(job.snippet_volume)
        except Exception as exc:  # noqa: BLE001 -- report and keep going
            errors.append(f"snippet {job.snippet_volume}: {exc}")
    if not errors:
        shutil.rmtree(scan_dir(job.id, scans_dir), ignore_errors=True)
        client.report_yara_teardown(job.id, "done")
        logger.info("yara-scan: %s torn down", job.id)
    else:
        logger.warning("yara-scan: teardown of %s incomplete: %s", job.id, errors)
        client.report_yara_teardown(job.id, "failed", error="; ".join(errors))
