"""ADR 0035: change anomaly detection -- backups that changed far more than
usual and/or stopped compressing."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import DBAPIError

from resurgam_api.inventory.change_anomaly import Thresholds, check_backups
from resurgam_api.inventory.change_rate import SnapshotChange
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.change_anomaly import ChangeAnomalyAcceptance
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from tests.test_backup_gaps import (
    _assign,
    _create_customer,
    _create_pbs_instance,
    _import_datastore,
    _viewer_headers,
)

NOW = datetime.now(UTC).replace(microsecond=0)
GiB = 1024**3
LIMITS = Thresholds(factor=5.0, min_changed_bytes=GiB)


def _change(days_ago, changed, ratio=0.4, covers_hours=24, reason=None):
    return SnapshotChange(
        snapshot_time=NOW - timedelta(days=days_ago),
        has_figures=True,
        changed_bytes=changed,
        added_bytes=round(changed * ratio),
        compressed_bytes=round(changed * ratio),
        not_counted_reason=reason,
        covers=timedelta(hours=covers_hours),
    )


def _history(days=10, changed=GiB, ratio=0.4):
    return [_change(d, changed, ratio) for d in range(days, 0, -1)]


# --- the check itself ----------------------------------------------------------------


def test_volume_and_incompressible_signals():
    both = check_backups(_history() + [_change(0, 8 * GiB, ratio=0.97)], NOW, LIMITS)
    assert [(b.signals, b.severity, b.factor) for b in both] == [(["volume", "incompressible"], "critical", 8.0)]
    assert both[0].baseline_bytes_per_day == GiB
    assert both[0].baseline_compression_ratio == 0.4

    volume = check_backups(_history() + [_change(0, 8 * GiB, ratio=0.4)], NOW, LIMITS)
    assert [(b.signals, b.severity) for b in volume] == [(["volume"], "warning")]

    # 1.5x the usual: no volume signal, but encrypted-looking data.
    incompressible = check_backups(_history() + [_change(0, int(1.5 * GiB), ratio=0.95)], NOW, LIMITS)
    assert [b.signals for b in incompressible] == [["incompressible"]]


def test_no_verdict_without_enough_history_or_below_the_minimum():
    # Only 3 backups before it.
    assert check_backups(_history(days=3) + [_change(0, 8 * GiB, 0.97)], NOW, LIMITS) == []
    # Huge factor, but under 1 GiB changed.
    small = _history(changed=10 * 1024**2)
    assert check_backups(small + [_change(0, 500 * 1024**2, 0.97)], NOW, LIMITS) == []
    # Already incompressible data (media, encrypted volumes): no incompressible signal.
    media = _history(ratio=0.98)
    assert check_backups(media + [_change(0, int(1.5 * GiB), 0.99)], NOW, LIMITS) == []


def test_rate_is_per_covered_day_and_uncounted_backups_are_skipped():
    # Every 2 hours, 100 MiB each = 1.2 GiB/day; a 2-hour backup of 600 MiB is 7.2 GiB/day.
    two_hourly = [_change(d / 12, 100 * 1024**2, covers_hours=2) for d in range(60, 0, -1)]
    assert check_backups(two_hourly + [_change(0, 600 * 1024**2, covers_hours=2)], NOW, LIMITS) == []
    found = check_backups(two_hourly + [_change(0, 1200 * 1024**2, covers_hours=2)], NOW, LIMITS)
    assert found and found[0].factor == 12.0
    # A full upload is not a change and never suspicious.
    assert check_backups(_history() + [_change(0, 40 * GiB, 0.97, reason="full_upload")], NOW, LIMITS) == []


def test_weekly_backups_use_the_last_four():
    weekly = [_change(7 * w, 7 * GiB, covers_hours=7 * 24) for w in range(6, 0, -1)]
    # Only 2 backups in the 14 days before, but the last 4 within 60 days count.
    found = check_backups(weekly + [_change(0, 40 * GiB, 0.97, covers_hours=7 * 24)], NOW, LIMITS)
    assert [b.severity for b in found] == ["critical"]
    assert found[0].baseline_bytes_per_day == GiB
    # Fewer than 4 within 60 days: no verdict.
    sparse = [_change(d, 7 * GiB, covers_hours=7 * 24) for d in (70, 50, 30, 10)]
    assert check_backups(sparse + [_change(0, 40 * GiB, 0.97, covers_hours=7 * 24)], NOW, LIMITS) == []


def test_a_guest_that_never_changes():
    still = _history(changed=0)
    found = check_backups(still + [_change(0, 2 * GiB)], NOW, LIMITS)
    assert found[0].signals == ["volume"]
    assert found[0].factor is None


def test_only_the_alarm_window_is_reported():
    old = _history(days=40)
    old[-30] = _change(10 + 20, 9 * GiB, 0.97)  # 30 days ago
    assert check_backups(old, NOW, LIMITS) == []


# --- API ---------------------------------------------------------------------------


def _seed(db_session, datastore_id, backup_id="101", suspicious=((0, 8 * GiB, 0.97),), days=10):
    group = BackupGroup(
        datastore_id=uuid.UUID(str(datastore_id)),
        backup_type="vm",
        backup_id=backup_id,
        namespace="",
        resolved_name=f"vm-{backup_id}",
        last_synced_at=NOW,
    )
    db_session.add(group)
    db_session.flush()

    def snap(days_ago, changed, ratio, **extra):
        row = BackupSnapshot(
            backup_group_id=group.id,
            snapshot_time=NOW - timedelta(days=days_ago, hours=1),
            upload_stats_state="ok",
            upload_bytes=changed,
            upload_compressed_bytes=round(changed * ratio),
            upload_chunk_count=max(1, changed // (4 * 1024**2)),
            upload_duplicate_chunks=0,
            last_synced_at=NOW,
        )
        row.__dict__.update(extra)
        db_session.add(row)

    # The oldest known backup (not counted), then the usual days.
    snap(days + 1, 30 * GiB, 0.4)
    taken = {days_ago for days_ago, _, _ in suspicious}
    for d in range(days, 0, -1):
        if d not in taken:
            snap(d, GiB, 0.4)
    for days_ago, changed, ratio in suspicious:
        snap(days_ago, changed, ratio)
    db_session.commit()
    return group


def test_anomalies_alarms_and_acceptance(client, platform_admin_headers, db_session, test_settings, monkeypatch):
    a = _create_pbs_instance(client, platform_admin_headers, "Site A", "pbs-a.example")
    store = _import_datastore(client, platform_admin_headers, a, monkeypatch, "main")
    acme = _create_customer(db_session, "acme")
    other = _create_customer(db_session, "other")
    _assign(db_session, store, acme)
    group = _seed(db_session, store)
    _seed(db_session, store, "102", suspicious=())

    body = client.get("/api/v1/change-anomalies", headers=platform_admin_headers).json()
    assert body["thresholds"] == {"factor": 5.0, "min_changed_bytes": GiB}
    assert len(body["anomalies"]) == 1
    anomaly = body["anomalies"][0]
    assert anomaly["workload_label"] == "vm-101 (101)"
    assert anomaly["severity"] == "critical"
    assert anomaly["customer_name"] == "Acme"
    assert anomaly["open_count"] == 1
    newest = anomaly["backups"][0]
    assert newest["signals"] == ["volume", "incompressible"]
    # The backup the day before is the suggested restore point.
    good = datetime.fromisoformat(anomaly["last_good_snapshot_time"])
    assert good == NOW - timedelta(days=1, hours=1)

    alarms = client.get("/api/v1/alarms", headers=platform_admin_headers).json()
    mine = [x for x in alarms if x["type"].startswith("change_anomaly")]
    assert [(x["type"], x["severity"], x["entity_id"]) for x in mine] == [
        ("change_anomaly_critical", "critical", str(group.id))
    ]
    assert "Possible ransomware" in mine[0]["message"]

    # Tenant scope.
    assert (
        len(
            client.get("/api/v1/change-anomalies", headers=_viewer_headers(db_session, test_settings, acme)).json()[
                "anomalies"
            ]
        )
        == 1
    )
    other_headers = _viewer_headers(db_session, test_settings, other)
    assert client.get("/api/v1/change-anomalies", headers=other_headers).json()["anomalies"] == []

    # The change-rate view marks the backup.
    rate = client.get(f"/api/v1/backup-groups/{group.id}/change-rate?days=7", headers=platform_admin_headers).json()
    assert [s["anomaly"] for s in rate["snapshots"]][-1] == "critical"

    zabbix = client.get("/api/v1/zabbix/change-anomalies", headers=platform_admin_headers).json()
    assert zabbix == {"suspicious_workloads": 1, "critical_workloads": 1}

    # Accepting: platform admins only, a reason, a real suspicious backup.
    request = {
        "backup_group_id": str(group.id),
        "snapshot_time": newest["snapshot_time"],
        "reason": "Windows feature update",
    }
    assert client.post("/api/v1/change-anomalies/acceptances", json=request, headers=other_headers).status_code == 403
    short = {**request, "reason": "  upgrade  "}
    assert (
        client.post("/api/v1/change-anomalies/acceptances", json=short, headers=platform_admin_headers).status_code
        == 422
    )
    wrong = {**request, "snapshot_time": (NOW - timedelta(days=3)).isoformat()}
    assert (
        client.post("/api/v1/change-anomalies/acceptances", json=wrong, headers=platform_admin_headers).status_code
        == 404
    )
    response = client.post("/api/v1/change-anomalies/acceptances", json=request, headers=platform_admin_headers)
    assert response.status_code == 201
    accepted = response.json()
    assert accepted["severity"] is None
    assert accepted["backups"][0]["acceptance"]["reason"] == "Windows feature update"
    assert (
        client.post("/api/v1/change-anomalies/acceptances", json=request, headers=platform_admin_headers).status_code
        == 409
    )

    event = db_session.query(AuditEvent).filter_by(action="change_anomaly_accepted").one()
    assert event.detail["reason"] == "Windows feature update"
    assert not [
        x
        for x in client.get("/api/v1/alarms", headers=platform_admin_headers).json()
        if x["type"].startswith("change_anomaly")
    ]
    assert (
        client.get("/api/v1/zabbix/change-anomalies", headers=platform_admin_headers).json()["suspicious_workloads"]
        == 0
    )
    # Still listed, as accepted.
    listed = client.get("/api/v1/change-anomalies", headers=platform_admin_headers).json()["anomalies"]
    assert listed[0]["severity"] is None and listed[0]["open_count"] == 0

    # Append-only.
    row = db_session.query(ChangeAnomalyAcceptance).one()
    row.reason = "changed"
    with pytest.raises(DBAPIError):
        db_session.commit()
    db_session.rollback()


def test_last_good_skips_pruned_backups(client, platform_admin_headers, db_session, monkeypatch):
    a = _create_pbs_instance(client, platform_admin_headers, "Site A", "pbs-a.example")
    store = _import_datastore(client, platform_admin_headers, a, monkeypatch, "main")
    group = _seed(db_session, store, suspicious=((1, 8 * GiB, 0.97), (0, 8 * GiB, 0.97)))
    # The backup two days ago was pruned since: PBS didn't list it at the last sync.
    pruned = (
        db_session.query(BackupSnapshot)
        .filter_by(backup_group_id=group.id, snapshot_time=NOW - timedelta(days=2, hours=1))
        .one()
    )
    pruned.last_synced_at = NOW - timedelta(hours=6)
    db_session.commit()

    anomaly = client.get("/api/v1/change-anomalies", headers=platform_admin_headers).json()["anomalies"][0]
    assert anomaly["open_count"] == 2
    assert datetime.fromisoformat(anomaly["first_open_at"]) == NOW - timedelta(days=1, hours=1)
    assert datetime.fromisoformat(anomaly["last_good_snapshot_time"]) == NOW - timedelta(days=3, hours=1)


def test_thresholds(client, platform_admin_headers, db_session, monkeypatch):
    a = _create_pbs_instance(client, platform_admin_headers, "Site A", "pbs-a.example")
    store = _import_datastore(client, platform_admin_headers, a, monkeypatch, "main")
    _seed(db_session, store, suspicious=((0, 4 * GiB, 0.4),))
    assert client.get("/api/v1/change-anomalies", headers=platform_admin_headers).json()["anomalies"] == []

    assert (
        client.put(
            "/api/v1/change-anomalies/thresholds",
            json={"factor": 1.0, "min_changed_bytes": GiB},
            headers=platform_admin_headers,
        ).status_code
        == 422
    )
    response = client.put(
        "/api/v1/change-anomalies/thresholds",
        json={"factor": 3.0, "min_changed_bytes": 2 * GiB},
        headers=platform_admin_headers,
    )
    assert response.status_code == 200
    body = client.get("/api/v1/change-anomalies", headers=platform_admin_headers).json()
    assert body["thresholds"] == {"factor": 3.0, "min_changed_bytes": 2 * GiB}
    assert body["anomalies"][0]["backups"][0]["factor"] == 4.0
    event = db_session.query(AuditEvent).filter_by(action="change_anomaly_thresholds_updated").one()
    assert event.detail["before"] == {"factor": 5.0, "min_changed_bytes": GiB}
