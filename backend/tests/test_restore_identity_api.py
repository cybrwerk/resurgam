"""PVE 9.3 guest identity through the restore plan API: the `guest_identity`
check, the `allow_identity_mismatch` opt-in, and what reaches PVE."""

from resurgam_api.connectivity.models import GuestListResult, RemoteGuest
from tests.test_restore_execution_api import (
    _create_plan,
    _default_plan_body,
    _mock_pve_writes,
    _mock_reachable_pve,
    _setup_vm_snapshot,
)

BACKUP_CONFIG = "name: web\nmeta: creation-qemu=11.0.3,ctime=1795268840,uid=backupuid0000000000a\n"


def _existing_guest(monkeypatch, *, uid, backup_config=BACKUP_CONFIG, backup_error=None, version="9.3.1"):
    """VMID 200 exists (with `uid`); the backup's config and the node's
    version as PVE would report them. Returns the recorded PVE reads."""
    from resurgam_api.api.v1 import restore_execution as execution_module
    from resurgam_api.api.v1 import restore_plans as plans_module

    _mock_reachable_pve(monkeypatch, vmid_free=False, vmid=200)
    guests = GuestListResult(
        reachable=True, guests=[RemoteGuest(vmid=200, node="pve1", guest_type="qemu", name="other", uid=uid)]
    )
    monkeypatch.setattr(plans_module, "list_guests", lambda *a, **kw: guests)
    reads = {"extractconfig": [], "version": 0}

    def fake_extract(*a, **kw):
        reads["extractconfig"].append(kw["volume"])
        return (None, backup_error) if backup_error else (backup_config, None)

    def fake_version(*a, **kw):
        reads["version"] += 1
        return version, None

    monkeypatch.setattr(plans_module, "extract_backup_config", fake_extract)
    monkeypatch.setattr(execution_module, "get_node_version", fake_version)
    return reads


def _post(client, headers, cluster_id, snapshot_id, **overrides):
    body = _default_plan_body(
        backup_snapshot_id=str(snapshot_id), pve_cluster_id=cluster_id, vmid_intent="existing", **overrides
    )
    return client.post("/api/v1/restore-plans", json=body, headers=headers)


def _identity(plan_or_details):
    return next(c for c in plan_or_details["checks"] if c["check"] == "guest_identity")


def test_backup_of_another_guest_is_refused_without_opt_in(client, platform_admin_headers, db_session, monkeypatch):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, platform_admin_headers, db_session, monkeypatch)
    reads = _existing_guest(monkeypatch, uid="targetuid00000000000")

    response = _post(client, platform_admin_headers, cluster_id, snapshot_id)

    assert response.status_code == 400
    assert response.json()["code"] == "restore_plan_checks_failed"
    assert _identity(response.json()["details"])["status"] == "fail"
    assert reads["extractconfig"] == ["pbs-main:backup/vm/116/2026-09-14T00:48:57Z"]


def test_opt_in_creates_the_plan_with_a_warning_and_the_cli_flag(
    client, platform_admin_headers, db_session, monkeypatch
):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, platform_admin_headers, db_session, monkeypatch)
    _existing_guest(monkeypatch, uid="targetuid00000000000")

    response = _post(client, platform_admin_headers, cluster_id, snapshot_id, allow_identity_mismatch=True)

    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan["allow_identity_mismatch"] is True
    assert _identity({"checks": plan["checks_result"]})["status"] == "warn"
    assert "--force 1 --allow-identity-mismatch 1" in plan["generated_command"]


def test_same_guest_passes_without_opt_in(client, platform_admin_headers, db_session, monkeypatch):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, platform_admin_headers, db_session, monkeypatch)
    _existing_guest(monkeypatch, uid="backupuid0000000000a")

    plan = _post(client, platform_admin_headers, cluster_id, snapshot_id).json()

    assert _identity({"checks": plan["checks_result"]})["status"] == "pass"
    assert "--allow-identity-mismatch" not in plan["generated_command"]


def test_target_without_uid_is_not_compared(client, platform_admin_headers, db_session, monkeypatch):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, platform_admin_headers, db_session, monkeypatch)
    reads = _existing_guest(monkeypatch, uid=None)

    plan = _post(client, platform_admin_headers, cluster_id, snapshot_id).json()

    assert _identity({"checks": plan["checks_result"]})["status"] == "pass"
    assert reads["extractconfig"] == []


def test_unreadable_backup_config_is_unknown_not_blocking(client, platform_admin_headers, db_session, monkeypatch):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, platform_admin_headers, db_session, monkeypatch)
    _existing_guest(monkeypatch, uid="targetuid00000000000", backup_error="HTTP 403: Permission check failed")

    response = _post(client, platform_admin_headers, cluster_id, snapshot_id)

    assert response.status_code == 200
    assert _identity({"checks": response.json()["checks_result"]})["status"] == "unknown"


def test_opt_in_needs_an_existing_vmid_full_restore(client, platform_admin_headers, db_session, monkeypatch):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, platform_admin_headers, db_session, monkeypatch)
    _mock_reachable_pve(monkeypatch)

    body = _default_plan_body(
        backup_snapshot_id=str(snapshot_id), pve_cluster_id=cluster_id, allow_identity_mismatch=True
    )
    response = client.post("/api/v1/restore-plans", json=body, headers=platform_admin_headers)

    assert response.status_code == 422


def test_new_vmid_has_no_identity_check(client, platform_admin_headers, db_session, monkeypatch):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, platform_admin_headers, db_session, monkeypatch)
    _mock_reachable_pve(monkeypatch)

    plan = _create_plan(client, platform_admin_headers, cluster_id, snapshot_id)

    assert plan["allow_identity_mismatch"] is False
    assert all(c["check"] != "guest_identity" for c in plan["checks_result"])


def _execute_with(monkeypatch, client, headers, db_session, *, version):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, headers, db_session, monkeypatch)
    reads = _existing_guest(monkeypatch, uid="targetuid00000000000", version=version)
    plan = _post(client, headers, cluster_id, snapshot_id, allow_identity_mismatch=True).json()
    calls = _mock_pve_writes(monkeypatch)
    from resurgam_api.api.v1 import restore_execution as module

    sent = {}
    original = module.start_vm_restore

    def recording(*a, **kw):
        sent.update(kw)
        return original(*a, **kw)

    monkeypatch.setattr(module, "start_vm_restore", recording)
    response = client.post(f"/api/v1/restore-plans/{plan['id']}/execute", headers=headers)
    assert response.status_code == 200, response.text
    assert calls["start_vm_restore"] == 1
    return sent, reads


def test_execute_sends_the_option_on_pve_93(client, platform_admin_headers, db_session, monkeypatch):
    sent, reads = _execute_with(monkeypatch, client, platform_admin_headers, db_session, version="9.3.1")

    assert sent["allow_identity_mismatch"] is True
    assert sent["force"] is True
    assert reads["version"] == 1


def test_execute_leaves_the_option_out_before_pve_93(client, platform_admin_headers, db_session, monkeypatch):
    sent, _reads = _execute_with(monkeypatch, client, platform_admin_headers, db_session, version="9.2.4")

    assert "allow_identity_mismatch" not in sent


def test_execute_without_opt_in_does_not_ask_for_the_version(client, platform_admin_headers, db_session, monkeypatch):
    _c, cluster_id, _g, snapshot_id = _setup_vm_snapshot(client, platform_admin_headers, db_session, monkeypatch)
    reads = _existing_guest(monkeypatch, uid="backupuid0000000000a")
    plan = _post(client, platform_admin_headers, cluster_id, snapshot_id).json()
    _mock_pve_writes(monkeypatch)

    response = client.post(f"/api/v1/restore-plans/{plan['id']}/execute", headers=platform_admin_headers)

    assert response.status_code == 200
    assert reads["version"] == 0
