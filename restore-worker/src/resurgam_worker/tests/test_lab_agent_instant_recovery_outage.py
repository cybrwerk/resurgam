"""An Instant Recovery whose PBS goes away (ADR 0030 §6): the VM is paused by
QEMU, the agent replaces the dead mapping under the stable device and continues
it. The device-mapper and PBS parts run against a small in-memory node here;
that they behave like this for real was checked with a real PBS and QEMU."""

import subprocess

import pytest

from resurgam_worker.lab_agent import instant_recovery as ir
from resurgam_worker.lab_agent import stable_device
from resurgam_worker.lab_agent.client import LabAgentApiError
from resurgam_worker.pbs_client.errors import PbsCommandFailedError
from resurgam_worker.pbs_client.models import MappedImage
from resurgam_worker.pve_client import qm
from resurgam_worker.tests.test_lab_agent_instant_recovery import (
    OUR_VM,
    PLAN_ID,
    SNAPSHOT,
    FakeClient,
    _config,
    _job,
)


def _entry(slot, loop):
    unit = f"resurgam-ir-{PLAN_ID}-{slot}"
    return {
        "slot": slot,
        "archive": f"drive-{slot}.img.fidx",
        "device": loop,
        "unit": unit,
        "stable_device": f"/dev/mapper/{unit}",
    }


class Node:
    """The node's mappings, device-mapper tables and VM. `calls` keeps the order."""

    def __init__(self):
        self.calls: list[str] = []
        self.pbs_up = True
        self.alive = {"/dev/loop3", "/dev/loop4"}  # mappings that can be read
        self.scopes = {f"resurgam-ir-{PLAN_ID}-{s}" for s in ("scsi0", "scsi1")}
        self.tables = {
            f"resurgam-ir-{PLAN_ID}-scsi0": "/dev/loop3",
            f"resurgam-ir-{PLAN_ID}-scsi1": "/dev/loop4",
        }
        self.next_loop = 7
        self.vm_state = "running"
        self.map_error: str | None = None
        self.listed: dict[str, str] = {}
        self.probe_timeouts: list[int] = []

    def outage(self):
        self.pbs_up = False
        self.alive.clear()
        self.vm_state = "io-error"

    def probe(self, device, timeout=30):
        self.probe_timeouts.append(timeout)
        loop = self.tables.get(device.removeprefix("/dev/mapper/"), device)
        return loop in self.alive

    def map(self, repository, snapshot, archive, *, scope_unit, **kw):
        self.calls.append(f"map {archive}")
        assert self.tables[scope_unit] is None, "the old mapping must be released first (PBS: cannot map twice)"
        assert scope_unit not in self.scopes, "systemd refuses a scope name that is in use"
        if self.map_error:
            error, self.map_error = self.map_error, None
            raise PbsCommandFailedError(["proxmox-backup-client"], 255, error)
        loop = f"/dev/loop{self.next_loop}"
        self.next_loop += 1
        self.alive.add(loop)
        self.scopes.add(scope_unit)
        return MappedImage(device_path=loop)

    def stop_scope(self, unit):
        self.calls.append(f"kill {unit[-5:]}")
        self.scopes.discard(unit)

    def disconnect(self, name):
        assert name not in self.scopes, "a suspend blocks on reads hanging in a live map process"
        self.calls.append(f"error {name[-5:]}")
        self.tables[name] = None

    def connect(self, name, loop):
        self.calls.append(f"connect {name[-5:]} {loop}")
        self.tables[name] = loop

    def resume(self, vmid):
        self.calls.append("resume")
        assert all(self.probe(name) for name in self.tables), "resumed before every disk was back"
        self.vm_state = "running"


@pytest.fixture
def node(monkeypatch):
    node = Node()
    monkeypatch.setattr(ir, "_stop_scope", node.stop_scope)
    monkeypatch.setattr(ir, "_pbs_reachable", lambda host, port: node.pbs_up)
    monkeypatch.setattr(ir, "map_snapshot", node.map)
    monkeypatch.setattr(ir, "unmap", lambda device, **kw: node.calls.append(f"unmap {device}"))
    monkeypatch.setattr(ir, "list_mappings", lambda: node.listed)
    monkeypatch.setattr(ir, "resume_vm", node.resume)
    monkeypatch.setattr(ir, "vm_run_state", lambda vmid: node.vm_state)
    monkeypatch.setattr(stable_device, "exists", lambda name: name in node.tables)
    monkeypatch.setattr(stable_device, "loop_device", lambda name: node.tables[name])
    monkeypatch.setattr(stable_device, "disconnect", node.disconnect)
    monkeypatch.setattr(stable_device, "connect", node.connect)
    monkeypatch.setattr(stable_device, "remove_holders", lambda device: None)
    monkeypatch.setattr(
        stable_device, "remove", lambda name: node.calls.append(f"remove {name[-5:]}") or node.tables.pop(name, None)
    )
    return node


class Backend(FakeClient):
    """Keeps what the agent reports and hands it back in the next job, as the
    real backend does."""

    def __init__(self):
        super().__init__()
        self.kind = self.error = None
        self.devices = [_entry("scsi0", "/dev/loop3"), _entry("scsi1", "/dev/loop4")]

    def reconnect_instant_recovery(self, plan_id):
        assert self.kind == "backup_unreachable"
        self.calls.append(("reconnect", plan_id))
        return self.claim

    def report_instant_recovery_progress(self, plan_id, **fields):
        super().report_instant_recovery_progress(plan_id, **fields)
        new = fields["mapped_device"]
        self.devices = [new if d["slot"] == new["slot"] else d for d in self.devices]

    def report_instant_recovery_status(self, plan_id, status, **kw):
        super().report_instant_recovery_status(plan_id, status, **kw)
        if status == "interrupted":
            self.kind, self.error = kw["interruption_kind"], kw["error"]
        elif status == "recovered":
            self.kind = self.error = None

    def job(self, kind="watch"):
        return _job(
            kind,
            mapped_devices=self.devices,
            interruption_kind=self.kind,
            interruption_error=self.error,
            pbs_host="pbs.example",
            pbs_port=8007,
        )


class Watcher:
    def __init__(self, tmp_path, node, backend):
        self.config, self.node, self.backend = _config(tmp_path), node, backend
        (tmp_path / "overlays").mkdir()
        self.now, self.timers, self.failures = 1000.0, {}, {}
        self.on_overlay = {"scsi0", "scsi1"}

    def tick(self, seconds=15.0):
        self.now += seconds
        ir.watch_instant_recovery(
            self.backend.job(),
            self.config,
            self.backend,
            self.timers,
            probe_failures=self.failures,
            monotonic=lambda: self.now,
            is_active=lambda unit: unit in self.node.scopes,
            probe=self.node.probe,
            still_on_overlay=lambda vmid, slot, storage: slot in self.on_overlay,
        )


@pytest.fixture
def backend():
    return Backend()


@pytest.fixture
def watcher(tmp_path, node, backend):
    return Watcher(tmp_path, node, backend)


def _names(backend):
    return [c[1] for c in backend.statuses()]


def test_an_outage_pauses_and_then_continues_the_vm(watcher, node, backend):
    watcher.tick()
    assert _names(backend) == []

    node.outage()
    watcher.tick()
    # One pass: a guest gives up on a hanging disk after 30 s.
    assert node.probe_timeouts[-1] == ir.UNREACHABLE_PROBE_TIMEOUT_SECONDS
    assert _names(backend) == ["interrupted", "interrupted"]
    assert backend.error == "PBS pbs.example:8007 is not reachable."
    assert node.calls == [
        "kill scsi0",
        "error scsi0",
        "unmap /dev/loop3",
        "kill scsi1",
        "error scsi1",
        "unmap /dev/loop4",
    ]
    watcher.tick(5)
    assert len(backend.statuses()) == 2  # the same reason is not reported again
    assert ("reconnect", PLAN_ID) not in backend.calls  # no key fetched while PBS is down

    node.calls.clear()
    node.pbs_up = True
    watcher.tick(5)
    assert [c for c in node.calls if not c.startswith("kill")] == [
        "map drive-scsi0.img.fidx",
        "connect scsi0 /dev/loop7",
        "map drive-scsi1.img.fidx",
        "connect scsi1 /dev/loop8",
        "resume",
    ]
    assert _names(backend)[-1] == "recovered"
    assert [d["device"] for d in backend.devices] == ["/dev/loop7", "/dev/loop8"]
    assert node.vm_state == "running"


def test_one_failed_read_is_tolerated_while_pbs_answers(watcher, node, backend):
    """A busy PBS: a read that waits behind many others can exceed the timeout."""
    node.alive.discard("/dev/loop3")
    watcher.tick()
    node.alive.add("/dev/loop3")
    watcher.tick()
    watcher.tick()
    assert _names(backend) == [] and node.calls == []

    node.alive.discard("/dev/loop3")  # PBS restarted quickly: it answers, the mapping stays dead
    watcher.tick()
    watcher.tick()
    assert _names(backend) == ["interrupted", "recovered"]


def test_a_vm_that_did_not_read_meanwhile_is_not_resumed(watcher, node, backend):
    node.outage()
    node.vm_state = "running"
    for _ in range(2):
        watcher.tick()
    node.pbs_up = True
    watcher.tick(5)

    assert "resume" not in node.calls and _names(backend)[-1] == "recovered"


def test_a_vm_paused_by_the_operator_stays_paused(watcher, node, backend):
    node.outage()
    node.vm_state = "paused"
    for _ in range(2):
        watcher.tick()
    node.pbs_up = True
    watcher.tick(5)

    assert "resume" not in node.calls and _names(backend)[-1] == "recovered"


def test_an_agent_restarted_between_repair_and_resume_still_resumes(watcher, node, backend, monkeypatch):
    """It no longer knows which mappings are new, so it maps them once more."""
    node.outage()
    for _ in range(2):
        watcher.tick()
    node.pbs_up = True

    def crash(vmid):
        raise KeyboardInterrupt

    monkeypatch.setattr(ir, "resume_vm", crash)
    with pytest.raises(KeyboardInterrupt):
        watcher.tick(5)
    monkeypatch.setattr(ir, "resume_vm", node.resume)
    watcher.timers, watcher.failures = {}, {}
    watcher.tick(5)

    assert node.vm_state == "running" and _names(backend)[-1] == "recovered"


def test_a_dead_mapping_that_still_answers_from_its_cache_is_replaced_too(watcher, node, backend):
    """Seen with a real PBS: the client keeps 8 chunks in memory, so the probe of
    a 64 MiB disk succeeded on a dead connection."""
    node.outage()
    node.alive.add("/dev/loop4")
    for _ in range(2):
        watcher.tick()
    node.pbs_up = True
    watcher.tick(5)

    assert [d["device"] for d in backend.devices] == ["/dev/loop7", "/dev/loop8"]
    assert _names(backend)[-1] == "recovered"


def test_mappings_already_replaced_are_kept_when_a_later_one_fails(watcher, node, backend, monkeypatch):
    node.outage()
    for _ in range(2):
        watcher.tick()
    node.pbs_up = True
    real_connect = node.connect

    def fail_once(name, loop):
        if name.endswith("scsi1"):
            monkeypatch.setattr(stable_device, "connect", real_connect)
            raise stable_device.StableDeviceError("boom")
        real_connect(name, loop)

    monkeypatch.setattr(stable_device, "connect", fail_once)
    watcher.tick(5)
    watcher.tick(5)

    assert node.calls.count("map drive-scsi0.img.fidx") == 1
    assert _names(backend)[-1] == "recovered"


def test_a_failed_attempt_is_reported_and_repeated(watcher, node, backend):
    node.outage()
    for _ in range(2):
        watcher.tick()
    node.pbs_up = True
    node.map_error = "Error: snapshot vm/116/... does not exist"
    watcher.tick(5)
    assert "does not exist" in backend.error and node.vm_state == "io-error"

    watcher.tick(5)
    assert _names(backend)[-1] == "recovered" and node.vm_state == "running"


def test_a_leftover_mapping_is_removed_but_a_working_one_is_not(watcher, node, backend):
    node.outage()
    for _ in range(2):
        watcher.tick()
    node.pbs_up = True
    node.alive.add("/dev/loop21")
    node.listed = {
        "/dev/loop20": f"r@pbs!t@pbs.example:8007:store1:{SNAPSHOT}/drive-scsi0.img",
        "/dev/loop21": f"r@pbs!t@pbs.example:8007:store1:{SNAPSHOT}/drive-scsi0.img",
        "/dev/loop22": f"r@pbs!t@pbs.example:8007:store1:{SNAPSHOT}/drive-scsi1.img",
    }
    node.map_error = "Error: the given archive is already mapped, cannot map twice"

    watcher.tick(5)

    assert "unmap /dev/loop20" in node.calls
    assert "unmap /dev/loop21" not in node.calls and "unmap /dev/loop22" not in node.calls
    assert _names(backend)[-1] == "recovered"


def test_nothing_is_touched_when_the_backend_does_not_know_yet(watcher, node, backend, monkeypatch):
    def refuse(*a, **kw):
        raise LabAgentApiError(422, "unknown status")

    monkeypatch.setattr(backend, "report_instant_recovery_status", refuse)
    node.outage()
    with pytest.raises(LabAgentApiError):
        watcher.tick()

    assert node.calls == []


def test_a_disk_already_moved_is_ignored(watcher, node, backend):
    watcher.on_overlay = {"scsi1"}
    node.alive.discard("/dev/loop3")
    for _ in range(3):
        watcher.tick()

    assert _names(backend) == []


def test_a_restarted_node_is_lost(watcher, node, backend):
    node.tables.clear()
    watcher.tick()

    [(_, status, kw)] = backend.statuses()
    assert status == "lost" and "restarted" in kw["error"]


def test_a_disk_error_with_a_readable_backup_needs_the_operator(watcher, node, backend):
    """A damaged chunk or a full overlay storage: mapped again once, then left
    alone, because resuming would loop."""
    node.vm_state = "io-error"
    watcher.tick()
    assert _names(backend) == ["interrupted", "recovered"] and node.vm_state == "running"

    node.vm_state = "io-error"
    node.calls.clear()
    for _ in range(3):
        watcher.tick()
    assert _names(backend)[2:] == ["interrupted"] and backend.kind == "disk_error"
    assert node.calls == []

    node.vm_state = "running"  # freed up space, resumed in PVE
    watcher.tick()
    assert _names(backend)[-1] == "recovered"


def test_discard_while_interrupted_releases_the_mappings_before_stopping_the_vm(tmp_path, node, backend, monkeypatch):
    node.outage()
    backend.kind = "backup_unreachable"
    monkeypatch.setattr(ir, "vm_status", lambda vmid: "running")
    monkeypatch.setattr(ir, "get_vm_config", lambda vmid: OUR_VM)
    monkeypatch.setattr(ir, "stop_vm", lambda vmid: node.calls.append("stop"))
    monkeypatch.setattr(ir, "destroy_vm", lambda vmid: node.calls.append("destroy"))
    monkeypatch.setattr(ir, "scope_active", lambda unit: unit in node.scopes)

    ir.discard_instant_recovery(backend.job("discard"), _config(tmp_path), backend)

    assert node.calls.index("error scsi1") < node.calls.index("stop") < node.calls.index("remove scsi0")
    assert node.calls.count("unmap /dev/loop3") == 1
    assert _names(backend) == ["discarded"]


def test_finish_unmaps_the_current_loop_device_and_restores_error_handling(tmp_path, node, backend, monkeypatch):
    node.tables[f"resurgam-ir-{PLAN_ID}-scsi0"] = "/dev/loop9"  # newer than what was reported
    vm = {
        **OUR_VM,
        "scsi0": "local-lvm:vm-200-disk-1,cache=writeback,rerror=stop,size=64G,werror=stop",
        "ide2": "none,media=cdrom",
    }
    options = {}
    monkeypatch.setattr(ir, "get_vm_config", lambda vmid: vm)
    monkeypatch.setattr(ir, "set_vm_options", lambda vmid, opts: options.update(opts))
    monkeypatch.setattr(ir, "scope_active", lambda unit: unit in node.scopes)

    ir.finish_instant_recovery(backend.job("finish"), _config(tmp_path), backend)

    assert node.calls == ["remove scsi0", "unmap /dev/loop9", "remove scsi1", "unmap /dev/loop4"]
    assert options["scsi0"] == "local-lvm:vm-200-disk-1,cache=writeback,size=64G"
    assert "ide2" not in options
    assert _names(backend) == ["finished"]


# --- stable_device ---------------------------------------------------------------

NAME = f"resurgam-ir-{PLAN_ID}-scsi0"


@pytest.fixture
def dmsetup(monkeypatch):
    env = {"calls": [], "table": "0 8192 linear 7:3 0"}

    def run(command, **kw):
        env["calls"].append(" ".join(command[1:]))
        return subprocess.CompletedProcess(command, 0, env["table"] + "\n" if command[1] == "table" else "", "")

    monkeypatch.setattr(stable_device.shutil, "which", lambda name: f"/usr/sbin/{name}")
    monkeypatch.setattr(stable_device, "run_subprocess", run)
    monkeypatch.setattr(stable_device, "_sectors", lambda loop: 8192)
    return env


def test_stable_device_is_read_only(dmsetup):
    assert stable_device.create(NAME, "/dev/loop3") == f"/dev/mapper/{NAME}"
    assert dmsetup["calls"] == [f"create {NAME} --readonly --table 0 8192 linear /dev/loop3 0"]


def test_disconnect_switches_to_the_error_target_once(dmsetup):
    assert stable_device.loop_device(NAME) == "/dev/loop3"
    stable_device.disconnect(NAME)
    assert f"reload {NAME} --readonly --table 0 8192 error" in dmsetup["calls"]
    dmsetup["calls"].clear()
    dmsetup["table"] = "0 8192 error"
    stable_device.disconnect(NAME)
    assert dmsetup["calls"] == [f"table {NAME}"]
    assert stable_device.loop_device(NAME) is None


def test_connect_refuses_a_device_of_another_size(dmsetup, monkeypatch):
    monkeypatch.setattr(stable_device, "_sectors", lambda loop: 4096)
    with pytest.raises(stable_device.StableDeviceError, match="not the same backup"):
        stable_device.connect(NAME, "/dev/loop7")


def test_stable_device_only_touches_its_own_names(dmsetup):
    for call in (stable_device.remove, stable_device.disconnect):
        with pytest.raises(stable_device.StableDeviceError):
            call("pve-root")
    assert dmsetup["calls"] == []


def test_volumes_the_host_activated_on_a_guest_disk_are_removed_top_down(dmsetup, monkeypatch):
    holders = {"loop3": ["dm-1", "dm-5"], "dm-5": ["dm-6"], "dm-6": [], "dm-1": []}
    names = {"dm-1": NAME, "dm-5": "guestvg-pool", "dm-6": "guestvg-data"}

    def fake_open(path):
        import io

        return io.StringIO(names[path.split("/")[4]] + "\n")

    monkeypatch.setattr(stable_device.os, "listdir", lambda path: holders[path.split("/")[4]])
    monkeypatch.setattr(stable_device, "open", fake_open, raising=False)

    stable_device.remove_holders("/dev/loop3")

    assert dmsetup["calls"] == ["remove --retry guestvg-data", "remove --retry guestvg-pool"]


def test_vm_run_state_reads_the_qemu_state(monkeypatch):
    monkeypatch.setattr(qm.shutil, "which", lambda name: f"/usr/sbin/{name}")
    output = "cpus: 4\nname: x\nqmpstatus: io-error\nstatus: running\n"
    monkeypatch.setattr(qm, "_run", lambda command: subprocess.CompletedProcess(command, 0, output, ""))
    assert qm.vm_run_state(200) == "io-error"
