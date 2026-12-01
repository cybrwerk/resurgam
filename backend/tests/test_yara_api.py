"""ADR 0036: YARA rules (Forge, uploads, compile check), scans through the user
API and the agent backchannel, verdicts, accepting false positives, the alarm,
Zabbix, the sweep and the automatic triggers. PBS/PVE and the engine are
faked; nothing real is contacted or executed besides small shell scripts."""

import gzip
import hashlib
import io
import tarfile
import uuid
import zipfile
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.exc import DBAPIError

from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.yara import YaraHitAcceptance, YaraScan, YaraScanWorkload
from resurgam_api.yara import rules as yara_rules
from resurgam_api.yara import scans as yara_scans
from resurgam_api.yara.engine import count_rules
from tests.test_disk_mounts_api import (
    _customer,
    _group_and_snapshot,
    _lab_cluster,
    _pbs_and_datastore,
    _scoped_user,
)

BASE = "/api/v1/yara"
AGENT = "/api/v1/lab-agent/yara-scan-jobs"
RULE = 'rule Evil_Thing : RANSOM { meta: description = "evil" strings: $a = "EVIL" condition: $a }\n'


@pytest.fixture
def yr_engine(tmp_path, test_settings):
    """A stand-in `yr`: exits 0 unless the rules contain BROKEN."""
    path = tmp_path / "yr"
    path.write_text(
        '#!/bin/sh\nfor a in "$@"; do case "$a" in *:*) f="${a#*:}"; '
        'if grep -q BROKEN "$f" 2>/dev/null; then echo "error[E001]: syntax error in $f" >&2; exit 1; fi;; '
        "esac; done\nexit 0\n"
    )
    path.chmod(0o755)
    test_settings.yara_engine_path = str(path)
    return path


@pytest.fixture
def env(client, platform_admin_headers, db_session, test_settings, monkeypatch, yr_engine):
    customer_id = _customer(db_session)
    datastore_id = _pbs_and_datastore(client, platform_admin_headers, monkeypatch, customer_id)
    group_id, snapshot_id = _group_and_snapshot(db_session, datastore_id)
    cluster_id, agent = _lab_cluster(client, platform_admin_headers, db_session, lab_agent_node="pve1")
    operator, _ = _scoped_user(db_session, test_settings, customer_id)
    other_customer = _customer(db_session, "other")
    stranger, _ = _scoped_user(db_session, test_settings, other_customer)
    return {
        "group_id": group_id,
        "snapshot_id": snapshot_id,
        "cluster_id": cluster_id,
        "agent": agent,
        "operator": operator,
        "stranger": stranger,
        "datastore_id": datastore_id,
    }


def _settings_body(cluster_id=None, **overrides):
    body = {
        "scan_cluster_id": str(cluster_id) if cluster_id else None,
        "forge_package": "off",
        "forge_auto_update": True,
        "scan_on_anomaly": True,
        "window_start_hour": 20,
        "window_end_hour": 6,
        "helper_cores": 2,
        "helper_memory_mb": 2048,
        "skip_larger_mb": 256,
        "file_timeout_seconds": 60,
        "max_scan_hours": 8,
        "full_rescan_days": 30,
    }
    body.update(overrides)
    return body


def _upload(client, headers, name="my-rules.yar", content=RULE):
    return client.post(f"{BASE}/rules/uploads", headers=headers, files={"file": (name, content.encode(), "text/plain")})


def _ready(client, headers, env):
    assert client.put(f"{BASE}/settings", headers=headers, json=_settings_body(env["cluster_id"])).status_code == 200
    assert _upload(client, headers).status_code == 201


# --- rules -------------------------------------------------------------------------------------


def test_rule_helpers():
    assert count_rules(RULE + "private rule p { condition: true }\nglobal private rule g : t { condition: 1 }") == 3
    assert yara_rules.upload_namespace("My Rules-v2.YAR") == "own_my_rules_v2"
    assert yara_rules.upload_namespace("C:\\x\\a.yara") == "own_a"
    one, sha_one = yara_rules._bundle([yara_rules.Source("b", "x", {}), yara_rules.Source("a", "y", {})])
    two, sha_two = yara_rules._bundle([yara_rules.Source("a", "y", {}), yara_rules.Source("b", "x", {})])
    assert (one, sha_one) == (two, sha_two)  # deterministic
    # The agent computes the same identity (lab_agent/yara_scan.ruleset_sha256).
    digest = hashlib.sha256()
    for namespace, data in (("a", b"y"), ("b", b"x")):
        digest.update(namespace.encode() + b"\0" + hashlib.sha256(data).digest())
    assert sha_one == digest.hexdigest()


def test_uploads_are_compile_checked(client, platform_admin_headers, env, db_session):
    rules = client.get(f"{BASE}/rules", headers=platform_admin_headers).json()
    assert rules["engine_available"] is True and rules["active"] is None

    created = _upload(client, platform_admin_headers)
    assert created.status_code == 201, created.text
    active = created.json()["active"]
    assert active["rule_count"] == 1
    assert [(s["namespace"], s["kind"], s["rule_count"]) for s in active["sources"]] == [("own_my_rules", "upload", 1)]

    broken = _upload(client, platform_admin_headers, "second.yar", "rule b { condition: BROKEN }")
    assert broken.status_code == 400
    assert broken.json()["code"] == "yara_rules_do_not_compile"
    assert "E001" in broken.json()["message"]
    assert _upload(client, platform_admin_headers, "x.yar", "no rules here").json()["code"] == ("yara_rules_empty")
    # Uploading the same file name replaces it.
    assert (
        _upload(client, platform_admin_headers, "my-rules.yar", RULE + RULE.replace("Evil", "Bad")).status_code == 201
    )
    active = client.get(f"{BASE}/rules", headers=platform_admin_headers).json()["active"]
    assert [s["rule_count"] for s in active["sources"] if s["namespace"] == "own_my_rules"] == [2]

    removed = client.delete(f"{BASE}/rules/sources/own_my_rules", headers=platform_admin_headers)
    assert removed.status_code == 200
    assert all(s["namespace"] != "own_my_rules" for s in removed.json()["active"]["sources"])
    assert client.delete(f"{BASE}/rules/sources/forge", headers=platform_admin_headers).status_code == 409
    actions = {e.action for e in db_session.query(AuditEvent).filter(AuditEvent.action.like("yara_rules_%"))}
    assert actions == {"yara_rules_uploaded", "yara_rules_removed"}


def test_upload_rejects_non_text(client, platform_admin_headers, env):
    response = client.post(
        f"{BASE}/rules/uploads", headers=platform_admin_headers, files={"file": ("a.yar", b"\xff\xfe\x00", "x")}
    )
    assert response.json()["code"] == "yara_rules_not_text"


def test_rules_need_the_engine(client, platform_admin_headers, test_settings):
    test_settings.yara_engine_path = "/nonexistent/yr"
    response = _upload(client, platform_admin_headers)
    assert response.status_code == 503
    assert response.json()["code"] == "yara_engine_missing"


def _forge_zip(text: str, package="core") -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr(f"packages/{package}/yara-rules-{package}.yar", text)
    return raw.getvalue()


def test_forge_download_and_refresh(db_session, yr_engine, test_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/latest/download/yara-forge-rules-core.zip"):
            return httpx.Response(
                302,
                headers={
                    "location": "https://github.com/YARAHQ/yara-forge/releases/download/20261129/"
                    "yara-forge-rules-core.zip"
                },
            )
        if request.url.path.startswith("/YARAHQ/yara-forge/releases/download/"):
            # GitHub then redirects to its asset CDN, whose URL carries no tag.
            return httpx.Response(
                302, headers={"location": "https://release-assets.githubusercontent.com/github-production/abc?sig=x"}
            )
        return httpx.Response(200, content=_forge_zip(RULE))

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    fetched = yara_rules.download_forge("core", client=client)
    assert fetched.release == "20261129" and fetched.text == RULE

    settings = yara_rules.get_settings(db_session)
    settings.forge_package = "core"
    now = datetime.now(UTC)
    assert yara_rules.forge_update_due(settings, now)
    ruleset = yara_rules.apply_forge(
        db_session, str(yr_engine), settings, user_id=None, user_label=None, download=lambda p: fetched, now=now
    )
    assert ruleset.sources[0]["namespace"] == "forge" and ruleset.sources[0]["forge_release"] == "20261129"
    assert settings.forge_release == "20261129" and not yara_rules.forge_update_due(settings, now)
    # Same rules again: no new set.
    assert (
        yara_rules.apply_forge(
            db_session, str(yr_engine), settings, user_id=None, user_label=None, download=lambda p: fetched, now=now
        )
        is None
    )
    # A release that does not compile: refused, the error is kept, the old set stays.
    broken = yara_rules.ForgeDownload(release="20261206", text="rule x { condition: BROKEN }")
    with pytest.raises(yara_rules.RulesError):
        yara_rules.apply_forge(
            db_session, str(yr_engine), settings, user_id=None, user_label=None, download=lambda p: broken, now=now
        )
    assert "E001" in settings.forge_error
    assert yara_rules.active_ruleset(db_session).id == ruleset.id
    # Off removes it.
    settings.forge_package = "off"
    emptied = yara_rules.apply_forge(db_session, str(yr_engine), settings, user_id=None, user_label=None)
    assert emptied.sources == []


def test_forge_rejects_unexpected_archives():
    bad = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"not a zip")))
    with pytest.raises(yara_rules.RulesError, match="not what was expected"):
        yara_rules.download_forge("core", client=bad)
    with pytest.raises(yara_rules.RulesError):
        yara_rules.download_forge("full")


# --- settings ----------------------------------------------------------------------------------


def test_settings(client, platform_admin_headers, env):
    out = client.get(f"{BASE}/settings", headers=platform_admin_headers).json()
    assert out["scan_cluster_problems"] == ["scan_cluster_missing"]
    assert out["forge_package"] == "off" and out["window_start_hour"] == 20
    saved = client.put(f"{BASE}/settings", headers=platform_admin_headers, json=_settings_body(env["cluster_id"]))
    assert saved.status_code == 200 and saved.json()["scan_cluster_problems"] == []
    bad = client.put(f"{BASE}/settings", headers=platform_admin_headers, json=_settings_body(uuid.uuid4()))
    assert bad.status_code == 404
    assert client.get(f"{BASE}/settings", headers=env["operator"]).status_code == 403


# --- a scan end to end ----------------------------------------------------------------------------


def _result(**overrides):
    body = {
        "status": "completed",
        "cleaned_up": True,
        "incremental": False,
        "files_total": 100,
        "files_scanned": 98,
        "files_unchanged": 0,
        "files_too_large": 2,
        "files_unscannable": 0,
        "files_errors": 0,
        "bytes_scanned": 123456,
        "time_limit_reached": False,
        "volumes": [
            {"name": "disk1-part2-ntfs", "archive": "drive-scsi0.img.fidx", "mounted": True},
            {"name": None, "archive": "drive-scsi0.img.fidx", "mounted": False, "reason": "swap"},
        ],
        "hits": [
            {
                "path": "disk1-part2-ntfs/Users/a/evil.exe",
                "namespace": "own_my_rules",
                "rule": "Evil_Thing",
                "tags": ["RANSOM"],
                "description": "evil",
            },
        ],
        "error_samples": [],
    }
    body.update(overrides)
    return body


def test_scan_lifecycle(client, platform_admin_headers, env, db_session):
    # Not set up yet.
    early = client.post(f"{BASE}/scans", headers=env["operator"], json={"backup_snapshot_id": str(env["snapshot_id"])})
    assert early.status_code == 409 and early.json()["code"] == "yara_not_configured"
    _ready(client, platform_admin_headers, env)

    # A stranger cannot scan another customer's backup.
    body = {"backup_snapshot_id": str(env["snapshot_id"])}
    assert client.post(f"{BASE}/scans", headers=env["stranger"], json=body).status_code == 404
    created = client.post(f"{BASE}/scans", headers=env["operator"], json=body)
    assert created.status_code == 201, created.text
    scan = created.json()
    assert scan["status"] == "queued" and scan["trigger"] == "manual" and scan["verdict"] is None
    assert client.post(f"{BASE}/scans", headers=env["operator"], json=body).json()["code"] == ("yara_scan_exists")

    # The agent: list, claim, engine + rules.
    jobs = client.get(AGENT, headers=env["agent"]).json()
    assert [(j["id"], j["kind"], j["target_node"]) for j in jobs] == [(scan["id"], "scan", "pve1")]
    assert jobs[0]["helper_name"] == f"rsgm-yara-{scan['id'][:8]}"
    claim = client.post(f"{AGENT}/{scan['id']}/claim", headers=env["agent"])
    assert claim.status_code == 200, claim.text
    claim = claim.json()
    assert claim["helper_template_vmid"] == 9100 and claim["pbs_datastore"] == "store1"
    assert claim["snapshot_path"].startswith("vm/116/2026-09-14T00:48:57")
    assert claim["skip_larger_bytes"] == 256 * 1024 * 1024 and claim["max_scan_seconds"] == 8 * 3600
    assert "resurgam-yara-scan" in claim["user_data"]
    assert client.post(f"{AGENT}/{scan['id']}/claim", headers=env["agent"]).status_code == 409

    engine = client.get("/api/v1/lab-agent/yara/engine", headers=env["agent"])
    assert engine.status_code == 200
    assert engine.headers["x-resurgam-sha256"] == claim["engine_sha256"] == hashlib.sha256(engine.content).hexdigest()
    bundle = client.get(f"/api/v1/lab-agent/yara/rulesets/{claim['ruleset_id']}", headers=env["agent"])
    assert bundle.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(bundle.content))) as tar:
        assert tar.getnames() == ["own_my_rules.yar"]
    assert client.get(f"/api/v1/lab-agent/yara/rulesets/{uuid.uuid4()}", headers=env["agent"]).status_code == 404

    # Progress: resources and the helper's progress; a cancel comes back in the answer.
    progress = f"{AGENT}/{scan['id']}/progress"
    assert client.post(progress, headers=env["agent"], json={"helper_vmid": 4242}).json() == {"cancel": False}
    client.post(progress, headers=env["agent"], json={"data_device": {"role": "input", "device": "/dev/loop7"}})
    client.post(
        progress,
        headers=env["agent"],
        json={"mapped_device": {"archive": "drive-scsi0.img.fidx", "device": "/dev/loop8"}},
    )
    bad = client.post(progress, headers=env["agent"], json={"data_device": {"role": "input", "device": "/etc/x"}})
    assert bad.status_code == 422
    client.post(progress, headers=env["agent"], json={"progress": {"phase": "scanning", "files_done": 5, "x": "y"}})
    running = client.get(f"{BASE}/scans/{scan['id']}", headers=env["operator"]).json()
    assert running["status"] == "running" and running["progress"] == {"phase": "scanning", "files_done": 5}

    # The result.
    done = client.post(f"{AGENT}/{scan['id']}/result", headers=env["agent"], json=_result())
    assert done.status_code == 204, done.text
    detail = client.get(f"{BASE}/scans/{scan['id']}", headers=env["operator"]).json()
    assert detail["status"] == "completed" and detail["verdict"] == "hits"
    assert (detail["open_hits"], detail["total_hits"]) == (1, 1)
    assert detail["hits"][0]["path"] == "disk1-part2-ntfs/Users/a/evil.exe"
    assert detail["hits"][0]["tags"] == ["RANSOM"]
    assert detail["teardown_pending"] is False
    assert client.get(f"{BASE}/scans/{scan['id']}", headers=env["stranger"]).status_code == 404
    assert client.get(f"{BASE}/scans", headers=env["stranger"]).json()["scans"] == []

    workloads = client.get(f"{BASE}/workloads", headers=env["operator"]).json()["workloads"]
    assert [(w["latest_verdict"], w["latest_open_hits"], w["last_clean_snapshot_time"]) for w in workloads] == [
        ("hits", 1, None)
    ]
    alarms = [
        a for a in client.get("/api/v1/alarms", headers=platform_admin_headers).json() if a["type"] == "yara_hits"
    ]
    assert [(a["severity"], a["entity_id"]) for a in alarms] == [("critical", str(env["group_id"]))]
    assert "No clean backup" in alarms[0]["message"]
    zabbix = client.get("/api/v1/zabbix/yara", headers=platform_admin_headers).json()
    assert zabbix == {"workloads_with_hits": 1, "failed_scans_24h": 0, "queued_scans": 0}

    # Accepting the hit as a false positive: platform admins, with a reason.
    hit_id = detail["hits"][0]["id"]
    accept = {"hit_id": hit_id, "reason": "Our own admin tool"}
    assert client.post(f"{BASE}/hit-acceptances", headers=env["operator"], json=accept).status_code == 403
    short = client.post(f"{BASE}/hit-acceptances", headers=platform_admin_headers, json={**accept, "reason": "x"})
    assert short.status_code == 422
    accepted = client.post(f"{BASE}/hit-acceptances", headers=platform_admin_headers, json=accept)
    assert accepted.status_code == 201 and accepted.json()["acceptance"]["reason"] == "Our own admin tool"
    assert client.post(f"{BASE}/hit-acceptances", headers=platform_admin_headers, json=accept).status_code == 409
    detail = client.get(f"{BASE}/scans/{scan['id']}", headers=env["operator"]).json()
    assert detail["verdict"] == "clean" and detail["open_hits"] == 0
    # PBS still lists the backup (its last_synced_at matches the group's): it is the last clean one.
    group = db_session.get(BackupGroup, env["group_id"])
    snapshot = db_session.get(BackupSnapshot, env["snapshot_id"])
    group.last_synced_at = snapshot.last_synced_at = datetime.now(UTC)
    db_session.commit()
    workload = client.get(f"{BASE}/workloads", headers=env["operator"]).json()["workloads"][0]
    assert workload["latest_verdict"] == "clean"
    assert workload["last_clean_snapshot_time"].startswith("2026-09-14T00:48:57")
    assert not [
        a for a in client.get("/api/v1/alarms", headers=platform_admin_headers).json() if a["type"] == "yara_hits"
    ]

    # Append-only.
    row = db_session.query(YaraHitAcceptance).one()
    row.reason = "changed"
    with pytest.raises(DBAPIError):
        db_session.commit()
    db_session.rollback()

    actions = [e.action for e in db_session.query(AuditEvent).filter(AuditEvent.target_id == scan["id"])]
    assert {"yara_scan_requested", "yara_scan_started", "yara_scan_completed"} <= set(actions)


def test_incomplete_verdicts(client, platform_admin_headers, env, db_session):
    _ready(client, platform_admin_headers, env)
    group = db_session.get(BackupGroup, env["group_id"])
    snapshot = db_session.get(BackupSnapshot, env["snapshot_id"])
    scan = yara_scans.queue_scan(db_session, group, snapshot, trigger="manual")
    scan.status = "completed"
    scan.complete = True
    scan.volumes = [{"name": None, "mounted": False, "reason": "encrypted"}]
    assert yara_scans.verdict(scan, 0) == "incomplete"
    scan.volumes = [{"name": "x", "mounted": True}, {"name": None, "mounted": False, "reason": "no_filesystem"}]
    assert yara_scans.verdict(scan, 0) == "clean"
    scan.complete = False
    assert yara_scans.verdict(scan, 0) == "incomplete"
    assert yara_scans.verdict(scan, 2) == "hits"
    scan.status = "failed"
    assert yara_scans.verdict(scan, 0) is None


def test_completed_result_with_errors_is_incomplete(client, platform_admin_headers, env):
    _ready(client, platform_admin_headers, env)
    scan = client.post(
        f"{BASE}/scans", headers=env["operator"], json={"backup_snapshot_id": str(env["snapshot_id"])}
    ).json()
    client.post(f"{AGENT}/{scan['id']}/claim", headers=env["agent"])
    client.post(
        f"{AGENT}/{scan['id']}/result",
        headers=env["agent"],
        json=_result(
            hits=[], files_errors=3, error_samples=["error: can not read x"], missing_disks=[{"archive": "d"}]
        ),
    )
    detail = client.get(f"{BASE}/scans/{scan['id']}", headers=env["operator"]).json()
    assert detail["verdict"] == "incomplete"
    assert detail["error_samples"] == ["error: can not read x"]
    assert detail["volumes"][-1]["reason"] == "mount_failed"


def test_cancel_and_teardown(client, platform_admin_headers, env, db_session):
    _ready(client, platform_admin_headers, env)
    body = {"backup_snapshot_id": str(env["snapshot_id"])}
    queued = client.post(f"{BASE}/scans", headers=env["operator"], json=body).json()
    cancelled = client.post(f"{BASE}/scans/{queued['id']}/cancel", headers=env["operator"]).json()
    assert cancelled["status"] == "cancelled"
    assert client.post(f"{BASE}/scans/{queued['id']}/cancel", headers=env["operator"]).status_code == 409

    scan = client.post(f"{BASE}/scans", headers=env["operator"], json=body).json()
    client.post(f"{AGENT}/{scan['id']}/claim", headers=env["agent"])
    client.post(f"{AGENT}/{scan['id']}/progress", headers=env["agent"], json={"helper_vmid": 4300})
    assert client.post(f"{BASE}/scans/{scan['id']}/cancel", headers=env["operator"]).json()["cancel_requested"]
    assert client.post(f"{AGENT}/{scan['id']}/progress", headers=env["agent"], json={}).json() == {"cancel": True}
    client.post(f"{AGENT}/{scan['id']}/result", headers=env["agent"], json={"status": "cancelled", "cleaned_up": False})
    detail = client.get(f"{BASE}/scans/{scan['id']}", headers=env["operator"]).json()
    assert detail["status"] == "cancelled" and detail["teardown_pending"] is True

    jobs = client.get(AGENT, headers=env["agent"]).json()
    assert [(j["kind"], j["helper_vmid"]) for j in jobs] == [("teardown", 4300)]
    teardown = f"{AGENT}/{scan['id']}/teardown-status"
    client.post(teardown, headers=env["agent"], json={"status": "failed", "error": "VM locked"})
    assert client.get(AGENT, headers=env["agent"]).json() == []  # backoff
    row = db_session.get(YaraScan, uuid.UUID(scan["id"]))
    row.next_teardown_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    assert len(client.get(AGENT, headers=env["agent"]).json()) == 1
    assert client.post(teardown, headers=env["agent"], json={"status": "done"}).status_code == 204
    assert client.get(AGENT, headers=env["agent"]).json() == []


def test_one_scan_at_a_time_and_the_sweep(client, platform_admin_headers, env, db_session):
    _ready(client, platform_admin_headers, env)
    group = db_session.get(BackupGroup, env["group_id"])
    second = BackupSnapshot(backup_group_id=group.id, snapshot_time=datetime(2026, 9, 15, tzinfo=UTC))
    db_session.add(second)
    db_session.commit()
    first = client.post(
        f"{BASE}/scans", headers=env["operator"], json={"backup_snapshot_id": str(env["snapshot_id"])}
    ).json()
    other = client.post(f"{BASE}/scans", headers=env["operator"], json={"backup_snapshot_id": str(second.id)}).json()
    client.post(f"{AGENT}/{first['id']}/claim", headers=env["agent"])
    busy = client.post(f"{AGENT}/{other['id']}/claim", headers=env["agent"])
    assert busy.status_code == 409 and busy.json()["code"] == "busy"

    now = datetime.now(UTC)
    running = db_session.get(YaraScan, uuid.UUID(first["id"]))
    running.helper_vmid = 4400
    running.last_progress_at = now - timedelta(minutes=31)
    queued = db_session.get(YaraScan, uuid.UUID(other["id"]))
    queued.created_at = now - timedelta(days=8)
    db_session.commit()
    changes = dict(yara_scans.sweep(db_session, now=now))
    db_session.commit()
    assert changes == {running.id: "no_progress", queued.id: "not_claimed"}
    assert running.status == "failed" and running.teardown_state == "pending"
    assert queued.status == "failed" and queued.teardown_state is None
    assert client.get("/api/v1/zabbix/yara", headers=platform_admin_headers).json()["failed_scans_24h"] == 2


def test_container_backups_are_refused(client, platform_admin_headers, env, db_session):
    _ready(client, platform_admin_headers, env)
    _, ct_snapshot = _group_and_snapshot(db_session, env["datastore_id"], backup_type="ct", backup_id="200")
    response = client.post(
        f"{BASE}/scans", headers=platform_admin_headers, json={"backup_snapshot_id": str(ct_snapshot)}
    )
    assert response.status_code == 400 and response.json()["code"] == "yara_unsupported_backup_type"


def test_schedule_and_automatic_triggers(client, platform_admin_headers, env, db_session, monkeypatch):
    _ready(client, platform_admin_headers, env)
    now = datetime.now(UTC)
    group = db_session.get(BackupGroup, env["group_id"])
    group.last_synced_at = now
    for snapshot in db_session.query(BackupSnapshot).filter_by(backup_group_id=group.id):
        snapshot.last_synced_at = now
    db_session.commit()

    on = client.put(
        f"{BASE}/workloads/{env['group_id']}/schedule", headers=platform_admin_headers, json={"scheduled": True}
    )
    assert on.status_code == 200 and on.json()["scheduled"] is True
    assert db_session.query(YaraScanWorkload).count() == 1

    # Outside the window (20-06): nothing.
    assert yara_scans.auto_queue(db_session, now=now, local_hour=12) == []
    queued = yara_scans.auto_queue(db_session, now=now, local_hour=22)
    assert [(s.trigger, s.backup_snapshot_id) for s in queued] == [("schedule", env["snapshot_id"])]
    db_session.commit()
    # Once a day, and never twice for the same backup with the same rules.
    assert yara_scans.auto_queue(db_session, now=now, local_hour=23) == []

    # Change anomalies: the first suspicious and the last good backup.
    from tests.test_change_anomalies import _seed

    anomalous = _seed(db_session, env["datastore_id"], backup_id="300")
    queued = yara_scans.auto_queue(db_session, now=datetime.now(UTC), local_hour=12)
    assert sorted(s.trigger for s in queued) == ["anomaly", "anomaly"]
    assert {s.backup_group_id for s in queued} == {anomalous.id}

    off = client.put(
        f"{BASE}/workloads/{env['group_id']}/schedule", headers=platform_admin_headers, json={"scheduled": False}
    )
    assert off.json()["scheduled"] is False
    assert (
        client.put(f"{BASE}/workloads/{env['group_id']}/schedule", headers=env["operator"], json={"scheduled": True})
    ).status_code == 403


def test_window_spans_midnight(db_session):
    settings = yara_rules.get_settings(db_session)
    assert yara_scans.in_window(settings, 22) and yara_scans.in_window(settings, 3)
    assert not yara_scans.in_window(settings, 6) and not yara_scans.in_window(settings, 12)
    settings.window_start_hour, settings.window_end_hour = 1, 5
    assert yara_scans.in_window(settings, 1) and not yara_scans.in_window(settings, 5)
    settings.window_end_hour = 1
    assert yara_scans.in_window(settings, 13)


def test_openapi_describes_every_yara_field(client):
    spec = client.get("/api/openapi.json").json()
    for path, methods in spec["paths"].items():
        if "yara" not in path:
            continue
        for method in methods.values():
            assert method.get("description") or method.get("summary"), path
            for parameter in method.get("parameters", []):
                if parameter["name"] == "authorization" and "lab-agent" not in path:
                    continue  # the shared session/API-token dependency
                assert parameter.get("description"), (path, parameter["name"])
    for name, schema in spec["components"]["schemas"].items():
        if "Yara" not in name:
            continue
        for field, prop in schema.get("properties", {}).items():
            assert prop.get("description"), (name, field)
