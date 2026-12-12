"""YARA scan of a container or host backup (pxar archives) on the appliance -- ADR 0036, stage 2.

Runs as a child process of the file-index worker (`appliance_runner`), which kills its whole
process group on cancel, time limit or stall: `python -m resurgam_api.yara.pxar_scan run <dir>`.
The work directory holds `job.json`, `rules/<namespace>.yar` and maybe `manifest-in.jsonl.gz`;
the child writes `progress.json`, `result.json` and `manifest-out.jsonl.gz` into it. The PBS
token and certificate fingerprint come in the environment (`PBS_PASSWORD`, `PBS_FINGERPRINT`),
never in a file.

How the files are read -- no file system is mounted and nothing is restored to disk as a tree:

1. `proxmox-backup-client catalog dump` lists every file with size and mtime (metadata only).
2. The list is compared with the previous scan's manifest, the same rules as the VM scan
   (`scan_guest.plan_files`): only new or changed files are read.
3. Per archive, whichever is faster: each changed file on its own with `proxmox-file-restore
   extract <snapshot> /<archive>/<path> -` (random access; 0.1 s per file, measured live), or the
   whole archive once as a tar stream (`--format tar`, ~45 MB/s measured live), reading only the
   members that must be scanned.
4. Each file goes to a private temporary file (never executed, never with its own permissions)
   and is scanned with YARA-X (`yara_x`, the same engine version as `yr`).

Paths in hits and in the manifest start with the archive (`root.pxar/etc/passwd`), like the VM
scan's volume folders. The pxar catalog has no ctime, so the manifest key is path, size and mtime
(seconds); the periodic full scan covers forged mtimes.
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

from resurgam_api.yara import scan_guest as common

PBC = "proxmox-backup-client"
PFR = "proxmox-file-restore"
# Measured live 2026-12-12 (a 1.8 GB container backup): a single-file extract 0.1 s, the whole
# archive as tar 38.5 s. The estimate leaves margin for a slower PBS.
PER_FILE_SECONDS = 0.25
STREAM_BYTES_PER_SECOND = 40_000_000
COPY_BLOCK = 1024 * 1024
HEARTBEAT_SECONDS = 5.0
LIST_TIMEOUT = 900
EXTRACT_TIMEOUT = 3600


# --- pure helpers (unit-tested) ---------------------------------------------------------


def restore_name(archive_file: str) -> str:
    """`root.pxar.didx` / `root.mpxar.didx` -> `root.pxar` (the name in hit paths)."""
    for suffix in (".mpxar.didx", ".pxar.didx"):
        if archive_file.endswith(suffix):
            return archive_file[: -len(suffix)] + ".pxar"
    return archive_file


def iso_to_epoch(value: str | None) -> int:
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(value).timestamp())
    except ValueError:
        return 0


def parse_catalog(output: str) -> dict[str, list[tuple[str, int, int]]]:
    """`catalog dump` output -> {archive file: [(path inside the archive, size, mtime)]} for
    regular files. Lines look like `f "./root.pxar.didx/etc/hosts" 221 2026-01-01T00:00:00Z`."""
    from resurgam_worker.pbs_client.catalog import _CATALOG_LINE

    archives: dict[str, list[tuple[str, int, int]]] = {}
    for line in output.splitlines():
        match = _CATALOG_LINE.match(line)
        if match is None:
            continue
        kind, raw, size, mtime = match.groups()
        top, _, rest = raw.removeprefix("./").partition("/")
        if not top.endswith((".pxar.didx", ".mpxar.didx")):
            continue
        files = archives.setdefault(top, [])
        if kind == "f" and rest:
            files.append((rest, int(size or 0), iso_to_epoch(mtime)))
    return archives


def choose_mode(to_scan: list[tuple[str, int, int, int]], archive_size: int | None, *, full: bool) -> str:
    """`per_file` or `stream` for one archive."""
    if full or archive_size is None:
        return "stream"
    if not to_scan:
        return "per_file"
    if any("\\" in entry[0] for entry in to_scan):
        # The catalog escapes odd names; only the tar stream has them verbatim.
        return "stream"
    per_file = len(to_scan) * PER_FILE_SECONDS + sum(e[1] for e in to_scan) / STREAM_BYTES_PER_SECOND
    stream = archive_size / STREAM_BYTES_PER_SECOND
    return "per_file" if per_file < stream else "stream"


def match_hits(results) -> list[list]:
    """A yara_x ScanResults -> [[namespace, rule, tags, description], ...] (the manifest form)."""
    found = []
    for rule in results.matching_rules:
        description = next((str(v)[:500] for k, v in rule.metadata if k == "description"), None)
        found.append(
            [
                str(rule.namespace or "default")[:80],
                str(rule.identifier)[:255],
                [str(t)[:80] for t in rule.tags][:20],
                description,
            ]
        )
    return found


# --- the scan -----------------------------------------------------------------------------


@dataclass
class State:
    work: str
    job: dict
    deadline: float
    entries: dict[str, tuple] = field(default_factory=dict)
    hits: list[dict] = field(default_factory=list)
    error_samples: list[str] = field(default_factory=list)
    files_total: int = 0
    files_to_scan: int = 0
    files_done: int = 0
    files_scanned: int = 0
    files_unchanged: int = 0
    files_too_large: int = 0
    files_unscannable: int = 0
    files_errors: int = 0
    bytes_scanned: int = 0
    time_limit_reached: bool = False
    phase: str = "starting"
    lock: threading.Lock = field(default_factory=threading.Lock)

    def error(self, message: str) -> None:
        self.files_errors += 1
        if len(self.error_samples) < common.MAX_ERROR_SAMPLES:
            self.error_samples.append(message[:300])

    def progress(self) -> None:
        values = {
            "phase": self.phase,
            "files_total": self.files_total,
            "files_to_scan": self.files_to_scan,
            "files_done": self.files_done,
            "bytes_done": self.bytes_scanned,
            "hits": len(self.hits),
            "at": time.time(),
        }
        path = os.path.join(self.work, "progress.json")
        with self.lock:
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(values, fh)
            os.replace(path + ".tmp", path)


def _repo_args(job: dict) -> list[str]:
    args = ["--repository", job["repository"]]
    if job.get("namespace"):
        args += ["--ns", job["namespace"]]
    if job.get("keyfile"):
        args += ["--keyfile", job["keyfile"]]
    return args


def _tail(stderr: bytes | str) -> str:
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:300] if lines else "(no error output)"


def _archive_sizes(job: dict) -> dict[str, int]:
    done = subprocess.run(
        [job.get("pfr", PFR), "list", job["snapshot"], "/", "--output-format", "json", *_repo_args(job)],
        capture_output=True,
        text=True,
        timeout=LIST_TIMEOUT,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError("Listing the backup's archives failed: " + _tail(done.stderr))
    sizes = {}
    for item in json.loads(done.stdout or "[]"):
        name = item.get("text")
        if isinstance(name, str) and isinstance(item.get("size"), int):
            sizes[name] = item["size"]
    return sizes


def _catalog(job: dict) -> dict[str, list[tuple[str, int, int]]]:
    done = subprocess.run(
        [job.get("pbc", PBC), "catalog", "dump", job["snapshot"], *_repo_args(job)],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        timeout=LIST_TIMEOUT,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError("Reading the backup's catalog failed: " + _tail(done.stderr))
    # The listing goes to stderr (filerestore.browse, confirmed live 2026-09-15).
    return parse_catalog(done.stdout + done.stderr)


def _scan_file(state: State, scanner, path: str, size: int, mtime: int, temp: str) -> None:
    import yara_x

    try:
        found = match_hits(scanner.scan_file(temp))
    except yara_x.TimeoutError:
        state.error(f"{path}: the per-file time limit was reached")
        state.entries[path] = (size, mtime, 0, common.STATE_ERROR)
        return
    except (yara_x.ScanError, OSError) as exc:
        state.error(f"{path}: {exc}")
        state.entries[path] = (size, mtime, 0, common.STATE_ERROR)
        return
    state.files_scanned += 1
    state.bytes_scanned += size
    entry_state: object = found or common.STATE_CLEAN
    state.entries[path] = (size, mtime, 0, entry_state)
    state.hits.extend(common.hits_from_state(path, entry_state, unchanged=False))


def _per_file(state: State, scanner, archive: str, to_scan: list[tuple[str, int, int, int]]) -> None:
    job = state.job
    prefix = restore_name(archive) + "/"
    for path, size, mtime, _ in to_scan:
        if time.monotonic() >= state.deadline:
            state.time_limit_reached = True
            return
        inner = path[len(prefix) :]
        with tempfile.NamedTemporaryFile(dir=state.work, prefix="f-") as out:
            try:
                done = subprocess.run(
                    [job.get("pfr", PFR), "extract", job["snapshot"], f"/{archive}/{inner}", "-", *_repo_args(job)],
                    stdout=out,
                    stderr=subprocess.PIPE,
                    timeout=min(EXTRACT_TIMEOUT, max(1.0, state.deadline - time.monotonic())),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                state.time_limit_reached = True
                return
            if done.returncode != 0:
                state.error(f"{path}: {_tail(done.stderr)}")
                state.entries[path] = (size, mtime, 0, common.STATE_ERROR)
            else:
                out.flush()
                _scan_file(state, scanner, path, size, mtime, out.name)
        state.files_done += 1


def _stream(state: State, scanner, archive: str, previous: dict, skip_larger: int) -> None:
    """The whole archive as tar; returns after the last member. Planning happens per member
    with the tar header's size and mtime."""
    job = state.job
    prefix = restore_name(archive) + "/"
    command = [job.get("pfr", PFR), "extract", job["snapshot"], f"/{archive}", "-", "--format", "tar"]
    with tempfile.TemporaryFile(dir=state.work) as err:
        process = subprocess.Popen([*command, *_repo_args(job)], stdout=subprocess.PIPE, stderr=err)
        cut_short = False
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|", errors="surrogateescape") as tar:
                for member in tar:
                    if not member.isreg():
                        continue
                    if time.monotonic() >= state.deadline:
                        state.time_limit_reached = cut_short = True
                        break
                    path = prefix + member.name.removeprefix("./").lstrip("/")
                    size, mtime = member.size, int(member.mtime)
                    state.files_total += 1
                    old = previous.get(path)
                    if old is not None and old[0] == size and old[1] == mtime and old[3] != common.STATE_ERROR:
                        state.files_unchanged += 1
                        state.entries[path] = (size, mtime, 0, old[3])
                        state.hits.extend(common.hits_from_state(path, old[3], unchanged=True))
                        continue
                    if "\n" in path or "\r" in path:
                        state.files_unscannable += 1
                        continue
                    if size > skip_larger:
                        state.files_too_large += 1
                        state.entries[path] = (size, mtime, 0, common.STATE_TOO_LARGE)
                        continue
                    state.files_to_scan += 1
                    source = tar.extractfile(member)
                    with tempfile.NamedTemporaryFile(dir=state.work, prefix="f-") as out:
                        while block := source.read(COPY_BLOCK):
                            out.write(block)
                        out.flush()
                        _scan_file(state, scanner, path, size, mtime, out.name)
                    state.files_done += 1
        except tarfile.TarError as exc:
            cut_short = True
            state.error(f"{prefix}: the archive stream broke off ({exc})")
        finally:
            if cut_short and process.poll() is None:
                process.kill()
            process.wait()
            err.seek(0)
            stderr = err.read()
        if process.returncode != 0 and not cut_short:
            state.error(f"{prefix}: {_tail(stderr)}")


def _compile(rules_dir: str):
    import yara_x

    compiler = yara_x.Compiler()
    for name in sorted(os.listdir(rules_dir)):
        if not name.endswith(".yar"):
            continue
        compiler.new_namespace(name[:-4])
        with open(os.path.join(rules_dir, name), encoding="utf-8") as fh:
            compiler.add_source(fh.read(), origin=name)
    return compiler.build()


def scan(work: str, job: dict, now: datetime) -> tuple[dict, str | None]:
    import yara_x

    state = State(work=work, job=job, deadline=time.monotonic() + float(job["max_scan_seconds"]))
    stop = threading.Event()

    def heartbeat() -> None:
        while not stop.wait(HEARTBEAT_SECONDS):
            state.progress()

    threading.Thread(target=heartbeat, daemon=True).start()
    try:
        state.phase = "compiling"
        try:
            rules = _compile(os.path.join(work, "rules"))
        except yara_x.CompileError as exc:
            return {"status": "failed", "error": f"The rules do not compile: {exc}"[:2000]}, None
        scanner = yara_x.Scanner(rules)
        scanner.set_timeout(int(job["file_timeout_seconds"]))

        state.phase = "listing"
        sizes = _archive_sizes(job)
        catalog = _catalog(job)

        previous_header, previous = None, {}
        manifest_in = os.path.join(work, "manifest-in.jsonl.gz")
        if os.path.exists(manifest_in):
            try:
                with gzip.open(manifest_in, "rt", encoding="utf-8", errors="surrogateescape") as fh:
                    previous_header, previous = common.parse_manifest(fh)
            except (OSError, EOFError):
                previous_header, previous = None, {}
        reason = common.full_scan_reason(previous_header, job, now)
        if reason is not None:
            previous = {}
        full_at = now.isoformat() if reason is not None else previous_header.get("full_at")
        skip_larger = int(job["skip_larger_bytes"])

        volumes = []
        state.phase = "scanning"
        for archive in sorted(set(catalog) | set(sizes)):
            if not archive.endswith((".pxar.didx", ".mpxar.didx")):
                continue
            name = restore_name(archive)
            files = [(f"{name}/{p}", s, m, 0) for p, s, m in catalog.get(archive, [])]
            to_scan, carried, too_large, unscannable = common.plan_files(files, previous, skip_larger)
            mode = choose_mode(to_scan, sizes.get(archive), full=reason is not None)
            volumes.append(
                {
                    "name": name,
                    "archive": archive,
                    "fstype": "pxar",
                    "mounted": True,
                    "reason": None,
                    "detail": "read as a whole" if mode == "stream" else "changed files read one by one",
                    "size_bytes": sizes.get(archive),
                }
            )
            if state.time_limit_reached:
                break
            if mode == "per_file":
                state.files_total += len(files)
                state.files_unchanged += len(carried)
                state.files_too_large += len(too_large)
                state.files_unscannable += len(unscannable)
                state.files_to_scan += len(to_scan)
                for path, size, mtime, _ in files:
                    if path in carried:
                        state.entries[path] = (size, mtime, 0, carried[path])
                        state.hits.extend(common.hits_from_state(path, carried[path], unchanged=True))
                for path, size, mtime, _ in too_large:
                    state.entries[path] = (size, mtime, 0, common.STATE_TOO_LARGE)
                _per_file(state, scanner, archive, to_scan)
            else:
                _stream(state, scanner, archive, previous, skip_larger)

        state.phase = "writing"
        manifest_out = os.path.join(work, "manifest-out.jsonl.gz")
        with gzip.open(manifest_out, "wt", encoding="utf-8", errors="surrogateescape") as fh:
            for line in common.manifest_lines(
                common.manifest_header(job["ruleset_sha256"], skip_larger, full_at), state.entries
            ):
                fh.write(line + "\n")
        return {
            "status": "ok",
            "incremental": reason is None,
            "full_scan_reason": reason,
            "files_total": state.files_total,
            "files_scanned": state.files_scanned,
            "files_unchanged": state.files_unchanged,
            "files_too_large": state.files_too_large,
            "files_unscannable": state.files_unscannable,
            "files_errors": state.files_errors,
            "bytes_scanned": state.bytes_scanned,
            "time_limit_reached": state.time_limit_reached,
            "volumes": volumes,
            "missing_disks": [],
            "hits": state.hits[: common.MAX_HITS],
            "hits_truncated": len(state.hits) > common.MAX_HITS,
            "error_samples": state.error_samples,
        }, manifest_out
    finally:
        stop.set()
        state.phase = "done"
        state.progress()


def run(work: str) -> int:
    result: dict = {"status": "failed", "error": "The scan did not start."}
    try:
        with open(os.path.join(work, "job.json"), encoding="utf-8") as fh:
            job = json.load(fh)
        now = datetime.fromisoformat(job["now"]) if job.get("now") else datetime.now(UTC)
        result, _ = scan(work, job, now)
    except Exception as exc:  # noqa: BLE001 -- always leave a result for the worker
        result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:2000]}
    with open(os.path.join(work, "result.json.tmp"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False)
    os.replace(os.path.join(work, "result.json.tmp"), os.path.join(work, "result.json"))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == "run":
        return run(argv[2])
    print("usage: python -m resurgam_api.yara.pxar_scan run <work dir>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
