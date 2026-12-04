"""resurgam-lab-agent's YARA scans (ADR 0036): the input/output disks, the
result mapping, the loop-device guardrail, and a whole scan run with PVE/PBS
faked (resources reported as they appear, no network, manifest kept, everything
torn down), plus cancel."""

import gzip
import hashlib
import io
import json
import tarfile

import pytest

from resurgam_worker.lab_agent import yara_scan
from resurgam_worker.lab_agent.client import YaraScanClaim, YaraScanJob
from resurgam_worker.lab_agent.config import LabAgentConfig
from resurgam_worker.pbs_client.models import MappedImage

SCAN_ID = "0b6f1c2e-0000-4000-8000-0000000000aa"
GROUP_ID = "0b6f1c2e-0000-4000-8000-0000000000bb"
RULESET_ID = "0b6f1c2e-0000-4000-8000-0000000000cc"
ENGINE = b"\x7fELF fake yr"
SOURCES = {"forge": b"rule a { condition: true }", "own_x": b"rule b { condition: false }"}
CONFIG = LabAgentConfig(
    backend_url="https://resurgam.example/api/v1",
    agent_token="agent-token",
    pbs_token="resurgam@pbs!lab:pbs-secret",
    node_name="pve1",
)


def _bundle(sources=SOURCES) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in sources.items():
            info = tarfile.TarInfo(f"{name}.yar")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue())


def _claim(**overrides) -> YaraScanClaim:
    data = {
        "id": SCAN_ID,
        "backup_group_id": GROUP_ID,
        "target_node": "pve1",
        "helper_name": "rsgm-yara-0b6f1c2e",
        "helper_template_vmid": 9100,
        "pbs_host": "pbs.example",
        "pbs_port": 8007,
        "pbs_datastore": "store1",
        "pbs_namespace": "",
        "snapshot_path": "vm/116/2026-09-14T00:48:57Z",
        "snippet_storage": "local",
        "snippet_filename": f"resurgam-yara-{SCAN_ID}.yaml",
        "user_data": "#cloud-config\n",
        "ruleset_id": RULESET_ID,
        "ruleset_sha256": yara_scan.ruleset_sha256(SOURCES),
        "engine_sha256": hashlib.sha256(ENGINE).hexdigest(),
        "helper_cores": 4,
        "helper_memory_mb": 4096,
        "skip_larger_bytes": 256 * 1024 * 1024,
        "file_timeout_seconds": 60,
        "max_scan_seconds": 3600,
        "full_rescan_days": 30,
        "full_scan": False,
    }
    data.update(overrides)
    return YaraScanClaim.model_validate(data)


def _output_tar(path: str, result: dict, manifest: bytes | None = b"manifest-bytes") -> None:
    with open(path, "r+b") as raw, tarfile.open(fileobj=raw, mode="w|") as tar:
        data = json.dumps(result).encode()
        info = tarfile.TarInfo("result.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        if manifest is not None:
            info = tarfile.TarInfo("manifest.jsonl.gz")
            info.size = len(manifest)
            tar.addfile(info, io.BytesIO(manifest))
        evil = tarfile.TarInfo("../../etc/cron.d/x")
        evil.size = 3
        tar.addfile(evil, io.BytesIO(b"bad"))


# --- pieces --------------------------------------------------------------------------------------


def test_ids_and_paths_are_validated(tmp_path):
    assert yara_scan.scan_dir(SCAN_ID, str(tmp_path)) == str(tmp_path / SCAN_ID)
    with pytest.raises(yara_scan.YaraScanError):
        yara_scan.scan_dir("../etc", str(tmp_path))
    with pytest.raises(yara_scan.YaraScanError):
        yara_scan.manifest_path("x/../../y", str(tmp_path))


def test_ruleset_bundle_round_trip():
    sources = yara_scan.ruleset_sources(_bundle({**SOURCES, "../evil": b"x", "Bad-Name": b"y"}))
    assert sources == SOURCES
    digest = hashlib.sha256()
    for name in sorted(SOURCES):
        digest.update(name.encode() + b"\0" + hashlib.sha256(SOURCES[name]).digest())
    assert yara_scan.ruleset_sha256(SOURCES) == digest.hexdigest()


def test_input_disk_contents(tmp_path):
    engine = tmp_path / "engine"
    engine.write_bytes(ENGINE)
    manifest = tmp_path / "m.jsonl.gz"
    manifest.write_bytes(b"old manifest")
    job = yara_scan.job_document(_claim(), ["drive-scsi0.img.fidx", "drive-scsi1.img.fidx"], now=_now())
    assert job["disks"][1] == {"index": 2, "serial": "rsgm2", "archive": "drive-scsi1.img.fidx"}
    assert job["threads"] == 4 and job["ruleset_sha256"] == _claim().ruleset_sha256
    path = tmp_path / "input.tar"
    yara_scan.build_input(str(path), job, str(engine), SOURCES, str(manifest))
    with tarfile.open(path) as tar:
        names = tar.getnames()
        assert names == ["job.json", "yr", "rules/forge.yar", "rules/own_x.yar", "manifest.jsonl.gz"]
        assert tar.getmember("yr").mode == 0o755
        assert json.loads(tar.extractfile("job.json").read())["scan_id"] == SCAN_ID
    yara_scan.build_input(str(path), job, str(engine), SOURCES, str(tmp_path / "missing"))
    with tarfile.open(path) as tar:
        assert "manifest.jsonl.gz" not in tar.getnames()


def _now():
    from datetime import UTC, datetime

    return datetime(2026, 11, 30, tzinfo=UTC)


def test_output_disk_is_read_in_memory_with_only_two_members(tmp_path):
    path = tmp_path / "output.raw"
    yara_scan.create_output(str(path), size=1024 * 1024)
    assert yara_scan.read_output(str(path)) == (None, None)  # nothing written
    _output_tar(str(path), {"status": "ok", "hits": []})
    result, manifest = yara_scan.read_output(str(path))
    assert result == {"status": "ok", "hits": []} and manifest == b"manifest-bytes"
    # The traversal member was neither read nor written anywhere.
    assert not (tmp_path / "etc").exists()


def test_result_body():
    assert yara_scan.result_body(None, cleaned_up=True)["status"] == "failed"
    failed = yara_scan.result_body({"status": "failed", "error": "The rules do not compile: E001"}, cleaned_up=False)
    assert failed == {"status": "failed", "error": "The rules do not compile: E001", "cleaned_up": False}
    body = yara_scan.result_body(
        {
            "status": "ok",
            "incremental": True,
            "files_total": 10,
            "files_scanned": -1,
            "volumes": [{"name": "v"}, "junk"],
            "hits": [
                {"path": "v/a", "namespace": "forge", "rule": "R", "tags": ["t", 3], "description": "d"},
                {"path": 5, "rule": "R"},
            ],
            "error_samples": ["x" * 500],
        },
        cleaned_up=True,
    )
    assert body["status"] == "completed" and body["files_total"] == 10 and body["files_scanned"] is None
    assert body["volumes"] == [{"name": "v"}]
    assert body["hits"] == [
        {"path": "v/a", "namespace": "forge", "rule": "R", "tags": ["t"], "description": "d", "unchanged": False}
    ]
    assert len(body["error_samples"][0]) == 300


def test_loop_devices_are_detached_only_when_ours(monkeypatch, tmp_path):
    calls = []

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(yara_scan, "_losetup", lambda args: calls.append(args) or Done())
    scans = str(tmp_path / "scans")
    backing = {"/dev/loop5": f"{scans}/{SCAN_ID}/input.tar", "/dev/loop6": "/var/lib/vz/other.raw"}
    yara_scan.detach_loop_if_ours("/dev/loop5", scans, backing)
    yara_scan.detach_loop_if_ours("/dev/loop6", scans, backing)
    yara_scan.detach_loop_if_ours("/dev/loop9", scans, backing)
    assert calls == [["--detach", "/dev/loop5"]]


def test_helper_boots_with_only_the_data_disks_and_gets_the_backup_disks_hot_plugged():
    options = yara_scan.helper_options(
        _claim(), "local:snippets/x.yaml", {"input": "/dev/loop3", "output": "/dev/loop4"}
    )
    assert options["scsi29"] == "/dev/loop3,ro=1,serial=rsgmyin,backup=0"
    assert options["scsi30"] == "/dev/loop4,serial=rsgmyout,backup=0"
    assert options["cores"] == "4" and options["memory"] == "4096"
    assert "disk" in options["hotplug"].split(",")
    assert options["cpu"] == "host"
    assert "net0" not in options and "scsi1" not in options

    disks = yara_scan.disk_options(
        {"drive-scsi0.img.fidx": "/dev/loop1", "drive-scsi1.img.fidx": "/dev/loop2"},
        ["drive-scsi0.img.fidx", "drive-scsi1.img.fidx"],
    )
    assert disks == {
        "scsi1": "/dev/loop1,ro=1,serial=rsgm1,backup=0",
        "scsi2": "/dev/loop2,ro=1,serial=rsgm2,backup=0",
    }


# --- a whole run ------------------------------------------------------------------------------------


class FakeClient:
    def __init__(self, claim, cancel_after=None):
        self.claim = claim
        self.progress = []
        self.results = []
        self.teardowns = []
        self.cancel_after = cancel_after

    def claim_yara_scan_job(self, scan_id):
        return self.claim

    def download_yara_engine(self, destination):
        with open(destination, "wb") as fh:
            fh.write(ENGINE)

    def download_yara_ruleset(self, ruleset_id, destination):
        with open(destination, "wb") as fh:
            fh.write(_bundle())

    def report_yara_progress(self, scan_id, **fields):
        self.progress.append(fields)
        return self.cancel_after is not None and len(self.progress) >= self.cancel_after

    def report_yara_result(self, scan_id, body):
        self.results.append(body)

    def report_yara_teardown(self, scan_id, status, error=None):
        self.teardowns.append((status, error))


@pytest.fixture
def node(monkeypatch, tmp_path):
    """Fakes PBS, qm and losetup; the 'helper' writes its output when started."""
    events = []
    state = {"status": "running", "polls": 0}
    loops = iter(["/dev/loop20", "/dev/loop21"])
    maps = iter(["/dev/loop30", "/dev/loop31"])
    snippet = tmp_path / "snippets" / f"resurgam-yara-{SCAN_ID}.yaml"

    monkeypatch.setattr(yara_scan, "list_snapshot_archives", lambda *a, **kw: ["drive-scsi0.img.fidx"])
    monkeypatch.setattr(
        yara_scan,
        "map_snapshot",
        lambda repo, snap, archive, **kw: MappedImage(device_path=next(maps), archive_name=archive),
    )
    monkeypatch.setattr(
        yara_scan, "attach_loop", lambda path, read_only: events.append(("losetup", read_only)) or next(loops)
    )
    real_create_output = yara_scan.create_output
    monkeypatch.setattr(yara_scan, "create_output", lambda path: real_create_output(path, 1024 * 1024))
    monkeypatch.setattr(yara_scan, "next_free_vmid", lambda: 4242)
    monkeypatch.setattr(yara_scan, "list_cluster_vmids", lambda: set())
    monkeypatch.setattr(yara_scan, "clone_vm", lambda *a, **kw: events.append(("clone", a[0], a[1])))
    monkeypatch.setattr(yara_scan, "resolve_storage_path", lambda volume: str(snippet))
    monkeypatch.setattr(yara_scan, "set_vm_options", lambda vmid, options: events.append(("set", options)))
    monkeypatch.setattr(yara_scan, "delete_vm_options", lambda vmid, keys: events.append(("delete", keys)))
    monkeypatch.setattr(yara_scan, "guest_ping", lambda vmid: events.append(("agent", vmid)) or True)

    def start(vmid):
        events.append(("start", vmid))
        output = tmp_path / "scans" / SCAN_ID / "output.raw"
        _output_tar(
            str(output),
            {
                "status": "ok",
                "incremental": False,
                "files_total": 3,
                "files_scanned": 3,
                "hits": [{"path": "disk1-part1-ext4/x", "namespace": "forge", "rule": "R"}],
                "volumes": [{"name": "disk1-part1-ext4", "mounted": True}],
            },
            manifest=b"new manifest",
        )

    monkeypatch.setattr(yara_scan, "start_vm", start)

    def status(vmid):
        state["polls"] += 1
        return "running" if state["polls"] < 2 else "stopped"

    monkeypatch.setattr(yara_scan, "vm_status", status)
    monkeypatch.setattr(yara_scan, "_read_progress", lambda vmid: {"phase": "scanning", "files_done": 1})
    monkeypatch.setattr(yara_scan, "stop_vm", lambda vmid: events.append(("stop", vmid)))
    monkeypatch.setattr(yara_scan, "_destroy_helper", lambda vmid, name: events.append(("destroy", vmid, name)))
    monkeypatch.setattr(yara_scan, "unmap", lambda device: events.append(("unmap", device)))
    monkeypatch.setattr(
        yara_scan, "detach_loop_if_ours", lambda device, scans_dir, backing=None: events.append(("detach", device))
    )
    return {"events": events, "snippet": snippet, "tmp": tmp_path}


def _run(node, client):
    tmp = node["tmp"]
    yara_scan.run_scan(
        YaraScanJob(
            id=SCAN_ID, kind="scan", helper_name="rsgm-yara-0b6f1c2e", snapshot_path="vm/116/2026-09-14T00:48:57Z"
        ),
        CONFIG,
        client,
        sleep=lambda s: None,
        scans_dir=str(tmp / "scans"),
        cache_dir=str(tmp / "cache"),
        manifest_dir=str(tmp / "manifests"),
    )


def test_a_whole_scan(node):
    client = FakeClient(_claim())
    _run(node, client)
    events = node["events"]
    tmp = node["tmp"]

    # Resources reported in the order they appear.
    reported = [next(iter(p)) for p in client.progress]
    assert reported[:5] == ["data_device", "data_device", "mapped_device", "helper_vmid", "snippet_volume"]
    assert client.progress[0] == {"data_device": {"role": "input", "device": "/dev/loop20"}}
    assert ("losetup", True) in events and ("losetup", False) in events
    # The backup's disks are hot-plugged only after the helper booted.
    steps = [e[0] for e in events if e[0] in ("set", "start", "agent")]
    assert steps == ["set", "start", "agent", "set"]
    boot, hotplug = (e[1] for e in events if e[0] == "set")
    assert "scsi1" not in boot and boot["scsi29"].startswith("/dev/loop20,ro=1")
    assert hotplug == {"scsi1": "/dev/loop30,ro=1,serial=rsgm1,backup=0"}
    assert ("delete", ["net0"]) in events
    assert any("progress" in p for p in client.progress)

    # Result, manifest kept, everything gone again.
    assert len(client.results) == 1
    result = client.results[0]
    assert result["status"] == "completed" and result["cleaned_up"] is True
    assert result["hits"][0]["rule"] == "R"
    assert (tmp / "manifests" / f"{GROUP_ID}.jsonl.gz").read_bytes() == b"new manifest"
    assert ("destroy", 4242, "rsgm-yara-0b6f1c2e") in events
    assert ("unmap", "/dev/loop30") in events
    assert ("detach", "/dev/loop20") in events and ("detach", "/dev/loop21") in events
    assert not node["snippet"].exists()
    assert not (tmp / "scans" / SCAN_ID).exists()
    # Cached for the next scan, verified by hash.
    assert (tmp / "cache" / f"engine-{_claim().engine_sha256}").read_bytes() == ENGINE


def test_the_previous_manifest_goes_into_the_input(node):
    manifests = node["tmp"] / "manifests"
    manifests.mkdir()
    (manifests / f"{GROUP_ID}.jsonl.gz").write_bytes(b"old manifest")
    seen = {}
    original = yara_scan.build_input

    def spy(path, job, engine, sources, previous):
        seen["previous"] = previous
        original(path, job, engine, sources, previous)
        with tarfile.open(path) as tar:
            seen["names"] = tar.getnames()

    yara_scan.build_input = spy
    try:
        _run(node, FakeClient(_claim()))
    finally:
        yara_scan.build_input = original
    assert "manifest.jsonl.gz" in seen["names"]


def test_a_tampered_engine_is_refused(node):
    client = FakeClient(_claim(engine_sha256="0" * 64))
    _run(node, client)
    assert client.results[0]["status"] == "failed"
    assert "does not match" in client.results[0]["error"]
    assert not any(e[0] == "clone" for e in node["events"])


def test_cancel_stops_and_tears_down(node):
    client = FakeClient(_claim(), cancel_after=6)
    _run(node, client)
    assert client.results[0]["status"] == "cancelled"
    assert client.results[0]["cleaned_up"] is True
    assert ("destroy", 4242, "rsgm-yara-0b6f1c2e") in node["events"]


def test_another_node_is_refused(node):
    client = FakeClient(_claim(target_node="pve2"))
    _run(node, client)
    assert "runs on 'pve1'" in client.results[0]["error"]
    assert client.results[0]["cleaned_up"] is True


def test_cancel_while_mapping_stops_before_the_helper_is_cloned(node):
    client = FakeClient(_claim(), cancel_after=3)  # the mapped device report
    _run(node, client)
    assert client.results[0]["status"] == "cancelled"
    assert client.results[0]["cleaned_up"] is True
    assert not any(e[0] == "clone" for e in node["events"])
    assert ("unmap", "/dev/loop30") in node["events"]


def test_cancel_while_the_helper_boots_is_not_delayed_until_it_is_up(node, monkeypatch):
    # The guest agent never answers; the cancel arrives on the first wait poll.
    monkeypatch.setattr(yara_scan, "guest_ping", lambda vmid: False)
    client = FakeClient(_claim(), cancel_after=6)
    _run(node, client)
    assert client.results[0]["status"] == "cancelled"
    assert client.progress[5] == {}
    # The backup's disks were never hot-plugged.
    assert len([e for e in node["events"] if e[0] == "set"]) == 1
    assert ("destroy", 4242, "rsgm-yara-0b6f1c2e") in node["events"]
