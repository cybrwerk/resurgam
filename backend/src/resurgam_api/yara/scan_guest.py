"""resurgam-yara-scan -- runs INSIDE the scan helper VM (ADR 0036).

Shipped verbatim through the helper's cloud-init user data, next to the share
helper script (`disk_mounts/share_helper_guest.py`, installed as the module
`resurgam_share_helper`) whose read-only mount code it reuses. Standard library
only. The pure functions are also imported by the backend's tests.

`run <config.json>`:

1. reads the input disk (serial `rsgmyin`): a plain tar with `job.json`, the
   `yr` binary, `rules/<namespace>.yar` and maybe `manifest.jsonl.gz`;
2. mounts the backup's disks read-only exactly as a Disk Mount does;
3. walks every mounted volume (regular files only, never through a symlink),
   decides per file from the previous manifest whether it must be scanned,
   and runs `yr scan --scan-list` in batches;
4. writes `result.json` and the new `manifest.jsonl.gz` as a tar stream onto
   the raw output disk (serial `rsgmyout`) and powers the VM off.

Progress goes to `/run/resurgam-yara/progress.json` (read by the agent through
the guest agent). The helper has no network.
"""

from __future__ import annotations

import gzip
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
from datetime import UTC, datetime, timedelta

sys.path.insert(0, "/usr/local/lib/resurgam")
try:  # inside the helper VM
    import resurgam_share_helper as share  # type: ignore[import-not-found]
except ImportError:  # the backend's tests
    from resurgam_api.disk_mounts import share_helper_guest as share

WORK_DIR = "/var/tmp/resurgam-yara"
PROGRESS_DIR = "/run/resurgam-yara"
PROGRESS_FILE = f"{PROGRESS_DIR}/progress.json"
INPUT_SERIAL = "rsgmyin"
OUTPUT_SERIAL = "rsgmyout"
BATCH_SIZE = 2000
MAX_HITS = 5000
MAX_ERROR_SAMPLES = 20
MANIFEST_VERSION = 1
# What a file's manifest state can be besides a list of hits.
STATE_CLEAN = ""
STATE_TOO_LARGE = "T"
STATE_ERROR = "E"
STATE_UNSCANNABLE = "U"
# Input members and their size caps; nothing else is extracted.
_INPUT_LIMITS = {
    "job.json": 1024 * 1024,
    "yr": 256 * 1024 * 1024,
    "manifest.jsonl.gz": 2 * 1024 * 1024 * 1024,
}
_RULE_FILE_LIMIT = 64 * 1024 * 1024


# --- pure helpers (unit-tested in the backend) --------------------------------


def input_member_target(name: str) -> str | None:
    """Where an input tar member may be extracted (relative to WORK_DIR), or
    None to ignore it. Never a path outside WORK_DIR."""
    if name in _INPUT_LIMITS:
        return name
    if name.startswith("rules/") and name.endswith(".yar"):
        namespace = name[len("rules/") : -len(".yar")]
        if namespace and namespace.replace("_", "").isalnum() and namespace.isascii() and namespace[0].isalpha():
            return name
    return None


def input_member_limit(name: str) -> int:
    return _INPUT_LIMITS.get(name, _RULE_FILE_LIMIT)


def manifest_header(ruleset: str, skip_larger: int, full_at: str | None) -> dict:
    return {"v": MANIFEST_VERSION, "ruleset": ruleset, "skip_larger": skip_larger, "full_at": full_at}


def full_scan_reason(header: dict | None, job: dict, now: datetime) -> str | None:
    """Why this scan must ignore the previous manifest, or None for incremental."""
    if job.get("full_scan"):
        return "requested"
    if header is None:
        return "no_previous_scan"
    if header.get("v") != MANIFEST_VERSION:
        return "no_previous_scan"
    if header.get("ruleset") != job["ruleset_sha256"]:
        return "rules_changed"
    if header.get("skip_larger") != job["skip_larger_bytes"]:
        return "size_limit_changed"
    full_at = header.get("full_at")
    if not full_at:
        return "no_previous_scan"
    try:
        started = datetime.fromisoformat(full_at)
    except ValueError:
        return "no_previous_scan"
    if now - started >= timedelta(days=int(job["full_rescan_days"])):
        return "full_rescan_due"
    return None


def plan_files(files: list[tuple[str, int, int, int]], previous: dict, skip_larger: int):
    """Splits the walked files ([(path, size, mtime_ns, ctime_ns)]) into what
    must be scanned and what keeps its previous state. Returns
    (to_scan, carried, too_large, unscannable): `carried` maps path -> state."""
    to_scan: list[tuple[str, int, int, int]] = []
    carried: dict[str, object] = {}
    too_large: list[tuple[str, int, int, int]] = []
    unscannable: list[tuple[str, int, int, int]] = []
    for entry in files:
        path, size, mtime, ctime = entry
        old = previous.get(path)
        if old is not None and old[0] == size and old[1] == mtime and old[2] == ctime and old[3] != STATE_ERROR:
            carried[path] = old[3]
            continue
        if "\n" in path or "\r" in path:
            unscannable.append(entry)
        elif size > skip_larger:
            too_large.append(entry)
        else:
            to_scan.append(entry)
    return to_scan, carried, too_large, unscannable


def _meta_description(meta) -> str | None:
    """`description` from a rule's meta, whether `yr` prints it as an object or
    as a list of [key, value] pairs (the docs do not show the shape)."""
    if isinstance(meta, dict):
        value = meta.get("description")
    elif isinstance(meta, list):
        value = next(
            (
                pair[1]
                for pair in meta
                if isinstance(pair, list | tuple) and len(pair) == 2 and pair[0] == "description"
            ),
            None,
        )
    else:
        value = None
    return str(value)[:500] if value is not None else None


def parse_scan_output(stdout: str) -> dict[str, list[list]]:
    """`yr scan --output-format ndjson` (one object per matching file,
    `{"path": ..., "rules": [{"identifier": ..., "namespace": ..., ...}]}`) ->
    {path: [[namespace, rule, tags, description], ...]}. Lines that are not such
    an object are ignored."""
    hits: dict[str, list[list]] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        path = item.get("path")
        rules = item.get("rules")
        if not isinstance(path, str) or not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict) or not isinstance(rule.get("identifier"), str):
                continue
            tags = rule.get("tags") if isinstance(rule.get("tags"), list) else []
            hits.setdefault(path, []).append(
                [
                    str(rule.get("namespace") or "default")[:80],
                    rule["identifier"][:255],
                    [str(t)[:80] for t in tags][:20],
                    _meta_description(rule.get("meta")),
                ]
            )
    return hits


_PATH_ENDINGS = (" ", ":", "`", "'", '"', ",", ")", "\t")


def errored_paths(stderr: str, batch: set[str], root: str) -> set[str]:
    """The batch's files that `yr` names in its error output. The message format
    is not documented, so the path is found by trying every likely end of it."""
    found: set[str] = set()
    for line in stderr.splitlines():
        start = line.find(root)
        while start != -1:
            rest = line[start:]
            candidates = [rest] + [rest[:i] for i, ch in enumerate(rest) if ch in _PATH_ENDINGS]
            for candidate in candidates:
                if candidate in batch:
                    found.add(candidate)
                    break
            start = line.find(root, start + 1)
    return found


def manifest_lines(header: dict, entries: dict[str, tuple]) -> list[str]:
    lines = [json.dumps(header)]
    for path in sorted(entries):
        size, mtime, ctime, state = entries[path]
        lines.append(json.dumps([path, size, mtime, ctime, state], ensure_ascii=False))
    return lines


def parse_manifest(lines) -> tuple[dict | None, dict[str, tuple]]:
    header = None
    entries: dict[str, tuple] = {}
    for index, line in enumerate(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if index == 0:
            header = item if isinstance(item, dict) else None
            continue
        if isinstance(item, list) and len(item) == 5 and isinstance(item[0], str):
            entries[item[0]] = (item[1], item[2], item[3], item[4])
    return header, entries


def hits_from_state(path: str, state, *, unchanged: bool) -> list[dict]:
    if not isinstance(state, list):
        return []
    return [
        {
            "path": path,
            "namespace": hit[0],
            "rule": hit[1],
            "tags": hit[2] if len(hit) > 2 else [],
            "description": hit[3] if len(hit) > 3 else None,
            "unchanged": unchanged,
        }
        for hit in state
        if isinstance(hit, list) and len(hit) >= 2
    ]


# --- the helper VM side ---------------------------------------------------------


def _progress(**values) -> None:
    os.makedirs(PROGRESS_DIR, exist_ok=True)
    tmp = f"{PROGRESS_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(values, fh)
    os.replace(tmp, PROGRESS_FILE)


def _device_by_serial(serial: str) -> str | None:
    for dev in share._lsblk().get("blockdevices", []):
        if dev.get("type") == "disk" and str(dev.get("serial") or "").strip() == serial:
            return dev.get("path")
    return None


def _read_input(device: str) -> None:
    os.makedirs(os.path.join(WORK_DIR, "rules"), exist_ok=True)
    with open(device, "rb") as raw, tarfile.open(fileobj=raw, mode="r|") as tar:
        for member in tar:
            target = input_member_target(member.name)
            if target is None or not member.isfile():
                continue
            if member.size > input_member_limit(member.name):
                raise RuntimeError(f"input member {member.name} is too large")
            source = tar.extractfile(member)
            with open(os.path.join(WORK_DIR, target), "wb") as out:
                while block := source.read(1024 * 1024):
                    out.write(block)


def _walk(root: str, errors: list[str]) -> list[tuple[str, int, int, int]]:
    """Every regular file under root, relative to SHARE_ROOT, never following a
    symlink (`DirEntry.is_dir(follow_symlinks=False)`)."""
    files = []
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        errors.append(f"{entry.path}: {exc.strerror}")
                        continue
                    if stat.S_ISREG(info.st_mode):
                        rel = os.path.relpath(entry.path, share.SHARE_ROOT)
                        files.append((rel, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        except OSError as exc:
            errors.append(f"{directory}: {exc.strerror}")
    return files


def _write_output(device: str, result: dict, manifest_path: str | None) -> None:
    result_bytes = json.dumps(result).encode()
    with open(device, "r+b") as raw:
        with tarfile.open(fileobj=raw, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            info = tarfile.TarInfo("result.json")
            info.size = len(result_bytes)
            tar.addfile(info, _BytesReader(result_bytes))
            if manifest_path:
                tar.add(manifest_path, arcname="manifest.jsonl.gz", recursive=False)
        raw.flush()
        os.fsync(raw.fileno())


class _BytesReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        end = len(self._data) if size < 0 else self._pos + size
        chunk = self._data[self._pos : end]
        self._pos += len(chunk)
        return chunk


def process_failure(done: subprocess.CompletedProcess) -> str:
    """What a failed `yr` said, or how it ended when it said nothing. Found live
    2026-12-01: killed by a signal (the helper's CPU type), `yr` left stderr empty
    and the scan reported a blank compile error."""
    message = (done.stderr or "").strip() or (done.stdout or "").strip()
    if message:
        return message[:2000]
    if done.returncode < 0:
        return f"yr was killed by signal {-done.returncode} without a message."
    return f"yr exited with status {done.returncode} without a message."


STALL_SECONDS = 300.0
STALLED = "stalled"


def _read_chars(pid: int) -> int | None:
    """Bytes the process has read so far (`rchar` in /proc/<pid>/io)."""
    try:
        with open(f"/proc/{pid}/io", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("rchar:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def run_watched(
    command: list[str],
    timeout: float,
    *,
    stall_seconds: float = STALL_SECONDS,
    poll: float = 5.0,
    read_chars=_read_chars,
    monotonic=time.monotonic,
    sleep=time.sleep,
):
    """Runs `command` with stdout/stderr in files. Returns the CompletedProcess,
    None when `timeout` ran out, or STALLED when the process read nothing for
    `stall_seconds`. Found live 2026-12-01: `yr scan --threads 2` hung with every
    thread in a futex wait and no file open, and would have held the scan until
    its time limit; the same batch ran through on a second try."""
    out_path = os.path.join(WORK_DIR, "yr.out")
    err_path = os.path.join(WORK_DIR, "yr.err")
    with open(out_path, "wb") as out, open(err_path, "wb") as err:
        process = subprocess.Popen(command, stdout=out, stderr=err, stdin=subprocess.DEVNULL)
        deadline = monotonic() + timeout
        last_read, last_change = read_chars(process.pid), monotonic()
        outcome = None
        interval = 0.05
        while process.poll() is None:
            now = monotonic()
            if now >= deadline:
                outcome = "timeout"
                break
            current = read_chars(process.pid)
            if current != last_read:
                last_read, last_change = current, now
            elif now - last_change >= stall_seconds:
                outcome = STALLED
                break
            sleep(interval)
            interval = min(poll, interval * 2)
        if outcome is not None:
            process.kill()
            process.wait()
    if outcome == "timeout":
        return None
    if outcome == STALLED:
        return STALLED
    with open(out_path, encoding="utf-8", errors="surrogateescape") as fh:
        stdout = fh.read()
    with open(err_path, encoding="utf-8", errors="surrogateescape") as fh:
        stderr = fh.read()
    return subprocess.CompletedProcess(command, process.returncode, stdout=stdout, stderr=stderr)


def _yr_scan(job: dict, rules: str, batch: list[str], timeout: float, threads: int | None = None):
    list_path = os.path.join(WORK_DIR, "batch.txt")
    with open(list_path, "w", encoding="utf-8", errors="surrogateescape") as fh:
        fh.writelines(path + "\n" for path in batch)
    command = [
        os.path.join(WORK_DIR, "yr"),
        "scan",
        "--compiled-rules",
        "--scan-list",
        "--output-format",
        "ndjson",
        "--print-namespace",
        "--print-tags",
        "--print-meta",
        "--disable-console-logs",
        "--threads",
        str(threads or job["threads"]),
        "--timeout",
        str(job["file_timeout_seconds"]),
        "--skip-larger",
        str(job["skip_larger_bytes"]),
        rules,
        list_path,
    ]
    return run_watched(command, timeout)


def batch_outcome(completed, batch: list[str], root: str) -> tuple[dict[str, list[list]], set[str]]:
    """(hits by path, paths that count as errors) for one batch. Clean files print
    nothing, so a `yr` that did not exit 0 leaves every file without a hit
    unchecked: all of them are errors, never clean (live 2026-12-01: a killed
    run had its whole batch counted as clean)."""
    if completed == STALLED:
        return {}, set(batch)
    found = parse_scan_output(completed.stdout)
    failed = errored_paths(completed.stderr, set(batch), root)
    if completed.returncode != 0:
        failed |= {path for path in batch if path not in found}
    return found, failed


def scan(job: dict, now: datetime) -> tuple[dict, str | None]:
    """The scan itself, once the input is unpacked. Returns (result, manifest path)."""
    deadline = time.monotonic() + float(job["max_scan_seconds"])
    yr = os.path.join(WORK_DIR, "yr")
    os.chmod(yr, 0o755)
    rules_dir = os.path.join(WORK_DIR, "rules")
    compiled = os.path.join(WORK_DIR, "rules.yarc")
    _progress(phase="compiling")
    sources = sorted(f for f in os.listdir(rules_dir) if f.endswith(".yar"))
    compiling = subprocess.run(
        [yr, "compile", "--output", compiled, *[f"{f[:-4]}:{os.path.join(rules_dir, f)}" for f in sources]],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    if compiling.returncode != 0:
        return {"status": "failed", "error": "The rules do not compile: " + process_failure(compiling)}, None

    _progress(phase="mounting")
    share._run(["systemctl", "disable", "--now", "ssh.service", "ssh.socket"])
    os.makedirs(share.SHARE_ROOT, exist_ok=True)
    _progress(phase="waiting_for_disks")
    share.wait_for_serials([d["serial"] for d in job["disks"]])
    candidates, missing = share.plan_volumes(share._lsblk(), job["disks"])
    volumes: list[dict] = []
    for candidate in candidates:
        share._mount_candidate(candidate, volumes)

    _progress(phase="listing")
    walk_errors: list[str] = []
    files = []
    for volume in volumes:
        if volume.get("mounted") and volume.get("name"):
            files.extend(_walk(os.path.join(share.SHARE_ROOT, volume["name"]), walk_errors))

    previous_header, previous = None, {}
    manifest_in = os.path.join(WORK_DIR, "manifest.jsonl.gz")
    if os.path.exists(manifest_in):
        try:
            with gzip.open(manifest_in, "rt", encoding="utf-8") as fh:
                previous_header, previous = parse_manifest(fh)
        except (OSError, EOFError):
            previous_header, previous = None, {}
    reason = full_scan_reason(previous_header, job, now)
    if reason is not None:
        previous = {}
    full_at = now.isoformat() if reason is not None else previous_header.get("full_at")

    skip_larger = int(job["skip_larger_bytes"])
    to_scan, carried, too_large, unscannable = plan_files(files, previous, skip_larger)
    entries: dict[str, tuple] = {}
    hits: list[dict] = []
    for path, size, mtime, ctime in files:
        if path in carried:
            entries[path] = (size, mtime, ctime, carried[path])
            hits.extend(hits_from_state(path, carried[path], unchanged=True))
    for path, size, mtime, ctime in too_large:
        entries[path] = (size, mtime, ctime, STATE_TOO_LARGE)

    error_samples = walk_errors[:MAX_ERROR_SAMPLES]
    files_errors = len(walk_errors)
    files_scanned = 0
    bytes_scanned = 0
    time_limit_reached = False
    root = share.SHARE_ROOT + "/"
    for start in range(0, len(to_scan), BATCH_SIZE):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            time_limit_reached = True
            break
        _progress(
            phase="scanning",
            files_total=len(files),
            files_to_scan=len(to_scan),
            files_done=start,
            bytes_done=bytes_scanned,
            hits=len(hits),
        )
        batch = to_scan[start : start + BATCH_SIZE]
        absolute = [root + entry[0] for entry in batch]
        completed = _yr_scan(job, compiled, absolute, remaining)
        if completed == STALLED:
            # Once more on one thread; the hang seen live did not repeat.
            remaining = deadline - time.monotonic()
            completed = _yr_scan(job, compiled, absolute, remaining, threads=1) if remaining > 0 else None
            if completed == STALLED and len(error_samples) < MAX_ERROR_SAMPLES:
                error_samples.append(f"yr stopped making progress twice on files {start + 1}-{start + len(batch)}")
        if completed is None:
            time_limit_reached = True
            break
        found, failed = batch_outcome(completed, absolute, root)
        lines = completed.stderr.splitlines() if completed != STALLED else []
        if completed != STALLED and completed.returncode != 0 and not completed.stderr.strip():
            lines = [process_failure(completed)]
        for line in lines:
            if len(error_samples) < MAX_ERROR_SAMPLES and line.strip():
                error_samples.append(line.replace(root, "")[:300])
        for (path, size, mtime, ctime), full_path in zip(batch, absolute, strict=True):
            if full_path in failed:
                state: object = STATE_ERROR
                files_errors += 1
            else:
                state = found.get(full_path, STATE_CLEAN)
                files_scanned += 1
                bytes_scanned += size
            entries[path] = (size, mtime, ctime, state)
            hits.extend(hits_from_state(path, state, unchanged=False))

    _progress(phase="writing", files_total=len(files), files_done=files_scanned, hits=len(hits))
    manifest_out = os.path.join(WORK_DIR, "manifest-out.jsonl.gz")
    with gzip.open(manifest_out, "wt", encoding="utf-8", errors="surrogateescape") as fh:
        for line in manifest_lines(manifest_header(job["ruleset_sha256"], skip_larger, full_at), entries):
            fh.write(line + "\n")
    result = {
        "status": "ok",
        "incremental": reason is None,
        "full_scan_reason": reason,
        "files_total": len(files),
        "files_scanned": files_scanned,
        "files_unchanged": len(carried),
        "files_too_large": len(too_large),
        "files_unscannable": len(unscannable),
        "files_errors": files_errors,
        "bytes_scanned": bytes_scanned,
        "time_limit_reached": time_limit_reached,
        "volumes": volumes,
        "missing_disks": missing,
        "hits": hits[:MAX_HITS],
        "hits_truncated": len(hits) > MAX_HITS,
        "error_samples": error_samples,
    }
    return result, manifest_out


def run(config_path: str) -> int:
    with open(config_path, encoding="utf-8") as fh:
        json.load(fh)  # carries only the scan id; the job comes from the input disk
    result: dict = {"status": "failed", "error": "The scan did not start."}
    manifest = None
    output = None
    try:
        _progress(phase="starting")
        source = _device_by_serial(INPUT_SERIAL)
        output = _device_by_serial(OUTPUT_SERIAL)
        if source is None or output is None:
            raise RuntimeError("the input or output disk is missing")
        _read_input(source)
        with open(os.path.join(WORK_DIR, "job.json"), encoding="utf-8") as fh:
            job = json.load(fh)
        now = datetime.fromisoformat(job["now"]) if job.get("now") else datetime.now(UTC)
        result, manifest = scan(job, now)
    except Exception as exc:  # noqa: BLE001 -- always report, never leave the agent waiting
        result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:2000]}
    finally:
        try:
            if output is not None:
                _write_output(output, result, manifest)
            _progress(phase="done", status=result.get("status"))
        finally:
            share._run(["systemctl", "poweroff"])
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == "run":
        return run(argv[2])
    print("usage: resurgam-yara-scan run <config.json>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
