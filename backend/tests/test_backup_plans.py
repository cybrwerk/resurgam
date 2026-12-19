"""Backup plans (ADR 0041): render, preview/apply, adopt, drift, tag selection."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from resurgam_api.backup_plans import render, service
from resurgam_api.connectivity import pbs_api, pve_api
from resurgam_api.connectivity.models import (
    GuestListResult,
    PbsPruneJob,
    PbsPruneJobListResult,
    PoolMembersResult,
    RemoteGuest,
)
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.backup_plan import BackupPlan, BackupPlanJob
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot, ProtectionPolicy
from tests.test_backup_gaps import (
    _create_customer,
    _create_pbs_instance,
    _create_pve_cluster,
    _import_datastore,
    _viewer_headers,
)

STORAGE = {"type": "pbs", "server": "pbs-a.example", "datastore": "main", "namespace": "tenant"}


class FakeInfra:
    """PVE backup jobs, guests and pools, and PBS prune jobs, in memory."""

    def __init__(self, monkeypatch):
        self.vzdump: dict[str, dict] = {}
        self.prune: dict[str, PbsPruneJob] = {}
        self.guests = [
            RemoteGuest(vmid=101, node="n1", guest_type="qemu", name="web", tags=("prod",)),
            RemoteGuest(vmid=102, node="n1", guest_type="qemu", name="db", tags=("prod", "sql")),
            RemoteGuest(vmid=103, node="n2", guest_type="lxc", name="dev", tags=()),
        ]
        self.pools = {"gold": {101, 103}}
        self.storage = dict(STORAGE)
        self.writes: list[tuple] = []
        m = monkeypatch
        m.setattr(service, "cluster_access", lambda *a: (None, "t"))
        m.setattr(service, "pbs_access", lambda *a: (None, "t"))
        m.setattr(pve_api, "get_storage_config", lambda *a, **k: (dict(self.storage), None))
        m.setattr(pve_api, "list_vzdump_jobs_raw", lambda *a, **k: ([dict(j) for j in self.vzdump.values()], None))
        m.setattr(pve_api, "list_guests", lambda *a, **k: GuestListResult(reachable=True, guests=list(self.guests)))
        m.setattr(
            pve_api,
            "get_pool_members",
            lambda *a, poolid, **k: PoolMembersResult(reachable=True, member_vmids=frozenset(self.pools[poolid])),
        )
        m.setattr(pve_api, "create_vzdump_job_config", self._vz_create)
        m.setattr(pve_api, "update_vzdump_job", self._vz_update)
        m.setattr(
            pve_api,
            "delete_vzdump_job",
            lambda *a, job_id, **k: self._log("vz-delete", job_id) or self.vzdump.pop(job_id),
        )
        m.setattr(
            pbs_api,
            "list_prune_jobs",
            lambda *a, **k: PbsPruneJobListResult(reachable=True, jobs=list(self.prune.values())),
        )
        m.setattr(
            pbs_api,
            "create_prune_job",
            lambda *a, job, **k: self._log("pr-create", job.id) or self.prune.__setitem__(job.id, job),
        )
        m.setattr(pbs_api, "update_prune_job", self._pr_update)
        m.setattr(
            pbs_api,
            "delete_prune_job",
            lambda *a, job_id, **k: self._log("pr-delete", job_id) or self.prune.pop(job_id),
        )

    def _log(self, *entry):
        self.writes.append(entry)

    def _vz_create(self, *a, job_id, config, **k):
        self._log("vz-create", job_id)
        # PVE returns numbers and prune-backups as an object.
        job = {"id": job_id, **config}
        job["enabled"] = int(job["enabled"])
        job["prune-backups"] = dict(p.split("=") for p in job["prune-backups"].split(","))
        self.vzdump[job_id] = job

    def _vz_update(self, *a, job_id, changes, **k):
        self._log("vz-update", job_id, dict(changes))
        job = self.vzdump[job_id]
        for key in (changes.get("delete") or "").split(","):
            job.pop(key, None)
        job.update({k: v for k, v in changes.items() if k != "delete"})

    def _pr_update(self, *a, job_id, changes, delete=None, **k):
        self._log("pr-update", job_id, dict(changes))
        config = render.normalize_prune(self.prune[job_id])
        config.update(changes)
        for key in delete or []:
            config.pop(key, None)
        self.prune[job_id] = render.prune_job_from_config(job_id, config)


@pytest.fixture
def setup(client, platform_admin_headers, db_session, monkeypatch):
    infra = FakeInfra(monkeypatch)
    cluster = _create_pve_cluster(client, platform_admin_headers)
    pbs = _create_pbs_instance(client, platform_admin_headers, "Site A", "pbs-a.example")
    store = _import_datastore(client, platform_admin_headers, pbs, monkeypatch, "main")
    customer = _create_customer(db_session, "acme")
    return {"infra": infra, "cluster": cluster, "store": store, "customer": str(customer)}


def _plan_body(setup, **overrides):
    body = {
        "customer_id": setup["customer"],
        "name": "Prod daily",
        "pve_cluster_id": setup["cluster"],
        "selection_mode": "vmids",
        "vmids": [102, 101],
        "schedule": "02:30",
        "storage": "pbs-main",
        "keep_last": 2,
        "keep_daily": 7,
    }
    body.update(overrides)
    return body


def _create(client, headers, setup, **overrides) -> dict:
    response = client.post("/api/v1/backup-plans", json=_plan_body(setup, **overrides), headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _apply(client, headers, plan_id) -> dict:
    preview = client.get(f"/api/v1/backup-plans/{plan_id}/preview", headers=headers).json()
    response = client.post(
        f"/api/v1/backup-plans/{plan_id}/apply", json={"preview_hash": preview["preview_hash"]}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


# --- Rendering -----------------------------------------------------------------------------


def test_normalize_matches_what_pve_returns():
    live = {
        "id": "x",
        "all": 1,
        "enabled": 1,
        "exclude": "123,9",
        "prune-backups": {"keep-last": "3", "keep-daily": "7"},
        "schedule": "02:30",
        "fleecing": {"enabled": 0},
        "next-run": 1797298200,
    }
    assert render.normalize_vzdump(live) == {
        "all": "1",
        "enabled": "1",
        "exclude": "9,123",
        "prune-backups": "keep-daily=7,keep-last=3",
        "schedule": "02:30",
    }
    # PVE's default without prune-backups is keep-all=1.
    assert render.normalize_vzdump({"id": "y", "vmid": "5"})["prune-backups"] == "keep-all=1"


def test_write_plan_sends_changes_and_deletes_managed_keys_only():
    current = {"pool": "gold", "schedule": "02:30", "enabled": "1"}
    desired = {"vmid": "101", "schedule": "03:00", "enabled": "1"}
    assert render.write_plan(current, desired) == ({"vmid": "101", "schedule": "03:00"}, ["pool"])


# --- Create, preview, apply -----------------------------------------------------------------


def test_create_preview_apply_and_audit(client, platform_admin_headers, db_session, setup):
    infra = setup["infra"]
    plan = _create(client, platform_admin_headers, setup)
    assert plan["status"] == "draft"
    assert (plan["datastore_name"], plan["namespace"]) == ("main", "tenant")
    assert infra.writes == []  # creating writes nothing

    preview = client.get(f"/api/v1/backup-plans/{plan['id']}/preview", headers=platform_admin_headers).json()
    assert preview["can_apply"] and preview["conflicts"] == []
    assert [(j["kind"], j["action"]) for j in preview["jobs"]] == [("vzdump", "create"), ("prune", "create")]
    vz = {c["field"]: c["expected"] for c in preview["jobs"][0]["changes"]}
    assert vz["vmid"] == "101,102" and vz["prune-backups"] == "keep-all=1" and vz["schedule"] == "02:30"
    pr = {c["field"]: c["expected"] for c in preview["jobs"][1]["changes"]}
    assert pr == {
        "store": "main",
        "ns": "tenant",
        "schedule": "daily",
        "max-depth": "0",
        "disable": "0",
        "keep-last": "2",
        "keep-daily": "7",
        "comment": pr["comment"],
    }
    assert preview["covered_vmids"] == [101, 102]

    stale = client.post(
        f"/api/v1/backup-plans/{plan['id']}/apply", json={"preview_hash": "0000"}, headers=platform_admin_headers
    )
    assert stale.status_code == 409 and stale.json()["code"] == "preview_changed"

    after = _apply(client, platform_admin_headers, plan["id"])
    assert [j["action"] for j in after["jobs"]] == ["none", "none"]
    job_id = render.job_id(db_session.get(BackupPlan, uuid.UUID(plan["id"])))
    assert set(infra.vzdump) == {job_id} and set(infra.prune) == {job_id}
    assert infra.prune[job_id].max_depth == 0

    detail = client.get(f"/api/v1/backup-plans/{plan['id']}", headers=platform_admin_headers).json()
    assert detail["status"] == "applied" and {j["kind"] for j in detail["jobs"]} == {"vzdump", "prune"}
    assert db_session.query(AuditEvent).filter_by(action="backup_plan_applied").count() == 1


def test_retention_effect_and_namespace_conflicts(client, platform_admin_headers, db_session, setup):
    infra = setup["infra"]
    now = datetime.now(UTC)
    group = BackupGroup(
        datastore_id=uuid.UUID(setup["store"]),
        namespace="tenant",
        backup_type="vm",
        backup_id="101",
        resolved_name="web",
        last_synced_at=now,
    )
    db_session.add(group)
    db_session.flush()
    for i in range(5):
        db_session.add(
            BackupSnapshot(
                backup_group_id=group.id, snapshot_time=now - timedelta(days=i), size_bytes=1, last_synced_at=now
            )
        )
    db_session.commit()
    plan = _create(client, platform_admin_headers, setup, keep_daily=None, keep_last=2)
    preview = client.get(f"/api/v1/backup-plans/{plan['id']}/preview", headers=platform_admin_headers).json()
    assert preview["retention"]["removed"] == 3
    assert preview["retention"]["per_workload"] == [{"workload": "web (101)", "kept": 2, "removed": 3}]

    # A hand-made prune job on the same namespace blocks apply.
    infra.prune["old"] = PbsPruneJob(id="old", store="main", ns="tenant", keep_last=9, schedule="daily")
    preview = client.get(f"/api/v1/backup-plans/{plan['id']}/preview", headers=platform_admin_headers).json()
    assert not preview["can_apply"] and "old" in preview["conflicts"][0]
    del infra.prune["old"]

    # A second plan on the namespace with another retention conflicts too.
    other = _create(client, platform_admin_headers, setup, name="Other", keep_last=5)
    preview = client.get(f"/api/v1/backup-plans/{other['id']}/preview", headers=platform_admin_headers).json()
    assert any("Prod daily" in c for c in preview["conflicts"])


def test_storage_must_be_a_known_pbs_datastore(client, platform_admin_headers, setup):
    setup["infra"].storage = {"type": "dir"}
    response = client.post("/api/v1/backup-plans", json=_plan_body(setup), headers=platform_admin_headers)
    assert response.status_code == 422 and response.json()["code"] == "storage_not_pbs"
    setup["infra"].storage = {**STORAGE, "server": "elsewhere.example"}
    response = client.post("/api/v1/backup-plans", json=_plan_body(setup), headers=platform_admin_headers)
    assert response.json()["code"] == "pbs_not_connected"
    bad = client.post(
        "/api/v1/backup-plans", json=_plan_body(setup, selection_mode="pool"), headers=platform_admin_headers
    )
    assert bad.status_code == 422


def test_editing_is_pending_until_applied_and_switching_selection_deletes_keys(client, platform_admin_headers, setup):
    infra = setup["infra"]
    plan = _create(client, platform_admin_headers, setup)
    _apply(client, platform_admin_headers, plan["id"])
    body = _plan_body(setup, selection_mode="pool", pool="gold", vmids=[])
    body.pop("customer_id")
    assert (
        client.put(f"/api/v1/backup-plans/{plan['id']}", json=body, headers=platform_admin_headers).status_code == 200
    )
    preview = client.get(f"/api/v1/backup-plans/{plan['id']}/preview", headers=platform_admin_headers).json()
    assert preview["jobs"][0]["action"] == "update"
    assert preview["covered_vmids"] == [101, 103]
    _apply(client, platform_admin_headers, plan["id"])
    job = next(iter(infra.vzdump.values()))
    assert job["pool"] == "gold" and "vmid" not in job
    assert infra.writes[-1][2]["delete"] == "vmid"


# --- Drift --------------------------------------------------------------------------------


def _check(db_session, test_settings):
    for plan in db_session.query(BackupPlan).all():
        plan.checked_at = None
    db_session.commit()
    return service.run_due_backup_plan_checks(db_session, test_settings, 15)


def test_drift_alarm_restore_and_adopt(client, platform_admin_headers, db_session, test_settings, setup):
    infra = setup["infra"]
    plan = _create(client, platform_admin_headers, setup)
    _apply(client, platform_admin_headers, plan["id"])
    job_id = next(iter(infra.vzdump))

    infra.vzdump[job_id]["schedule"] = "23:00"
    assert _check(db_session, test_settings) == 1
    detail = client.get(f"/api/v1/backup-plans/{plan['id']}", headers=platform_admin_headers).json()
    assert detail["status"] == "drift" and detail["severity"] == "warning"
    vz = next(j for j in detail["jobs"] if j["kind"] == "vzdump")
    assert vz["drift_state"] == "changed" and vz["drift"] == [
        {"field": "schedule", "expected": "02:30", "actual": "23:00"}
    ]
    alarms = [
        a for a in client.get("/api/v1/alarms", headers=platform_admin_headers).json() if "backup_plan" in a["type"]
    ]
    assert [a["type"] for a in alarms] == ["backup_plan_drift_warning"]
    assert "schedule" in alarms[0]["message"]

    # Adopt the change: the plan takes 23:00, no drift.
    response = client.post(f"/api/v1/backup-plans/{plan['id']}/jobs/vzdump/adopt-live", headers=platform_admin_headers)
    assert response.status_code == 200 and response.json()["schedule"] == "23:00"
    assert response.json()["status"] == "applied"

    # Switched off on PVE: critical; restore writes it back.
    infra.vzdump[job_id]["enabled"] = 0
    _check(db_session, test_settings)
    alarms = [
        a for a in client.get("/api/v1/alarms", headers=platform_admin_headers).json() if "backup_plan" in a["type"]
    ]
    assert [a["type"] for a in alarms] == ["backup_plan_drift_critical"]
    zabbix = client.get("/api/v1/zabbix/backup-plans", headers=platform_admin_headers).json()
    assert zabbix == {"drifted_plans": 1, "critical_plans": 1}
    assert (
        client.post(
            f"/api/v1/backup-plans/{plan['id']}/jobs/vzdump/restore", headers=platform_admin_headers
        ).status_code
        == 200
    )
    assert str(infra.vzdump[job_id]["enabled"]) == "1"
    _check(db_session, test_settings)
    assert not [
        a for a in client.get("/api/v1/alarms", headers=platform_admin_headers).json() if "backup_plan" in a["type"]
    ]

    # Deleted on PBS: missing; restore recreates it.
    prune_id = next(iter(infra.prune))
    del infra.prune[prune_id]
    _check(db_session, test_settings)
    pr = next(
        j
        for j in client.get(f"/api/v1/backup-plans/{plan['id']}", headers=platform_admin_headers).json()["jobs"]
        if j["kind"] == "prune"
    )
    assert pr["drift_state"] == "missing"
    assert (
        client.post(f"/api/v1/backup-plans/{plan['id']}/jobs/prune/restore", headers=platform_admin_headers).status_code
        == 200
    )
    assert prune_id in infra.prune
    assert (
        client.post(f"/api/v1/backup-plans/{plan['id']}/jobs/prune/restore", headers=platform_admin_headers).status_code
        == 409
    )


def test_timed_disable_is_not_drift(client, platform_admin_headers, db_session, test_settings, setup):
    from resurgam_api.models.pve import PveBackupJobReenable

    infra = setup["infra"]
    plan = _create(client, platform_admin_headers, setup)
    _apply(client, platform_admin_headers, plan["id"])
    job_id = next(iter(infra.vzdump))
    infra.vzdump[job_id]["enabled"] = 0
    db_session.add(
        PveBackupJobReenable(
            pve_cluster_id=uuid.UUID(setup["cluster"]),
            job_id=job_id,
            reenable_at=datetime.now(UTC) + timedelta(hours=2),
        )
    )
    db_session.commit()
    _check(db_session, test_settings)
    assert db_session.query(BackupPlanJob).filter(BackupPlanJob.drift_state.isnot(None)).count() == 0


# --- Tags -------------------------------------------------------------------------------------


def test_tag_selection_follows_tags_unless_the_job_drifted(
    client, platform_admin_headers, db_session, test_settings, setup
):
    infra = setup["infra"]
    plan = _create(client, platform_admin_headers, setup, selection_mode="tags", tags=["Prod"], vmids=[])
    _apply(client, platform_admin_headers, plan["id"])
    job_id = next(iter(infra.vzdump))
    assert infra.vzdump[job_id]["vmid"] == "101,102"

    infra.guests.append(RemoteGuest(vmid=104, node="n2", guest_type="qemu", name="new", tags=("prod",)))
    _check(db_session, test_settings)
    assert infra.vzdump[job_id]["vmid"] == "101,102,104"
    event = db_session.query(AuditEvent).filter_by(action="backup_plan_tag_selection_updated").one()
    assert event.actor_label == service.AUTOMATIC_ACTOR
    assert db_session.get(BackupPlan, uuid.UUID(plan["id"])).resolved_vmids == [101, 102, 104]

    # Someone edits the VMID list on PVE: drift, and the tags no longer write.
    infra.vzdump[job_id]["vmid"] = "101"
    infra.guests.append(RemoteGuest(vmid=105, node="n2", guest_type="qemu", name="x", tags=("prod",)))
    _check(db_session, test_settings)
    assert infra.vzdump[job_id]["vmid"] == "101"
    row = db_session.query(BackupPlanJob).filter_by(kind="vzdump").one()
    assert row.drift_state == "changed"
    response = client.post(f"/api/v1/backup-plans/{plan['id']}/jobs/vzdump/adopt-live", headers=platform_admin_headers)
    assert response.status_code == 409 and response.json()["code"] == "tags_selection"


# --- Adopt ---------------------------------------------------------------------------------


def test_adopt_existing_job_without_changing_it(client, platform_admin_headers, db_session, setup):
    infra = setup["infra"]
    infra.vzdump["backup-abc"] = {
        "id": "backup-abc",
        "all": 1,
        "exclude": "103",
        "enabled": 1,
        "schedule": "21:00",
        "storage": "pbs-main",
        "mode": "snapshot",
        "notes-template": "{{guestname}}",
        "comment": "Daily All",
        "prune-backups": {"keep-last": "3"},
    }
    body = {
        "pve_cluster_id": setup["cluster"],
        "job_id": "backup-abc",
        "customer_id": setup["customer"],
        "name": "Daily All",
    }
    response = client.post("/api/v1/backup-plans/adopt", json=body, headers=platform_admin_headers)
    assert response.status_code == 201, response.text
    plan = response.json()
    assert infra.writes == []
    assert (plan["selection_mode"], plan["exclude_vmids"], plan["keep_last"], plan["status"]) == (
        "all",
        [103],
        3,
        "applied",
    )
    # Pending: RESURGAM's comment, retention moved out of the PVE job into a PBS prune job.
    preview = client.get(f"/api/v1/backup-plans/{plan['id']}/preview", headers=platform_admin_headers).json()
    vz = {c["field"]: c for c in preview["jobs"][0]["changes"]}
    assert set(vz) == {"comment", "prune-backups"} and vz["prune-backups"]["expected"] == "keep-all=1"
    assert preview["jobs"][1]["action"] == "create"
    assert (
        client.post(
            "/api/v1/backup-plans/adopt", json={**body, "name": "Again"}, headers=platform_admin_headers
        ).status_code
        == 409
    )

    # Adopting with an existing prune job on the namespace takes it over as is.
    infra.vzdump["backup-def"] = {**infra.vzdump["backup-abc"], "id": "backup-def", "prune-backups": {"keep-all": "1"}}
    infra.prune["ns-prune"] = PbsPruneJob(id="ns-prune", store="main", ns="tenant", keep_daily=14, schedule="03:00")
    customer2 = _create_customer(db_session, "other")
    body2 = {**body, "job_id": "backup-def", "customer_id": str(customer2), "name": "Second"}
    plan2 = client.post("/api/v1/backup-plans/adopt", json=body2, headers=platform_admin_headers).json()
    assert (plan2["keep_daily"], plan2["prune_schedule"]) == (14, "03:00")
    assert {j["remote_id"] for j in plan2["jobs"]} == {"backup-def", "ns-prune"}

    # The adopted prune job reached the namespaces below; the plan's won't -- warned.
    db_session.add(
        BackupGroup(
            datastore_id=uuid.UUID(setup["store"]),
            namespace="tenant/sub",
            backup_type="vm",
            backup_id="900",
            last_synced_at=datetime.now(UTC),
        )
    )
    db_session.commit()
    preview2 = client.get(f"/api/v1/backup-plans/{plan2['id']}/preview", headers=platform_admin_headers).json()
    assert any("tenant/sub" in w for w in preview2["warnings"])


# --- Access, delete, policy ---------------------------------------------------------------


def test_scope_access_delete_and_policy_assignment(client, platform_admin_headers, db_session, test_settings, setup):
    infra = setup["infra"]
    policy = ProtectionPolicy(
        customer_id=uuid.UUID(setup["customer"]),
        name="Daily",
        expected_interval_hours=24,
        max_time_since_last_backup_hours=36,
    )
    db_session.add(policy)
    group = BackupGroup(
        datastore_id=uuid.UUID(setup["store"]),
        namespace="tenant",
        backup_type="vm",
        backup_id="101",
        last_synced_at=datetime.now(UTC),
    )
    db_session.add(group)
    db_session.commit()
    plan = _create(client, platform_admin_headers, setup, protection_policy_id=str(policy.id))
    _apply(client, platform_admin_headers, plan["id"])
    _check(db_session, test_settings)
    db_session.refresh(group)
    assert group.protection_policy_id == policy.id

    acme = _viewer_headers(db_session, test_settings, uuid.UUID(setup["customer"]))
    other = _viewer_headers(db_session, test_settings, _create_customer(db_session, "zz"))
    assert len(client.get("/api/v1/backup-plans", headers=acme).json()) == 1
    assert client.get("/api/v1/backup-plans", headers=other).json() == []
    assert client.get(f"/api/v1/backup-plans/{plan['id']}", headers=other).status_code == 404
    assert client.get(f"/api/v1/backup-plans/{plan['id']}/preview", headers=acme).status_code == 200
    assert (
        client.post(f"/api/v1/backup-plans/{plan['id']}/apply", json={"preview_hash": "x"}, headers=acme).status_code
        == 403
    )

    # Deleting keeps the jobs unless asked.
    assert client.delete(f"/api/v1/backup-plans/{plan['id']}", headers=platform_admin_headers).status_code == 204
    assert len(infra.vzdump) == 1 and len(infra.prune) == 1
    plan = _create(client, platform_admin_headers, setup, name="Again", vmids=[103])
    # Same namespace, same retention as the kept (now unmanaged) prune job -> conflict until removed.
    preview = client.get(f"/api/v1/backup-plans/{plan['id']}/preview", headers=platform_admin_headers).json()
    assert preview["conflicts"]
    infra.prune.clear()
    _apply(client, platform_admin_headers, plan["id"])
    response = client.delete(f"/api/v1/backup-plans/{plan['id']}?remove_jobs=true", headers=platform_admin_headers)
    assert response.status_code == 204
    assert len(infra.vzdump) == 1 and infra.prune == {}  # the first plan's vzdump job stayed


def test_migration_0086_up_and_down():
    import re

    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from alembic import command
    from tests.conftest import BACKEND_ROOT, TEST_DATABASE_URL, _ensure_database_exists

    url = re.sub(r"/[^/?]+$", "/resurgam_migration_0086_test", TEST_DATABASE_URL)
    _ensure_database_exists(url)
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    try:
        assert inspect(engine).has_table("backup_plans") and inspect(engine).has_table("backup_plan_jobs")
        command.downgrade(cfg, "0085")
        assert not inspect(engine).has_table("backup_plans")
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()
        command.downgrade(cfg, "base")
