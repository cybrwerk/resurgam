"""ADR 0034: change rate per workload -- PBS's manifest upload statistics, how
the Collector reads them, and the figures computed from them."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx

from resurgam_api.collector import sync as collector_sync_module
from resurgam_api.collector.sync import sync_datastore_inventory
from resurgam_api.connectivity import pbs_api
from resurgam_api.connectivity.models import (
    RemoteSnapshot,
    SnapshotListResult,
    SnapshotUploadStats,
    TrustConfig,
)
from resurgam_api.inventory.change_rate import added_bytes, compute_change_rates, is_full_upload
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.pbs import TlsTrustMode
from resurgam_api.models.usage import UsageMeasurement
from tests.test_backup_gaps import (
    _assign,
    _create_customer,
    _create_pbs_instance,
    _import_datastore,
    _sync_job,
    _viewer_headers,
)
from tests.test_collector_sync import _FakeSettings, _make_datastore, _make_pbs_instance

NOW = datetime.now(UTC).replace(microsecond=0)
_TRUST = TrustConfig(trust_mode=TlsTrustMode.CA)
GiB = 1024**3


def _snap(group_id, hours_ago, size=None, compressed=None, count=None, duplicates=0, state="ok"):
    row = BackupSnapshot(
        backup_group_id=group_id,
        snapshot_time=NOW - timedelta(hours=hours_ago),
        size_bytes=64 * GiB,
        upload_stats_state=state,
    )
    if state == "ok":
        row.upload_bytes = size
        row.upload_compressed_bytes = compressed
        row.upload_chunk_count = count
        row.upload_duplicate_chunks = duplicates
    return row


def _group(db_session, datastore_id, backup_id="100", namespace=""):
    group = BackupGroup(
        datastore_id=uuid.UUID(str(datastore_id)),
        backup_type="vm",
        backup_id=backup_id,
        namespace=namespace,
        resolved_name=f"vm-{backup_id}",
    )
    db_session.add(group)
    db_session.flush()
    return group


# --- PBS API -----------------------------------------------------------------------


class _Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


def _call(monkeypatch, status, body):
    seen = {}

    def fake_get(url, **kwargs):
        seen["url"] = url
        seen["params"] = kwargs["params"]
        return _Response(status, body)

    monkeypatch.setattr(httpx, "get", fake_get)
    result = pbs_api.get_snapshot_upload_stats(
        "pbs.example",
        8007,
        _TRUST,
        "t",
        5.0,
        store="main",
        namespace="tenant-a",
        backup_type="vm",
        backup_id="100",
        backup_time=1_795_870_804,
    )
    return result, seen


def test_reads_upload_stats_from_the_manifest(monkeypatch):
    # The shape of a real PBS 4.2 manifest (VM 1204, 2026-11-28 14:00).
    manifest = {
        "backup-type": "vm",
        "files": [],
        "unprotected": {
            "chunk_upload_stats": {"compressed_size": 74537124, "count": 114, "duplicates": 2, "size": 478151446}
        },
    }
    result, seen = _call(monkeypatch, 200, manifest)
    assert result == SnapshotUploadStats(
        state="ok", chunk_count=114, size=478151446, compressed_size=74537124, duplicates=2
    )
    assert seen["url"] == "https://pbs.example:8007/api2/json/admin/datastore/main/download-decoded"
    assert seen["params"] == {
        "backup-type": "vm",
        "backup-id": "100",
        "backup-time": 1_795_870_804,
        "file-name": "index.json.blob",
        "ns": "tenant-a",
    }


def test_manifest_without_stats_or_missing_or_failing(monkeypatch):
    assert _call(monkeypatch, 200, {"unprotected": {}})[0].state == "absent"
    assert _call(monkeypatch, 200, {"unprotected": {"chunk_upload_stats": {"count": "x"}}})[0].state == "absent"
    assert _call(monkeypatch, 404, {"errors": "not found"})[0].state == "unavailable"
    assert _call(monkeypatch, 400, {"errors": "no manifest"})[0].state == "unavailable"
    # Anything else is passing: try again next pass.
    assert _call(monkeypatch, 500, {"errors": "boom"})[0].state is None
    assert _call(monkeypatch, 403, {"errors": "no permission"})[0].state is None


# --- Collector ---------------------------------------------------------------------


def _remote(backup_id, *hours_ago):
    return [
        RemoteSnapshot(backup_type="vm", backup_id=backup_id, backup_time=int((NOW - timedelta(hours=h)).timestamp()))
        for h in hours_ago
    ]


def _sync(db_session, monkeypatch, datastore, remote, stats_for, settings=None):
    calls = []

    def fake_stats(*args, **kwargs):
        calls.append(kwargs["backup_time"])
        return stats_for(kwargs["backup_time"])

    monkeypatch.setattr(
        collector_sync_module, "list_snapshots", lambda *a, **k: SnapshotListResult(reachable=True, snapshots=remote)
    )
    monkeypatch.setattr(collector_sync_module, "get_snapshot_upload_stats", fake_stats)
    result = sync_datastore_inventory(db_session, settings or _FakeSettings(), datastore)
    return result, calls


def _ok(size):
    return SnapshotUploadStats(state="ok", chunk_count=10, size=size, compressed_size=size // 4, duplicates=1)


def test_collector_stores_upload_stats_newest_first_within_the_limit(db_session, monkeypatch):
    datastore = _make_datastore(db_session, _make_pbs_instance(db_session))

    class Limited(_FakeSettings):
        change_rate_manifest_reads_per_pass = 2

    remote = _remote("100", 72, 48, 24)
    result, calls = _sync(db_session, monkeypatch, datastore, remote, lambda t: _ok(1000), Limited())
    assert result.upload_stats_read == 2
    assert calls == sorted(calls, reverse=True)
    rows = {s.snapshot_time: s for s in db_session.query(BackupSnapshot).all()}
    newest = rows[NOW - timedelta(hours=24)]
    assert (newest.upload_stats_state, newest.upload_bytes, newest.upload_compressed_bytes) == ("ok", 1000, 250)
    assert rows[NOW - timedelta(hours=72)].upload_stats_state is None

    # The next pass reads the rest and never re-reads a manifest.
    result, calls = _sync(db_session, monkeypatch, datastore, remote, lambda t: _ok(1000), Limited())
    assert result.upload_stats_read == 1
    assert calls == [int((NOW - timedelta(hours=72)).timestamp())]


def test_collector_retries_passing_errors_and_running_backups(db_session, monkeypatch):
    datastore = _make_datastore(db_session, _make_pbs_instance(db_session))
    remote = _remote("100", 50, 2)
    recent = int((NOW - timedelta(hours=2)).timestamp())

    def stats(t):
        # The recent one has no manifest yet (still running); the old one fails.
        return SnapshotUploadStats(state="unavailable") if t == recent else SnapshotUploadStats(state=None)

    _sync(db_session, monkeypatch, datastore, remote, stats)
    assert {s.upload_stats_state for s in db_session.query(BackupSnapshot).all()} == {None}

    # A day-old snapshot PBS can't return a manifest for is given up on.
    _sync(db_session, monkeypatch, datastore, remote, lambda t: SnapshotUploadStats(state="unavailable"))
    states = {s.snapshot_time: s.upload_stats_state for s in db_session.query(BackupSnapshot).all()}
    assert states[NOW - timedelta(hours=50)] == "unavailable"
    assert states[NOW - timedelta(hours=2)] is None


def test_collector_stops_after_three_failures(db_session, monkeypatch):
    datastore = _make_datastore(db_session, _make_pbs_instance(db_session))
    _, calls = _sync(
        db_session, monkeypatch, datastore, _remote("100", 1, 2, 3, 4, 5), lambda t: SnapshotUploadStats(state=None)
    )
    assert len(calls) == 3


def test_pruned_snapshots_are_marked_without_a_call(db_session, monkeypatch):
    datastore = _make_datastore(db_session, _make_pbs_instance(db_session))
    unreachable = lambda t: SnapshotUploadStats(state=None)
    _sync(db_session, monkeypatch, datastore, _remote("100", 96, 72, 48, 24) + _remote("200", 30), unreachable)

    # PBS pruned the oldest one and one in the middle; group "200" is missing
    # from this listing altogether (maybe PBS didn't answer for its namespace)
    # and is left alone.
    _, calls = _sync(db_session, monkeypatch, datastore, _remote("100", 96, 72, 48, 24), unreachable)
    _, calls = _sync(db_session, monkeypatch, datastore, _remote("100", 72, 24), unreachable)
    assert int((NOW - timedelta(hours=96)).timestamp()) not in calls
    states = {s.snapshot_time: s.upload_stats_state for s in db_session.query(BackupSnapshot).all()}
    assert states[NOW - timedelta(hours=96)] == "unavailable"
    assert states[NOW - timedelta(hours=48)] == "unavailable"
    assert states[NOW - timedelta(hours=72)] is None
    assert states[NOW - timedelta(hours=30)] is None


# --- Figures -----------------------------------------------------------------------


def test_added_bytes_leave_out_the_duplicate_share():
    row = BackupSnapshot(
        upload_stats_state="ok", upload_compressed_bytes=1000, upload_chunk_count=10, upload_duplicate_chunks=4
    )
    assert added_bytes(row) == 600
    row.upload_chunk_count = 0
    assert added_bytes(row) == 0
    assert added_bytes(BackupSnapshot(upload_stats_state="absent")) is None


def test_full_upload_detection():
    def snap(count, duplicates):
        return BackupSnapshot(upload_chunk_count=count, upload_duplicate_chunks=duplicates)

    assert is_full_upload(snap(100, 60))
    assert not is_full_upload(snap(100, 10))
    # Stopped VMs upload a few zero chunks that are always duplicates.
    assert not is_full_upload(snap(3, 3))


def test_change_rate_per_day_with_oldest_and_full_upload_left_out(db_session):
    datastore = _make_datastore(db_session, _make_pbs_instance(db_session))
    group = _group(db_session, datastore.id)
    db_session.add_all(
        [
            # Oldest known: maybe the first backup, not a change.
            _snap(group.id, 24 * 9, size=40 * GiB, compressed=20 * GiB, count=10_000),
            _snap(group.id, 24 * 3, size=2 * GiB, compressed=1 * GiB, count=500, duplicates=0),
            # Bitmap lost and no usable previous index: everything re-uploaded, mostly duplicates.
            _snap(group.id, 24 * 2, size=30 * GiB, compressed=10 * GiB, count=8000, duplicates=7600),
            _snap(group.id, 12, size=1 * GiB, compressed=400_000_000, count=256, duplicates=0),
            _snap(group.id, 6, state="absent"),
        ]
    )
    db_session.commit()

    rate = compute_change_rates(db_session, [group], NOW, days=7)[group.id]
    assert rate.snapshots_in_window == 4
    assert rate.snapshots_with_figures == 3
    assert rate.changed_bytes_total == 3 * GiB
    full = 10 * GiB * 400 // 8000
    assert rate.added_bytes_total == 1 * GiB + full + 400_000_000
    assert rate.added_bytes_24h == 400_000_000
    reasons = [s.not_counted_reason for s in rate.snapshots]
    assert reasons == [None, "full_upload", None, None]
    assert len(rate.days) == 7
    assert sum(d.changed_bytes for d in rate.days) == 3 * GiB
    assert sum(d.not_counted for d in rate.days) == 1

    # Usual interval: the lower median of the gaps 144 h, 24 h, 36 h, 6 h = 24 h.
    # Per day over the time the uploads cover, not over calendar days: the
    # oldest backup covers nothing, the others 24 h each (the first gap of
    # 144 h is capped at the usual interval).
    assert rate.backup_interval == timedelta(hours=24)
    assert [s.covers for s in rate.snapshots] == [timedelta(hours=24)] * 3 + [timedelta(hours=6)]
    assert rate.changed_bytes_per_day_30d == round(3 * GiB / 2)
    assert rate.added_bytes_per_day_30d == round((1 * GiB + full + 400_000_000) / 3)
    assert rate.changed_bytes_per_day_7d == rate.changed_bytes_per_day_30d


def test_pruned_history_does_not_dilute_the_daily_rate(db_session):
    """Prune keeps only some older backups; each kept one still holds one
    day's change. The rows of pruned backups (no figures) tell RESURGAM what
    each upload covers."""
    datastore = _make_datastore(db_session, _make_pbs_instance(db_session))
    group = _group(db_session, datastore.id)
    for day in range(30, 0, -1):
        kept = day <= 7 or day % 7 == 0
        if kept:
            db_session.add(_snap(group.id, 24 * day - 1, size=1 * GiB, compressed=GiB // 2, count=256))
        else:
            db_session.add(_snap(group.id, 24 * day - 1, state="unavailable"))
    db_session.commit()
    rate = compute_change_rates(db_session, [group], NOW, days=30)[group.id]
    assert rate.changed_bytes_per_day_30d == 1 * GiB
    assert rate.changed_bytes_per_day_7d == 1 * GiB
    # Without the pruned rows, the gap to a weekly backup is capped at the
    # usual interval, so the rate still holds.
    db_session.query(BackupSnapshot).filter_by(upload_stats_state="unavailable").delete()
    db_session.commit()
    rate = compute_change_rates(db_session, [group], NOW, days=30)[group.id]
    assert rate.changed_bytes_per_day_30d == 1 * GiB


def test_group_without_figures_has_no_averages(db_session):
    datastore = _make_datastore(db_session, _make_pbs_instance(db_session))
    group = _group(db_session, datastore.id)
    db_session.add(_snap(group.id, 5, state=None))
    db_session.commit()
    rate = compute_change_rates(db_session, [group], NOW, days=30)[group.id]
    assert rate.changed_bytes_per_day_30d is None
    assert rate.snapshots_in_window == 1
    assert rate.snapshots_with_figures == 0


# --- API ---------------------------------------------------------------------------


def _seed(db_session, datastore_id, backup_id, hours_and_sizes, namespace=""):
    group = _group(db_session, datastore_id, backup_id, namespace)
    db_session.add(_snap(group.id, 24 * 20, size=50 * GiB, compressed=25 * GiB, count=12_000))
    for hours, size in hours_and_sizes:
        db_session.add(_snap(group.id, hours, size=size, compressed=size // 2, count=100))
    db_session.commit()
    return group.id


def test_group_change_rate_endpoint_and_tenant_scope(
    client, platform_admin_headers, db_session, test_settings, monkeypatch
):
    a = _create_pbs_instance(client, platform_admin_headers, "Site A", "pbs-a.example")
    store = _import_datastore(client, platform_admin_headers, a, monkeypatch, "main")
    acme = _create_customer(db_session, "acme")
    other = _create_customer(db_session, "other")
    _assign(db_session, store, acme)
    group_id = _seed(db_session, store, "101", [(30, 2 * GiB), (6, 1 * GiB)])

    response = client.get(f"/api/v1/backup-groups/{group_id}/change-rate?days=7", headers=platform_admin_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["workload_label"] == "vm-101 (101)"
    assert body["is_copy"] is False
    assert len(body["daily"]) == 7
    assert body["summary"]["changed_bytes_total"] == 3 * GiB
    # Gaps 450 h and 24 h: usually every 24 h, so 3 GiB over two days.
    assert body["summary"]["backup_interval_hours"] == 24.0
    assert body["summary"]["changed_bytes_per_day_7d"] == round(1.5 * GiB)
    assert [s["covers_hours"] for s in body["snapshots"]] == [24.0, 24.0]
    assert body["summary"]["added_bytes_24h"] == GiB // 2
    assert [s["not_counted_reason"] for s in body["snapshots"]] == [None, None]

    assert (
        client.get(
            f"/api/v1/backup-groups/{group_id}/change-rate", headers=_viewer_headers(db_session, test_settings, acme)
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/v1/backup-groups/{group_id}/change-rate", headers=_viewer_headers(db_session, test_settings, other)
        ).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/backup-groups/{uuid.uuid4()}/change-rate", headers=platform_admin_headers).status_code
        == 404
    )


def test_datastore_change_rate_ranks_workloads_and_leaves_copies_out(
    client, platform_admin_headers, db_session, monkeypatch
):
    a = _create_pbs_instance(client, platform_admin_headers, "Site A", "pbs-a.example")
    main = _import_datastore(client, platform_admin_headers, a, monkeypatch, "store-main")
    second = _import_datastore(client, platform_admin_headers, a, monkeypatch, "store-second")
    # A local sync job copies store-main into store-second.
    _sync_job(db_session, a, "local", "store-second", "store-main")
    _seed(db_session, main, "101", [(5, 1 * GiB)])
    big = _seed(db_session, main, "102", [(5, 4 * GiB)])
    copy = _seed(db_session, second, "102", [(5, 4 * GiB)])
    db_session.add(_snap(big, 1, state=None))
    db_session.commit()

    body = client.get(f"/api/v1/datastores/{main}/change-rate?limit=1", headers=platform_admin_headers).json()
    assert body["workloads"] == 2
    assert body["workloads_with_figures"] == 2
    assert body["changed_bytes_per_day_30d"] == sum(
        w["summary"]["changed_bytes_per_day_30d"] for w in body["top"]
    ) + round(1 * GiB / (475 / 24))
    assert body["added_bytes_24h"] == 5 * GiB // 2
    assert body["snapshots_pending"] == 1
    assert [w["backup_group_id"] for w in body["top"]] == [str(big)]

    body = client.get(f"/api/v1/datastores/{second}/change-rate", headers=platform_admin_headers).json()
    assert body["top"][0]["backup_group_id"] == str(copy)
    assert body["top"][0]["is_copy"] is True
    # The copy carries the source's figures: not counted again.
    assert body["changed_bytes_per_day_30d"] == 0


def test_billing_and_zabbix_carry_the_change_rate(client, platform_admin_headers, db_session, monkeypatch):
    a = _create_pbs_instance(client, platform_admin_headers, "Site A", "pbs-a.example")
    store = _import_datastore(client, platform_admin_headers, a, monkeypatch, "main")
    customer = _create_customer(db_session, "acme")
    _assign(db_session, store, customer)

    body = client.get(f"/api/v1/billing/customers/{customer}", headers=platform_admin_headers).json()
    assert body["change_changed_bytes_per_day_30d"] is None

    _seed(db_session, store, "101", [(48, 2 * GiB), (5, 1 * GiB)])
    _seed(db_session, store, "102", [(5, 3 * GiB)])
    body = client.get(f"/api/v1/billing/customers/{customer}", headers=platform_admin_headers).json()
    # vm/101: gaps 432 h and 43 h, usually 43 h, 3 GiB over 86 h. vm/102: one
    # gap of 475 h, 3 GiB over that.
    assert body["change_changed_bytes_per_day_30d"] == round(3 * GiB * 24 / 86) + round(3 * GiB * 24 / 475)
    assert body["change_added_bytes_per_day_30d"] > 0
    csv = client.get("/api/v1/billing/customers/export", headers=platform_admin_headers).text
    assert "change_changed_bytes_per_day_30d" in csv.splitlines()[0]

    db_session.add(
        UsageMeasurement(
            datastore_id=uuid.UUID(store),
            captured_at=NOW,
            used_bytes=1,
            available_bytes=1,
            total_bytes=2,
            logical_bytes=1,
        )
    )
    db_session.commit()
    values = client.get("/api/v1/zabbix/datastores/usage", headers=platform_admin_headers).json()["datastores"]
    value = next(v for v in values if v["datastore_id"] == store)
    assert value["change_added_bytes_24h"] == 2 * GiB
    assert value["change_top_workload_added_bytes_24h"] == 3 * GiB // 2
    assert value["change_top_workload"] == "vm-102 (102)"
