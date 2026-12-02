"""ADR 0036: the scan script that runs inside the helper VM -- the pure
functions, and a whole scan against a fake `yr` (a small Python script that
"detects" files containing EVIL), incl. the incremental second run."""

import gzip
import json
import os
import stat
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest

from resurgam_api.yara import scan_guest
from resurgam_api.yara.helper_config import render_user_data

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
JOB = {
    "ruleset_sha256": "a" * 64,
    "skip_larger_bytes": 1000,
    "full_rescan_days": 30,
    "full_scan": False,
}


# --- pure functions ------------------------------------------------------------------


def test_input_members_never_escape_the_work_dir():
    assert scan_guest.input_member_target("job.json") == "job.json"
    assert scan_guest.input_member_target("yr") == "yr"
    assert scan_guest.input_member_target("rules/forge.yar") == "rules/forge.yar"
    assert scan_guest.input_member_target("rules/own_my_rules.yar") == "rules/own_my_rules.yar"
    for bad in ("../etc/passwd", "rules/../../x.yar", "/yr", "rules/a/b.yar", "rules/.yar", "rules/1x.yar", "x"):
        assert scan_guest.input_member_target(bad) is None, bad


def test_full_scan_reasons():
    header = scan_guest.manifest_header("a" * 64, 1000, (NOW - timedelta(days=3)).isoformat())
    assert scan_guest.full_scan_reason(header, JOB, NOW) is None
    assert scan_guest.full_scan_reason(None, JOB, NOW) == "no_previous_scan"
    assert scan_guest.full_scan_reason(header, {**JOB, "full_scan": True}, NOW) == "requested"
    assert scan_guest.full_scan_reason(header, {**JOB, "ruleset_sha256": "b" * 64}, NOW) == "rules_changed"
    assert scan_guest.full_scan_reason(header, {**JOB, "skip_larger_bytes": 5}, NOW) == "size_limit_changed"
    old = scan_guest.manifest_header("a" * 64, 1000, (NOW - timedelta(days=31)).isoformat())
    assert scan_guest.full_scan_reason(old, JOB, NOW) == "full_rescan_due"


def test_plan_files_carries_unchanged_files_only():
    previous = {
        "v/same": (10, 1, 2, ""),
        "v/hit": (10, 1, 2, [["forge", "Evil", [], None]]),
        "v/touched": (10, 1, 2, ""),
        "v/ctime": (10, 1, 2, ""),
        "v/err": (10, 1, 2, "E"),
    }
    files = [
        ("v/same", 10, 1, 2),
        ("v/hit", 10, 1, 2),
        ("v/touched", 10, 9, 2),
        ("v/ctime", 10, 1, 3),  # timestomped mtime, but ctime moved
        ("v/err", 10, 1, 2),  # errored last time: scanned again
        ("v/new", 10, 1, 2),
        ("v/big", 5000, 1, 2),
        ("v/bad\nname", 10, 1, 2),
    ]
    to_scan, carried, too_large, unscannable = scan_guest.plan_files(files, previous, 1000)
    assert [f[0] for f in to_scan] == ["v/touched", "v/ctime", "v/err", "v/new"]
    assert carried == {"v/same": "", "v/hit": [["forge", "Evil", [], None]]}
    assert [f[0] for f in too_large] == ["v/big"]
    assert [f[0] for f in unscannable] == ["v/bad\nname"]


def test_parse_scan_output_takes_both_meta_shapes():
    out = "\n".join(
        [
            json.dumps(
                {
                    "path": "/srv/resurgam/d/a.exe",
                    "rules": [
                        {"identifier": "R1", "namespace": "forge", "tags": ["T"], "meta": {"description": "one"}},
                        {"identifier": "R2", "meta": [["author", "x"], ["description", "two"]]},
                    ],
                }
            ),
            "warning: something",
            "{not json",
            json.dumps({"path": "/srv/resurgam/d/b", "rules": "x"}),
        ]
    )
    assert scan_guest.parse_scan_output(out) == {
        "/srv/resurgam/d/a.exe": [["forge", "R1", ["T"], "one"], ["default", "R2", [], "two"]]
    }


def test_errored_paths_finds_paths_with_spaces():
    root = "/srv/resurgam/"
    batch = {root + "d/My File.txt", root + "d/ok", root + "d/x:y"}
    stderr = (
        f"error: can not read `{root}d/My File.txt`: Permission denied\n"
        f"error scanning {root}d/x:y: timeout\nsomething else\n"
    )
    assert scan_guest.errored_paths(stderr, batch, root) == {root + "d/My File.txt", root + "d/x:y"}


def test_manifest_round_trip():
    header = scan_guest.manifest_header("a" * 64, 1000, NOW.isoformat())
    entries = {"v/a": (1, 2, 3, ""), "v/ü": (4, 5, 6, [["forge", "R", ["t"], "d"]])}
    lines = scan_guest.manifest_lines(header, entries)
    assert scan_guest.parse_manifest(lines) == (header, entries)


def test_user_data_installs_both_scripts_and_starts_the_scan_detached():
    data = render_user_data("0f" * 16, hostname="rsgm-yara-0f0f0f0f")
    assert data.startswith("#cloud-config\n")
    assert "/usr/local/lib/resurgam/resurgam_share_helper.py" in data
    assert "/usr/local/sbin/resurgam-yara-scan" in data
    assert "systemd-run, --unit=resurgam-yara-scan" in data
    assert "password" not in data.lower()


# --- a whole scan with a fake yr ---------------------------------------------------------

FAKE_YR = """#!{python}
import json, sys
args = sys.argv[1:]
if args[0] == "compile":
    out = args[args.index("--output") + 1]
    open(out, "w").write("compiled")
    sys.exit(0)
rules, listing = args[-2], args[-1]
assert "--compiled-rules" in args and "--scan-list" in args
for path in open(listing).read().splitlines():
    if path.endswith("locked"):
        print(f"error: can not read `{{path}}`: Permission denied", file=sys.stderr)
        continue
    if b"EVIL" in open(path, "rb").read():
        print(json.dumps({{"path": path, "rules": [{{"identifier": "Evil_Thing", "namespace": "forge",
            "tags": ["RANSOM"], "meta": {{"description": "evil"}}}}]}}))
"""


@pytest.fixture
def helper(tmp_path, monkeypatch):
    share_root = tmp_path / "srv"
    work = tmp_path / "work"
    (work / "rules").mkdir(parents=True)
    (work / "rules" / "forge.yar").write_text("rule x { condition: true }")
    yr = work / "yr"
    yr.write_text(FAKE_YR.format(python=sys.executable))
    volume = share_root / "disk1-part1-ext4"
    (volume / "home").mkdir(parents=True)
    (volume / "home" / "clean.txt").write_text("hello")
    (volume / "home" / "evil.bin").write_bytes(b"xxEVILxx")
    (volume / "home" / "big.iso").write_bytes(b"0" * 2000)
    (volume / "home" / "locked").write_text("secret")
    os.symlink("/etc/passwd", volume / "home" / "link")
    (volume / "home" / "sub").mkdir()
    (volume / "home" / "sub" / "deep.txt").write_text("deep EVIL")

    from resurgam_api.yara import scan_guest as module

    monkeypatch.setattr(module, "WORK_DIR", str(work))
    monkeypatch.setattr(module, "PROGRESS_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(module, "PROGRESS_FILE", str(tmp_path / "run" / "progress.json"))
    monkeypatch.setattr(module.share, "SHARE_ROOT", str(share_root))
    monkeypatch.setattr(module.share, "_run", lambda *a, **kw: None)
    monkeypatch.setattr(module.share, "_lsblk", lambda: {"blockdevices": []})
    waited = []
    monkeypatch.setattr(module.share, "wait_for_serials", lambda serials: waited.append(serials))
    monkeypatch.setattr(module.share, "plan_volumes", lambda lsblk, disks: (["c1", "c2"], []))

    def mount(candidate, volumes):
        if candidate == "c1":
            volumes.append({"name": "disk1-part1-ext4", "mounted": True, "reason": None})
        else:
            volumes.append({"name": None, "mounted": False, "reason": "swap"})

    monkeypatch.setattr(module.share, "_mount_candidate", mount)
    job = {
        **JOB,
        "threads": 2,
        "file_timeout_seconds": 10,
        "max_scan_seconds": 600,
        "disks": [{"index": 1, "serial": "rsgm1", "archive": "drive-scsi0.img.fidx"}],
    }
    return {"work": work, "volume": volume, "job": job, "waited": waited}


def _keep_manifest(helper, manifest):
    os.replace(manifest, helper["work"] / "manifest.jsonl.gz")


def test_full_then_incremental_scan(helper):
    result, manifest = scan_guest.scan(helper["job"], NOW)
    assert result["status"] == "ok"
    # The backup's disks are hot-plugged after boot; the scan waits for them.
    assert helper["waited"] == [["rsgm1"]]
    assert result["incremental"] is False
    assert result["full_scan_reason"] == "no_previous_scan"
    # Regular files only: the symlink is never listed.
    assert result["files_total"] == 5
    assert result["files_too_large"] == 1
    assert result["files_errors"] == 1
    assert result["files_scanned"] == 3
    assert sorted(h["path"] for h in result["hits"]) == [
        "disk1-part1-ext4/home/evil.bin",
        "disk1-part1-ext4/home/sub/deep.txt",
    ]
    assert result["hits"][0]["rule"] == "Evil_Thing"
    assert result["hits"][0]["tags"] == ["RANSOM"]
    assert result["hits"][0]["description"] == "evil"
    assert any("locked" in line for line in result["error_samples"])
    assert os.stat(helper["work"] / "yr").st_mode & stat.S_IXUSR

    with gzip.open(manifest, "rt") as fh:
        header, entries = scan_guest.parse_manifest(fh)
    assert header["full_at"] == NOW.isoformat()
    assert entries["disk1-part1-ext4/home/big.iso"][3] == "T"
    assert entries["disk1-part1-ext4/home/locked"][3] == "E"
    _keep_manifest(helper, manifest)

    # Second run: nothing changed except one file; the hits are carried over,
    # the errored file is tried again.
    (helper["volume"] / "home" / "clean.txt").write_text("now EVIL too")
    result, manifest = scan_guest.scan(helper["job"], NOW + timedelta(days=1))
    assert result["incremental"] is True
    assert result["files_unchanged"] == 3  # evil.bin, deep.txt, big.iso
    assert result["files_scanned"] == 1  # clean.txt
    assert result["files_errors"] == 1  # locked, again
    hits = {h["path"]: h["unchanged"] for h in result["hits"]}
    assert hits == {
        "disk1-part1-ext4/home/evil.bin": True,
        "disk1-part1-ext4/home/sub/deep.txt": True,
        "disk1-part1-ext4/home/clean.txt": False,
    }
    with gzip.open(manifest, "rt") as fh:
        header, _ = scan_guest.parse_manifest(fh)
    assert header["full_at"] == NOW.isoformat()  # still the last full scan

    # New rules: everything again.
    result, _ = scan_guest.scan({**helper["job"], "ruleset_sha256": "c" * 64}, NOW + timedelta(days=2))
    assert result["full_scan_reason"] == "rules_changed"
    assert result["files_unchanged"] == 0


def test_time_limit_keeps_only_finished_batches(helper, monkeypatch):
    monkeypatch.setattr(scan_guest, "BATCH_SIZE", 1)
    clock = iter([0.0] + [0.0] * 3 + [10_000.0] * 50)
    monkeypatch.setattr(scan_guest.time, "monotonic", lambda: next(clock))
    result, manifest = scan_guest.scan({**helper["job"], "max_scan_seconds": 100}, NOW)
    assert result["time_limit_reached"] is True
    assert result["files_scanned"] + result["files_errors"] < 4
    with gzip.open(manifest, "rt") as fh:
        _, entries = scan_guest.parse_manifest(fh)
    # Not-yet-scanned files are absent, so the next run picks them up.
    assert len(entries) < 5


def test_rules_that_do_not_compile_fail_the_scan(helper):
    (helper["work"] / "yr").write_text(
        f"#!{sys.executable}\nimport sys\nprint('error[E001]: syntax', file=sys.stderr)\nsys.exit(1)\n"
    )
    result, manifest = scan_guest.scan(helper["job"], NOW)
    assert result["status"] == "failed"
    assert "do not compile" in result["error"] and "E001" in result["error"]
    assert manifest is None


def test_wait_for_serials_waits_for_hot_plugged_disks_and_gives_up_in_time(monkeypatch):
    from resurgam_api.disk_mounts import share_helper_guest as share

    monkeypatch.setattr(share, "_run", lambda *a, **kw: None)
    views = iter(
        [
            {"blockdevices": [{"type": "disk", "serial": "rsgmyin"}]},
            {"blockdevices": [{"type": "disk", "serial": "rsgm1"}]},
            {"blockdevices": [{"type": "disk", "serial": "rsgm1"}, {"type": "disk", "serial": "rsgm2 "}]},
        ]
    )
    sleeps = []
    share.wait_for_serials(["rsgm1", "rsgm2"], lsblk=lambda: next(views), sleep=sleeps.append)
    assert len(sleeps) == 2

    # A disk that never appears: give up after the timeout, plan_volumes reports it missing.
    sleeps.clear()
    share.wait_for_serials(["rsgm9"], timeout=0, lsblk=lambda: {"blockdevices": []}, sleep=sleeps.append)
    assert sleeps == []


def test_a_silent_yr_failure_still_says_how_it_ended():
    import subprocess

    def done(rc, out="", err=""):
        return subprocess.CompletedProcess(["yr"], rc, stdout=out, stderr=err)

    assert scan_guest.process_failure(done(1, err="error: bad rule\n")) == "error: bad rule"
    assert scan_guest.process_failure(done(1, out="oops")) == "oops"
    assert scan_guest.process_failure(done(-4)) == "yr was killed by signal 4 without a message."
    assert scan_guest.process_failure(done(2)) == "yr exited with status 2 without a message."


def test_run_watched_kills_a_hung_process_and_keeps_a_healthy_one(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setattr(scan_guest, "WORK_DIR", str(tmp_path))
    done = scan_guest.run_watched(["sh", "-c", "echo out; echo err >&2; exit 3"], 30)
    assert (done.returncode, done.stdout, done.stderr) == (3, "out\n", "err\n")

    # Reads nothing (rchar stays put): killed as stalled, long before its timeout.
    started = time.monotonic()
    stalled = scan_guest.run_watched(["sleep", "30"], 60, stall_seconds=0.3, read_chars=lambda pid: 7)
    assert stalled == scan_guest.STALLED and time.monotonic() - started < 10

    # Keeps reading but runs out of time: None, as before.
    reads = iter(range(10**6))
    assert scan_guest.run_watched(["sleep", "30"], 0.3, stall_seconds=60, read_chars=lambda pid: next(reads)) is None
    assert isinstance(done, subprocess.CompletedProcess)


def test_a_failed_yr_never_leaves_files_clean():
    import subprocess

    root = "/srv/resurgam/"
    batch = [root + "a", root + "b", root + "c"]
    hit = '{"path": "/srv/resurgam/a", "rules": [{"identifier": "R", "namespace": "forge"}]}\n'

    ok = subprocess.CompletedProcess(["yr"], 0, stdout=hit, stderr="")
    found, failed = scan_guest.batch_outcome(ok, batch, root)
    assert set(found) == {root + "a"} and failed == set()

    # Killed after one hit and one error line: b and c were never confirmed clean.
    killed = subprocess.CompletedProcess(
        ["yr"], -9, stdout=hit, stderr="error: can't open `/srv/resurgam/b`: Permission denied\n"
    )
    found, failed = scan_guest.batch_outcome(killed, batch, root)
    assert set(found) == {root + "a"} and failed == {root + "b", root + "c"}

    assert scan_guest.batch_outcome(scan_guest.STALLED, batch, root) == ({}, set(batch))
