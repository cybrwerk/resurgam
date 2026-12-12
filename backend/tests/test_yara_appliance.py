"""ADR 0036, stage 2: YARA scans of container and host backups on the appliance.

`pxar_scan` runs against fake `proxmox-backup-client` / `proxmox-file-restore` scripts that
serve a small file tree (catalog, tar stream, single files) and the real YARA-X engine; the
runner is driven with a fake child process. Nothing real is contacted.
"""

import contextlib
import gzip
import json
import os
import sys
import textwrap
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.yara import YaraScan, YaraScanHit
from resurgam_api.yara import appliance_runner, pxar_scan
from resurgam_api.yara import scans as yara_scans
from tests import test_yara_api as _yara_api
from tests.test_disk_mounts_api import _group_and_snapshot
from tests.test_yara_api import AGENT, BASE, _ready

# The YARA API tests' fixtures, shared.
env = _yara_api.env
yr_engine = _yara_api.yr_engine

MTIME = 1_700_000_000
RULES = 'rule Evil_Thing : RANSOM { meta: description = "evil" strings: $a = "EVIL" condition: $a }\n'


# --- pure helpers ----------------------------------------------------------------------------


def test_restore_name_and_catalog_parsing():
    assert pxar_scan.restore_name("root.pxar.didx") == "root.pxar"
    assert pxar_scan.restore_name("root.mpxar.didx") == "root.pxar"
    output = textwrap.dedent(
        """\
        d "./root.pxar.didx/etc"
        f "./root.pxar.didx/etc/hosts" 221 2023-11-14T22:13:20Z
        l "./root.pxar.didx/etc/localtime"
        f "./data.pxar.didx/srv/a.bin" 5 2023-11-14T22:13:20Z
        f "./catalog.pcat1.didx/ignored" 1 2023-11-14T22:13:20Z
        some other line
        """
    )
    assert pxar_scan.parse_catalog(output) == {
        "root.pxar.didx": [("etc/hosts", 221, MTIME)],
        "data.pxar.didx": [("srv/a.bin", 5, MTIME)],
    }


def test_choose_mode():
    few = [("root.pxar/a", 100, MTIME, 0)]
    assert pxar_scan.choose_mode(few, 10_000_000_000, full=False) == "per_file"
    assert pxar_scan.choose_mode(few, 10_000_000_000, full=True) == "stream"
    assert pxar_scan.choose_mode(few, None, full=False) == "stream"
    many = [(f"root.pxar/{i}", 100, MTIME, 0) for i in range(2000)]
    assert pxar_scan.choose_mode(many, 100_000_000, full=False) == "stream"
    assert pxar_scan.choose_mode([("root.pxar/odd\\name", 1, MTIME, 0)], 10**10, full=False) == "stream"


# --- the scan against fake PBS tools ----------------------------------------------------------

FAKE_TOOL = """#!{python}
import io, json, os, sys, tarfile
root, log = {root!r}, {log!r}
args = sys.argv[1:]
with open(log, "a") as fh:
    fh.write(" ".join(args) + "\\n")
assert os.environ.get("PBS_PASSWORD") == "token-secret", "token not passed"
files = {{}}
for base, _, names in os.walk(root):
    for name in names:
        full = os.path.join(base, name)
        files[os.path.relpath(full, root)] = full
if args[0] == "catalog":
    for rel in sorted(files):
        st = os.stat(files[rel])
        import datetime
        when = datetime.datetime.fromtimestamp(int(st.st_mtime), datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f'f "./root.pxar.didx/{{rel}}" {{st.st_size}} {{when}}', file=sys.stderr)
elif args[0] == "list":
    print(json.dumps([{{"text": "root.pxar.didx", "size": {archive_size}, "type": "d"}}]))
elif args[0] == "extract" and "--format" in args:
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
        for rel in sorted(files):
            tar.add(files[rel], arcname=rel)
elif args[0] == "extract":
    rel = args[2].removeprefix("/root.pxar.didx/")
    if rel not in files:
        print("no such file", file=sys.stderr)
        sys.exit(1)
    sys.stdout.buffer.write(open(files[rel], "rb").read())
"""


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    for rel, data in {
        "etc/hosts": b"127.0.0.1 localhost\n",
        "bin/evil": b"xxEVILxx",
        ".hidden": b"EVIL as well",
        "var/big.img": b"0" * 4096,
    }.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (MTIME, MTIME))
    return root


def _work(tmp_path, tree, *, archive_size, name="work"):
    work = tmp_path / name
    (work / "rules").mkdir(parents=True)
    (work / "rules" / "own_test.yar").write_text(RULES)
    log = tmp_path / "calls.log"
    tool = tmp_path / "fake-pbs-tool"
    tool.write_text(FAKE_TOOL.format(python=sys.executable, root=str(tree), log=str(log), archive_size=archive_size))
    tool.chmod(0o755)
    job = {
        "snapshot": "ct/200/2026-09-14T00:48:57Z",
        "namespace": "Kunde",
        "repository": "tok@pbs:8007:store1",
        "keyfile": None,
        "pbc": str(tool),
        "pfr": str(tool),
        "ruleset_sha256": "a" * 64,
        "full_scan": False,
        "skip_larger_bytes": 1024,
        "file_timeout_seconds": 10,
        "full_rescan_days": 30,
        "max_scan_seconds": 600,
    }
    return work, job, log


def test_full_then_incremental_scan(tmp_path, tree, monkeypatch):
    monkeypatch.setenv("PBS_PASSWORD", "token-secret")
    now = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
    work, job, log = _work(tmp_path, tree, archive_size=10_000_000_000)

    result, manifest = pxar_scan.scan(str(work), job, now)
    assert result["status"] == "ok", result
    assert result["incremental"] is False and result["full_scan_reason"] == "no_previous_scan"
    assert (result["files_total"], result["files_scanned"], result["files_too_large"]) == (4, 3, 1)
    assert sorted(h["path"] for h in result["hits"]) == ["root.pxar/.hidden", "root.pxar/bin/evil"]
    assert {(h["namespace"], h["rule"], tuple(h["tags"]), h["description"]) for h in result["hits"]} == {
        ("own_test", "Evil_Thing", ("RANSOM",), "evil")
    }
    assert result["volumes"][0]["name"] == "root.pxar" and result["volumes"][0]["detail"] == "read as a whole"
    assert "--format tar" in log.read_text() and "--ns Kunde" in log.read_text()
    assert json.loads((work / "progress.json").read_text())["phase"] == "done"

    # The next scan: one file changed -> read on its own, the rest carried over with their hits.
    hosts = tree / "etc/hosts"
    hosts.write_bytes(b"10.0.0.1 changed EVIL\n")
    os.utime(hosts, (MTIME + 60, MTIME + 60))
    work2, job2, _ = _work(tmp_path, tree, archive_size=10_000_000_000, name="work2")
    Path(manifest).replace(work2 / "manifest-in.jsonl.gz")
    log.write_text("")
    result2, manifest2 = pxar_scan.scan(str(work2), job2, now + timedelta(days=1))
    assert result2["incremental"] is True, result2
    # The too-large file is unchanged, so it keeps its state from the manifest like the others.
    assert (result2["files_scanned"], result2["files_unchanged"], result2["files_too_large"]) == (1, 3, 0)
    by_path = {h["path"]: h["unchanged"] for h in result2["hits"]}
    assert by_path == {"root.pxar/.hidden": True, "root.pxar/bin/evil": True, "root.pxar/etc/hosts": False}
    calls = log.read_text()
    assert "--format tar" not in calls and "/root.pxar.didx/etc/hosts -" in calls
    with gzip.open(manifest2, "rt") as fh:
        header = json.loads(fh.readline())
    assert header["ruleset"] == "a" * 64


def test_rule_change_forces_a_full_scan_and_errors_are_reported(tmp_path, tree, monkeypatch):
    monkeypatch.setenv("PBS_PASSWORD", "token-secret")
    now = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
    work, job, _ = _work(tmp_path, tree, archive_size=10_000_000_000)
    _, manifest = pxar_scan.scan(str(work), job, now)

    work2, job2, _ = _work(tmp_path, tree, archive_size=10_000_000_000, name="work2")
    Path(manifest).replace(work2 / "manifest-in.jsonl.gz")
    job2["ruleset_sha256"] = "b" * 64
    result, _ = pxar_scan.scan(str(work2), job2, now)
    assert result["incremental"] is False and result["full_scan_reason"] == "rules_changed"

    (work2 / "rules" / "own_test.yar").write_text("rule broken {")
    failed, manifest3 = pxar_scan.scan(str(work2), job2, now)
    assert failed["status"] == "failed" and "do not compile" in failed["error"] and manifest3 is None


def test_child_entry_point_always_writes_a_result(tmp_path):
    (tmp_path / "job.json").write_text("{}")
    assert pxar_scan.run(str(tmp_path)) == 0
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["status"] == "failed" and "KeyError" in result["error"]


# --- queueing through the API ------------------------------------------------------------------


def _ct(db_session, env):
    return _group_and_snapshot(db_session, env["datastore_id"], backup_type="ct", backup_id="200")


def test_container_scans_run_on_the_appliance(client, platform_admin_headers, env, db_session, monkeypatch):
    _ready(client, platform_admin_headers, env)
    group_id, snapshot_id = _ct(db_session, env)
    body = {"backup_snapshot_id": str(snapshot_id)}

    monkeypatch.setattr(yara_scans, "appliance_problems", lambda: ["file_restore_missing"])
    refused = client.post(f"{BASE}/scans", headers=platform_admin_headers, json=body)
    assert refused.status_code == 409 and refused.json()["code"] == "yara_not_configured"
    assert "file_restore_missing" in refused.json()["message"]
    settings = client.get(f"{BASE}/settings", headers=platform_admin_headers).json()
    assert settings["appliance_problems"] == ["file_restore_missing"]

    monkeypatch.setattr(yara_scans, "appliance_problems", list)
    created = client.post(f"{BASE}/scans", headers=env["operator"], json=body)
    assert created.status_code == 201, created.text
    assert created.json()["runner"] == "appliance"
    scan = db_session.get(YaraScan, uuid.UUID(created.json()["id"]))
    assert scan.pve_cluster_id is None and scan.target_node is None
    # Never offered to a lab agent.
    assert client.get(AGENT, headers=env["agent"]).json() == []

    on = client.put(f"{BASE}/workloads/{group_id}/schedule", headers=platform_admin_headers, json={"scheduled": True})
    assert on.status_code == 200


def test_auto_queue_covers_containers_only_when_the_appliance_is_ready(
    client, platform_admin_headers, env, db_session, monkeypatch
):
    _ready(client, platform_admin_headers, env)
    group_id, _ = _ct(db_session, env)
    now = datetime.now(UTC)
    group = db_session.get(BackupGroup, group_id)
    group.last_synced_at = now
    for snapshot in db_session.query(BackupSnapshot).filter_by(backup_group_id=group_id):
        snapshot.last_synced_at = now
    db_session.commit()
    client.put(f"{BASE}/workloads/{group_id}/schedule", headers=platform_admin_headers, json={"scheduled": True})

    monkeypatch.setattr(yara_scans, "appliance_problems", lambda: ["pbs_client_missing"])
    assert yara_scans.auto_queue(db_session, now=now, local_hour=22) == []
    monkeypatch.setattr(yara_scans, "appliance_problems", list)
    queued = yara_scans.auto_queue(db_session, now=now, local_hour=22)
    assert [(s.backup_group_id, s.runner, s.trigger) for s in queued] == [(group_id, "appliance", "schedule")]


# --- the runner ----------------------------------------------------------------------------------

FAKE_CHILD = """
import json, os, sys, time
work = sys.argv[1]
job = json.load(open(os.path.join(work, "job.json")))
assert os.environ.get("PBS_PASSWORD") == "token-secret"
assert os.path.exists(os.path.join(work, "rules", "own_my_rules.yar"))
mode = {mode!r}
json.dump({{"phase": "scanning", "files_done": 1, "at": time.time()}}, open(os.path.join(work, "progress.json"), "w"))
if mode == "hang":
    time.sleep(60)
if mode == "silent":
    sys.exit(3)
import gzip
with gzip.open(os.path.join(work, "manifest-out.jsonl.gz"), "wt") as fh:
    fh.write(json.dumps({{"v": 1}}) + "\\n")
json.dump({{
    "status": "ok", "incremental": False, "files_total": 3, "files_scanned": 3, "files_unchanged": 0,
    "files_too_large": 0, "files_unscannable": 0, "files_errors": 0, "bytes_scanned": 42,
    "time_limit_reached": False, "missing_disks": [],
    "volumes": [{{"name": "root.pxar", "archive": "root.pxar.didx", "fstype": "pxar", "mounted": True}}],
    "hits": [{{"path": "root.pxar/bin/evil", "namespace": "own_my_rules", "rule": "Evil_Thing",
               "tags": ["RANSOM"], "description": "evil"}}],
    "hits_truncated": False, "error_samples": [], "snapshot_seen": job["snapshot"],
}}, open(os.path.join(work, "result.json"), "w"))
"""


@pytest.fixture
def appliance_scan(client, platform_admin_headers, env, db_session, monkeypatch, tmp_path):
    from resurgam_api.filerestore import browse

    _ready(client, platform_admin_headers, env)
    monkeypatch.setattr(yara_scans, "appliance_problems", list)
    monkeypatch.setattr(
        browse, "repository_token_and_keyfile", lambda *a, **k: ("tok@pbs:8007:store1", "token-secret", None)
    )
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "state"))
    _, snapshot_id = _ct(db_session, env)
    created = client.post(
        f"{BASE}/scans", headers=platform_admin_headers, json={"backup_snapshot_id": str(snapshot_id)}
    )
    assert created.status_code == 201
    return uuid.UUID(created.json()["id"])


def _factory(db_session):
    return lambda: contextlib.nullcontext(db_session)


def _child(tmp_path, mode):
    script = tmp_path / f"child-{mode}.py"
    script.write_text(FAKE_CHILD.format(mode=mode))
    return lambda work: [sys.executable, str(script), str(work)]


def test_runner_completes_a_scan(db_session, appliance_scan, test_settings, tmp_path, client, platform_admin_headers):
    scan = appliance_runner.claim_next(db_session)
    assert scan.id == appliance_scan and scan.status == "running"
    assert appliance_runner.claim_next(db_session) is None
    appliance_runner.run_scan(
        _factory(db_session), test_settings, scan.id, child_command=_child(tmp_path, "ok"), watch_seconds=0.05
    )
    db_session.expire_all()
    scan = db_session.get(YaraScan, appliance_scan)
    assert scan.status == "completed" and scan.complete is True and scan.files_total == 3, scan.error
    assert [h.path for h in db_session.query(YaraScanHit).filter_by(scan_id=scan.id)] == ["root.pxar/bin/evil"]
    assert appliance_runner.manifest_path(test_settings, scan.backup_group_id).is_file()
    out = client.get(f"{BASE}/scans/{scan.id}", headers=platform_admin_headers).json()
    assert out["verdict"] == "hits" and out["runner"] == "appliance"


def test_runner_cancel_and_silent_child(db_session, appliance_scan, test_settings, tmp_path, monkeypatch):
    scan = appliance_runner.claim_next(db_session)
    scan.cancel_requested_at = datetime.now(UTC)
    db_session.commit()
    appliance_runner.run_scan(
        _factory(db_session), test_settings, scan.id, child_command=_child(tmp_path, "hang"), watch_seconds=0.05
    )
    db_session.expire_all()
    assert db_session.get(YaraScan, appliance_scan).status == "cancelled"

    group = db_session.get(BackupGroup, db_session.get(YaraScan, appliance_scan).backup_group_id)
    snapshot = BackupSnapshot(backup_group_id=group.id, snapshot_time=datetime(2026, 9, 15, tzinfo=UTC))
    db_session.add(snapshot)
    db_session.commit()
    second = yara_scans.queue_scan(db_session, group, snapshot, trigger="manual")
    db_session.commit()
    appliance_runner.claim_next(db_session)
    appliance_runner.run_scan(
        _factory(db_session), test_settings, second.id, child_command=_child(tmp_path, "silent"), watch_seconds=0.05
    )
    db_session.expire_all()
    failed = db_session.get(YaraScan, second.id)
    assert failed.status == "failed" and "without a result" in failed.error


def test_runner_stall_and_orphans(db_session, appliance_scan, test_settings, tmp_path, monkeypatch):
    monkeypatch.setattr(appliance_runner, "STALL_SECONDS", 0.3)
    scan = appliance_runner.claim_next(db_session)
    appliance_runner.run_scan(
        _factory(db_session), test_settings, scan.id, child_command=_child(tmp_path, "hang"), watch_seconds=0.1
    )
    db_session.expire_all()
    stalled = db_session.get(YaraScan, appliance_scan)
    assert stalled.status == "failed" and "stopped making progress" in stalled.error

    stalled.status = "running"
    stalled.finished_at = None
    db_session.commit()
    leftover = Path(appliance_runner.tempfile.mkdtemp(prefix=appliance_runner.WORK_PREFIX))
    assert appliance_runner.fail_orphans(db_session) == 1
    db_session.expire_all()
    assert "restarted" in db_session.get(YaraScan, appliance_scan).error
    assert not leftover.exists()


def test_runner_fails_a_scan_it_cannot_prepare(db_session, appliance_scan, test_settings, monkeypatch):
    from resurgam_api.filerestore import browse

    def missing_key(*_a, **_k):
        raise browse.FileRestoreError(
            "encryption_key_missing", "This backup is encrypted with a key RESURGAM lacks.", 409
        )

    monkeypatch.setattr(browse, "repository_token_and_keyfile", missing_key)
    scan = appliance_runner.claim_next(db_session)
    appliance_runner.run_scan(_factory(db_session), test_settings, scan.id, watch_seconds=0.05)
    db_session.expire_all()
    failed = db_session.get(YaraScan, appliance_scan)
    assert failed.status == "failed" and "encrypted with a key" in failed.error


def test_sweep_names_the_appliance(db_session, appliance_scan):
    scan = appliance_runner.claim_next(db_session)
    scan.last_progress_at = datetime.now(UTC) - timedelta(hours=1)
    db_session.commit()
    yara_scans.sweep(db_session)
    assert "file-index worker" in scan.error
