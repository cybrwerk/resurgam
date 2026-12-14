"""Snapshot-level removal detection (ADR 0040)."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.exc import DBAPIError

from resurgam_api.collector import sync as collector_sync_module
from resurgam_api.collector.sync import sync_datastore_inventory
from resurgam_api.connectivity.models import (
    PbsPruneJob,
    PbsPruneJobListResult,
    RemoteSnapshot,
    SnapshotListResult,
)
from resurgam_api.inventory.snapshot_removal import PruneCandidate, job_covers, prune_removes
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.inventory import BackupGroup, BackupSnapshot
from resurgam_api.models.snapshot_removal import SnapshotRemovalAcceptance
from resurgam_api.models.sync import SyncJob
from tests.test_backup_gaps import (
    _assign,
    _create_customer,
    _create_pbs_instance,
    _import_datastore,
    _viewer_headers,
)
from tests.test_collector_sync import _FakeSettings, _make_datastore, _make_pbs_instance

UTC_ZONE = ZoneInfo("UTC")
DAY = 86_400
T0 = 1_765_000_000  # 2025-12-06, a fixed base for backup times


def _t(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, tz=UTC)


# --- PBS prune, replayed ---------------------------------------------------------------


def _job(**keep) -> PbsPruneJob:
    return PbsPruneJob(id="j", store="store1", **keep)


def test_keep_last_removes_everything_older():
    candidates = [PruneCandidate(_t(T0 + i * DAY)) for i in range(5)]
    assert prune_removes(candidates, _job(keep_last=2), UTC_ZONE) == {_t(T0), _t(T0 + DAY), _t(T0 + 2 * DAY)}


def test_rules_run_in_order_and_skip_buckets_already_kept():
    """PBS's mark_selections: keep-last keeps the newest; keep-daily then skips
    that day's bucket and keeps the next two days -- the second backup of the
    newest day goes, without using up one of the two daily slots."""
    day3_late, day3_early = _t(T0 + 2 * DAY + 3600), _t(T0 + 2 * DAY)
    day2, day1, day0 = _t(T0 + DAY), _t(T0), _t(T0 - DAY)
    candidates = [PruneCandidate(t) for t in (day3_late, day3_early, day2, day1, day0)]
    assert prune_removes(candidates, _job(keep_last=1, keep_daily=2), UTC_ZONE) == {day3_early, day0}


def test_protected_backups_always_stay_and_no_keep_option_keeps_all():
    candidates = [PruneCandidate(_t(T0 + i * DAY), protected=(i == 0)) for i in range(4)]
    assert prune_removes(candidates, _job(keep_last=1), UTC_ZONE) == {_t(T0 + DAY), _t(T0 + 2 * DAY)}
    assert prune_removes(candidates, _job(), UTC_ZONE) == set()
    assert prune_removes(candidates, _job(keep_last=0), UTC_ZONE) == set()


def test_daily_buckets_use_the_pbs_server_time_zone():
    # 23:30 and 00:30 UTC: two UTC days, one day in Zurich (UTC+1).
    late, early = _t(T0 - T0 % DAY + 1800), _t(T0 - T0 % DAY - 1800)
    candidates = [PruneCandidate(late), PruneCandidate(early)]
    assert prune_removes(candidates, _job(keep_daily=5), UTC_ZONE) == set()
    assert prune_removes(candidates, _job(keep_daily=5), ZoneInfo("Europe/Zurich")) == {early}


def test_job_coverage_by_store_namespace_and_depth():
    assert job_covers(PbsPruneJob(id="a", store="s"), "s", "")
    assert job_covers(PbsPruneJob(id="a", store="s"), "s", "t/a")
    assert not job_covers(PbsPruneJob(id="a", store="other"), "s", "")
    assert not job_covers(PbsPruneJob(id="a", store="s", disable=True), "s", "")
    assert job_covers(PbsPruneJob(id="a", store="s", ns="t"), "s", "t/a")
    assert not job_covers(PbsPruneJob(id="a", store="s", ns="t"), "s", "tx")
    assert not job_covers(PbsPruneJob(id="a", store="s", ns="t"), "s", "")
    assert job_covers(PbsPruneJob(id="a", store="s", ns="t", max_depth=0), "s", "t")
    assert not job_covers(PbsPruneJob(id="a", store="s", ns="t", max_depth=0), "s", "t/a")
    assert job_covers(PbsPruneJob(id="a", store="s", ns="t", max_depth=1), "s", "t/a")


# --- Detection in the Collector pass -----------------------------------------------------


def _snap(offset_days: float, backup_id="100", size=1024, protected=False, namespace="") -> RemoteSnapshot:
    return RemoteSnapshot(
        backup_type="vm",
        backup_id=backup_id,
        backup_time=T0 + int(offset_days * DAY),
        namespace=namespace,
        verify_state="ok",
        size=size,
        protected=protected,
    )


class _Pbs:
    """Two Collector passes against a changing snapshot listing."""

    def __init__(self, db_session, monkeypatch):
        self.db = db_session
        self.monkeypatch = monkeypatch
        self.instance = _make_pbs_instance(db_session)
        self.datastore = _make_datastore(db_session, self.instance)

    def prune_jobs(self, *jobs):
        result = PbsPruneJobListResult(reachable=True, jobs=list(jobs))
        self.monkeypatch.setattr(collector_sync_module, "list_prune_jobs", lambda *a, **k: result)

    def sync(self, snaps, complete=True):
        listing = SnapshotListResult(reachable=True, snapshots=list(snaps), complete=complete)
        self.monkeypatch.setattr(collector_sync_module, "list_snapshots", lambda *a, **kw: listing)
        return sync_datastore_inventory(self.db, _FakeSettings(), self.datastore)

    def kinds(self) -> dict[datetime, str | None]:
        rows = (
            self.db.query(BackupSnapshot)
            .join(BackupGroup, BackupGroup.id == BackupSnapshot.backup_group_id)
            .filter(BackupGroup.datastore_id == self.datastore.id)
            .all()
        )
        return {r.snapshot_time: r.removal_kind for r in rows}


def test_pruning_old_backups_without_a_prune_job_is_no_policy(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    snaps = [_snap(0), _snap(1), _snap(2)]
    pbs.sync(snaps)
    result = pbs.sync(snaps[1:])
    assert result.snapshots_removed == 1
    assert result.suspicious_snapshot_removals == 0
    kinds = pbs.kinds()
    assert kinds[_t(T0)] == "no_policy"
    assert kinds[_t(T0 + DAY)] is None
    removed = db_session.query(BackupSnapshot).filter_by(snapshot_time=_t(T0)).one()
    assert removed.removed_from_pbs_at is not None


def test_deleting_the_newest_backup_is_critical(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    snaps = [_snap(0), _snap(1), _snap(2)]
    pbs.sync(snaps)
    result = pbs.sync(snaps[:2])
    assert result.suspicious_snapshot_removals == 1
    assert pbs.kinds()[_t(T0 + 2 * DAY)] == "newest"


def test_deleting_a_protected_backup_is_critical(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    pbs.sync([_snap(0, protected=True), _snap(1), _snap(2)])
    pbs.sync([_snap(1), _snap(2)])
    assert pbs.kinds()[_t(T0)] == "protected"
    assert db_session.query(BackupSnapshot).filter_by(snapshot_time=_t(T0)).one().protected is True


def test_prune_job_explains_or_contradicts_a_removal(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    snaps = [_snap(i) for i in range(4)]
    pbs.sync(snaps)
    pbs.prune_jobs(PbsPruneJob(id="daily", store="store1", keep_last=2))
    pbs.sync(snaps[1:])  # keep-last 2 removes days 0 and 1: day 0 explained
    assert pbs.kinds()[_t(T0)] == "retention"

    pbs.prune_jobs(PbsPruneJob(id="daily", store="store1", keep_last=10))
    pbs.sync(snaps[2:])  # keep-last 10 keeps day 1: deleted against retention
    assert pbs.kinds()[_t(T0 + DAY)] == "against_retention"


def test_a_prune_job_for_another_namespace_does_not_explain_it(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    pbs.prune_jobs(PbsPruneJob(id="other", store="store1", ns="tenant-b", keep_last=1))
    snaps = [_snap(i, namespace="tenant-a") for i in range(4)]
    pbs.sync(snaps)
    pbs.sync(snaps[1:])
    assert pbs.kinds()[_t(T0)] == "no_policy"


def test_many_backups_at_once_without_a_prune_job_is_bulk(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    snaps = [_snap(i) for i in range(6)]
    pbs.sync(snaps)
    result = pbs.sync(snaps[3:])
    assert result.suspicious_snapshot_removals == 3
    assert [pbs.kinds()[_t(T0 + i * DAY)] for i in range(6)] == ["bulk", "bulk", "bulk", None, None, None]


def test_whole_workload_deleted_and_incomplete_backups(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    pbs.sync([_snap(0, "100"), _snap(1, "100"), _snap(0, "200"), _snap(1, "200", size=None)])
    pbs.sync([_snap(0, "200")])
    kinds = {
        (r.backup_group_id, r.snapshot_time): r.removal_kind
        for r in db_session.query(BackupSnapshot).filter(BackupSnapshot.removal_kind.isnot(None))
    }
    groups = {g.backup_id: g.id for g in db_session.query(BackupGroup).filter_by(datastore_id=pbs.datastore.id)}
    assert kinds == {
        (groups["100"], _t(T0)): "group_removed",
        (groups["100"], _t(T0 + DAY)): "group_removed",
        # Listed without a size: still being written; PBS cleans up a failed backup.
        (groups["200"], _t(T0 + DAY)): "incomplete",
    }


def test_mirrored_deletions_on_a_remove_vanished_sync_target(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    db_session.add(
        SyncJob(
            pbs_instance_id=pbs.instance.id,
            job_id="pull-offsite",
            remote_name="main",
            remote_store="primary",
            local_store_name="store1",
            local_datastore_id=pbs.datastore.id,
            remove_vanished=True,
        )
    )
    db_session.flush()
    snaps = [_snap(i) for i in range(6)]
    pbs.sync(snaps)
    pbs.sync(snaps[3:])
    assert {pbs.kinds()[_t(T0 + i * DAY)] for i in range(3)} == {"mirrored"}


def test_backups_already_gone_before_the_last_pass_are_historic(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    snaps = [_snap(i) for i in range(3)]
    pbs.sync(snaps)
    # Pruned long ago, never marked (a row from before ADR 0040).
    old = db_session.query(BackupSnapshot).filter_by(snapshot_time=_t(T0)).one()
    old.last_synced_at = old.last_synced_at - timedelta(days=3)
    db_session.flush()
    result = pbs.sync(snaps[1:])
    assert result.suspicious_snapshot_removals == 0
    assert pbs.kinds()[_t(T0)] == "historic"


def test_a_backup_listed_again_is_no_longer_removed(db_session, monkeypatch):
    pbs = _Pbs(db_session, monkeypatch)
    snaps = [_snap(i) for i in range(3)]
    pbs.sync(snaps)
    pbs.sync(snaps[:2])
    assert pbs.kinds()[_t(T0 + 2 * DAY)] == "newest"
    pbs.sync(snaps)
    row = db_session.query(BackupSnapshot).filter_by(snapshot_time=_t(T0 + 2 * DAY)).one()
    assert (row.removed_from_pbs_at, row.removal_kind) == (None, None)


def test_an_incomplete_listing_marks_nothing(db_session, monkeypatch):
    """PBS didn't list its namespaces, so only the root namespace was read:
    nothing elsewhere may look deleted -- neither snapshots nor groups."""
    pbs = _Pbs(db_session, monkeypatch)
    pbs.sync([_snap(0), _snap(1), _snap(0, "200", namespace="tenant")])
    result = pbs.sync([_snap(0)], complete=False)
    assert (result.groups_removed, result.snapshots_removed) == (0, 0)
    assert set(pbs.kinds().values()) == {None}
    assert db_session.query(BackupGroup).filter(BackupGroup.removed_from_pbs_at.isnot(None)).count() == 0


# --- API, alarms, acceptance --------------------------------------------------------------


def _seed(db_session, datastore_id, backup_id, kinds):
    now = datetime.now(UTC)
    group = BackupGroup(
        datastore_id=uuid.UUID(str(datastore_id)),
        backup_type="vm",
        backup_id=backup_id,
        namespace="",
        resolved_name=f"vm-{backup_id}",
        last_synced_at=now,
    )
    db_session.add(group)
    db_session.flush()
    for i, kind in enumerate(kinds):
        db_session.add(
            BackupSnapshot(
                backup_group_id=group.id,
                snapshot_time=now - timedelta(days=len(kinds) - i),
                size_bytes=1024,
                last_synced_at=now,
                removed_from_pbs_at=now - timedelta(minutes=5) if kind else None,
                removal_kind=kind,
            )
        )
    db_session.commit()
    return group


def test_removals_list_alarm_scope_and_acceptance(
    client, platform_admin_headers, db_session, test_settings, monkeypatch
):
    a = _create_pbs_instance(client, platform_admin_headers, "Site A", "pbs-a.example")
    store = _import_datastore(client, platform_admin_headers, a, monkeypatch, "main")
    acme = _create_customer(db_session, "acme")
    other = _create_customer(db_session, "other")
    _assign(db_session, store, acme)
    hit = _seed(db_session, store, "101", ["retention", None, "newest"])
    _seed(db_session, store, "102", ["retention", "no_policy", None])  # nothing suspicious
    bulk = _seed(db_session, store, "103", ["bulk", "bulk", "bulk", None])

    listed = client.get("/api/v1/snapshot-removals", headers=platform_admin_headers).json()
    assert [w["workload_label"] for w in listed] == ["vm-101 (101)", "vm-103 (103)"]
    assert listed[0]["severity"] == "critical"
    assert [r["kind"] for r in listed[0]["removals"]] == ["newest"]
    assert listed[1]["severity"] == "warning" and listed[1]["open_count"] == 3

    alarms = [
        x
        for x in client.get("/api/v1/alarms", headers=platform_admin_headers).json()
        if "snapshot_removal" in x["type"]
    ]
    assert len(alarms) == 1
    assert alarms[0]["type"] == "snapshot_removal_critical"
    assert alarms[0]["entity_type"] == "datastore" and alarms[0]["entity_id"] == store
    assert "4 backups deleted" in alarms[0]["message"]
    assert "vm-101 (101) (newest backup deleted)" in alarms[0]["message"]

    zabbix = client.get("/api/v1/zabbix/snapshot-removals", headers=platform_admin_headers).json()
    assert zabbix == {"suspicious_workloads": 2, "critical_workloads": 1}

    # Snapshot listing: only what PBS still has, unless asked.
    snaps = client.get(f"/api/v1/backup-groups/{hit.id}/snapshots", headers=platform_admin_headers).json()
    assert len(snaps) == 1 and snaps[0]["removed_from_pbs_at"] is None
    every = client.get(
        f"/api/v1/backup-groups/{hit.id}/snapshots?include_removed=true", headers=platform_admin_headers
    ).json()
    assert [s["removal_kind"] for s in every] == ["retention", None, "newest"]

    acme_headers = _viewer_headers(db_session, test_settings, acme)
    other_headers = _viewer_headers(db_session, test_settings, other)
    assert len(client.get("/api/v1/snapshot-removals", headers=acme_headers).json()) == 2
    assert client.get("/api/v1/snapshot-removals", headers=other_headers).json() == []

    request = {"backup_group_ids": [str(hit.id)], "reason": "Bad backup deleted on purpose, ticket 4711"}
    assert client.post("/api/v1/snapshot-removals/acceptances", json=request, headers=acme_headers).status_code == 403
    short = {**request, "reason": "  x "}
    assert (
        client.post("/api/v1/snapshot-removals/acceptances", json=short, headers=platform_admin_headers).status_code
        == 422
    )
    unknown = {**request, "backup_group_ids": [str(uuid.uuid4())]}
    assert (
        client.post("/api/v1/snapshot-removals/acceptances", json=unknown, headers=platform_admin_headers).status_code
        == 404
    )
    response = client.post("/api/v1/snapshot-removals/acceptances", json=request, headers=platform_admin_headers)
    assert response.status_code == 201
    accepted = response.json()[0]
    assert accepted["severity"] is None and accepted["open_count"] == 0
    assert accepted["last_acceptance"]["reason"] == request["reason"]
    assert accepted["removals"][0]["accepted"] is True
    # Nothing open left for it: a second acceptance is a 404.
    assert (
        client.post("/api/v1/snapshot-removals/acceptances", json=request, headers=platform_admin_headers).status_code
        == 404
    )
    event = db_session.query(AuditEvent).filter_by(action="snapshot_removal_accepted").one()
    assert event.detail["removals"][0]["kind"] == "newest"

    alarms = [
        x
        for x in client.get("/api/v1/alarms", headers=platform_admin_headers).json()
        if "snapshot_removal" in x["type"]
    ]
    assert [x["type"] for x in alarms] == ["snapshot_removal_warning"]
    assert "3 backups deleted" in alarms[0]["message"]

    # A later suspicious deletion of the accepted workload alarms again.
    later = db_session.query(BackupSnapshot).filter_by(backup_group_id=hit.id, removal_kind=None).one()
    later.removed_from_pbs_at = datetime.now(UTC)
    later.removal_kind = "newest"
    db_session.commit()
    types = {x["type"] for x in client.get("/api/v1/alarms", headers=platform_admin_headers).json()}
    assert "snapshot_removal_critical" in types

    both = {"backup_group_ids": [str(hit.id), str(bulk.id)], "reason": "Reviewed with the customer"}
    assert (
        client.post("/api/v1/snapshot-removals/acceptances", json=both, headers=platform_admin_headers).status_code
        == 201
    )
    assert not [
        x
        for x in client.get("/api/v1/alarms", headers=platform_admin_headers).json()
        if "snapshot_removal" in x["type"]
    ]


def test_acceptances_are_append_only(db_session, platform_admin_headers):
    from resurgam_api.models.identity import User

    user = db_session.query(User).first()
    row = SnapshotRemovalAcceptance(
        backup_group_id=uuid.uuid4(), removed_through=datetime.now(UTC), reason="test", created_by_user_id=user.id
    )
    db_session.add(row)
    db_session.commit()
    row.reason = "changed"
    with pytest.raises(DBAPIError):
        db_session.commit()
    db_session.rollback()
    db_session.delete(db_session.get(SnapshotRemovalAcceptance, row.id))
    with pytest.raises(DBAPIError):
        db_session.commit()
    db_session.rollback()


def test_migration_0085_up_and_down():
    """head -> 0084 -> head on a scratch database. The upgrade marks backups that are already gone as
    `historic` (no alarm): those of removed groups, and those the last sync no longer listed."""
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect, text

    from alembic import command
    from tests.conftest import BACKEND_ROOT, TEST_DATABASE_URL, _ensure_database_exists

    url = re.sub(r"/[^/?]+$", "/resurgam_migration_0085_test", TEST_DATABASE_URL)
    _ensure_database_exists(url)
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0084")
    engine = create_engine(url)
    try:
        columns = {c["name"] for c in inspect(engine).get_columns("backup_snapshots")}
        assert "removal_kind" not in columns and "protected" not in columns
        assert not inspect(engine).has_table("snapshot_removal_acceptances")
        with engine.begin() as conn:
            secret = conn.execute(
                text(
                    "INSERT INTO secret_references (id, reference_key, description, purpose) "
                    "VALUES (gen_random_uuid(), 'k', 'd', 'infra_credential') RETURNING id"
                )
            ).scalar()
            pbs = conn.execute(
                text(
                    "INSERT INTO pbs_instances (id, display_name, host, port, tls_trust_mode, api_token_secret_ref_id) "
                    "VALUES (gen_random_uuid(), 'p', 'h', 8007, 'ca', :s) RETURNING id"
                ),
                {"s": secret},
            ).scalar()
            store = conn.execute(
                text(
                    "INSERT INTO datastores (id, pbs_instance_id, name) VALUES (gen_random_uuid(), :p, 's') RETURNING id"
                ),
                {"p": pbs},
            ).scalar()
            live, gone = (
                conn.execute(
                    text(
                        "INSERT INTO backup_groups (id, datastore_id, namespace, backup_type, backup_id, "
                        "last_verify_status, file_index_enabled, file_index_exclude_patterns, file_index_method, "
                        "last_synced_at, removed_from_pbs_at) VALUES (gen_random_uuid(), :d, '', 'vm', :b, "
                        "'unknown', false, '[]', 'external_mount', now(), :r) RETURNING id"
                    ),
                    {"d": store, "b": backup_id, "r": removed},
                ).scalar()
                for backup_id, removed in (("1", None), ("2", datetime.now(UTC)))
            )
            for group, days, synced in ((live, 1, "now()"), (live, 2, "now() - interval '2 days'"), (gone, 1, "now()")):
                conn.execute(
                    text(
                        "INSERT INTO backup_snapshots (id, backup_group_id, snapshot_time, verify_status, "
                        f"last_synced_at) VALUES (gen_random_uuid(), :g, now() - interval '{days} days', "
                        f"'unknown', {synced})"
                    ),
                    {"g": group},
                )
        command.upgrade(cfg, "head")
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT g.backup_id, s.last_synced_at < now() - interval '1 day', s.removal_kind, s.protected "
                    "FROM backup_snapshots s JOIN backup_groups g ON g.id = s.backup_group_id"
                )
            ).all()
        assert sorted(rows) == [
            ("1", False, None, False),
            ("1", True, "historic", False),
            ("2", False, "historic", False),
        ]
    finally:
        engine.dispose()
        command.downgrade(cfg, "base")
