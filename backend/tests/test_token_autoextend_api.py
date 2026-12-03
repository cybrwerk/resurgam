"""ADR 0037 §5: the auto-extend switch, check endpoint, heartbeat run and alarm."""

import uuid
from datetime import UTC, datetime, timedelta

from resurgam_api.connectivity.token_autoextend import AutoExtendStatus
from resurgam_api.connectivity.token_provisioning import TokenPolicy


def _cluster(client, headers) -> str:
    response = client.post(
        "/api/v1/pve-clusters",
        json={
            "display_name": "Primary PVE",
            "host": "pve1.internal.example",
            "port": 8006,
            "tls_trust_mode": "ca",
            "token_id": "svc@pve!resurgam",
            "token_secret": "d63e505a-e3ec-449a-9bc7-1da610d4ccde",
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _status(ready: bool, expires_at=None) -> AutoExtendStatus:
    return AutoExtendStatus(
        token_id="svc@pve!resurgam",
        can_read_own_token=ready,
        expires_at=expires_at,
        privilege_separated=True if ready else None,
        policy=TokenPolicy(max_lifetime_seconds=30 * 86400),
        extension_allowed=True,
        ready=ready,
        message="Ready" if ready else "The token may not read its own entry (HTTP 403).",
        setup_commands=("pveum group add resurgam",),
    )


def test_enabling_without_the_right_is_refused_with_the_commands(client, platform_admin_headers, monkeypatch):
    from resurgam_api.api.v1 import pve_clusters

    cid = _cluster(client, platform_admin_headers)
    monkeypatch.setattr(pve_clusters, "check_auto_extend", lambda *a, **k: _status(False))
    response = client.put(
        f"/api/v1/pve-clusters/{cid}/token-auto-extend", json={"enabled": True}, headers=platform_admin_headers
    )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "token_auto_extend_not_ready"
    assert body["details"]["setup_commands"] == ["pveum group add resurgam"]


def test_enabling_when_ready_runs_a_first_check_and_syncs_the_expiry(client, platform_admin_headers, monkeypatch):
    from resurgam_api.api.v1 import pve_clusters
    from resurgam_api.collector import heartbeat

    cid = _cluster(client, platform_admin_headers)
    real = datetime.now(UTC) + timedelta(days=25)
    extended_to = datetime.now(UTC) + timedelta(days=30)
    monkeypatch.setattr(pve_clusters, "check_auto_extend", lambda *a, **k: _status(True, real))
    monkeypatch.setattr(heartbeat, "extend_if_due", lambda *a, **k: (extended_to, True))

    check = client.post(f"/api/v1/pve-clusters/{cid}/token-auto-extend/check", headers=platform_admin_headers)
    assert check.status_code == 200 and check.json()["ready"] is True

    response = client.put(
        f"/api/v1/pve-clusters/{cid}/token-auto-extend", json={"enabled": True}, headers=platform_admin_headers
    )
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["api_token_auto_extend"] is True
    assert out["api_token_auto_extend_error"] is None
    assert out["api_token_expires_at"].startswith(extended_to.date().isoformat())
    audit = client.get("/api/v1/audit-events?limit=50", headers=platform_admin_headers)
    if audit.status_code == 200:
        items = audit.json()["items"] if isinstance(audit.json(), dict) else audit.json()
        assert any(e["action"] == "pve_cluster_token_extended" for e in items)


def test_failed_extension_raises_an_alarm_and_switching_off_clears_it(
    client, platform_admin_headers, db_session, test_settings, monkeypatch
):
    from resurgam_api.collector import heartbeat
    from resurgam_api.connectivity.token_autoextend import AutoExtendError
    from resurgam_api.models.pve import PveCluster

    cid = _cluster(client, platform_admin_headers)
    cluster = db_session.get(PveCluster, uuid.UUID(cid))
    cluster.api_token_auto_extend = True

    def refuse(*a, **k):
        raise AutoExtendError("PVE refused to extend the token: HTTP 500: policy")

    monkeypatch.setattr(heartbeat, "extend_if_due", refuse)
    heartbeat.run_token_auto_extend(db_session, test_settings, cluster, "svc@pve!resurgam=x")
    db_session.commit()
    assert cluster.api_token_auto_extend_checked_at is not None
    # Within 12 hours it does not run again.
    monkeypatch.setattr(heartbeat, "extend_if_due", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    heartbeat.run_token_auto_extend(db_session, test_settings, cluster, "svc@pve!resurgam=x")

    alarms = client.get("/api/v1/alarms", headers=platform_admin_headers).json()
    items = alarms["items"] if isinstance(alarms, dict) else alarms
    failed = [a for a in items if a["type"] == "api_token_auto_extend_failed"]
    assert len(failed) == 1 and "PVE refused" in failed[0]["message"]

    response = client.put(
        f"/api/v1/pve-clusters/{cid}/token-auto-extend", json={"enabled": False}, headers=platform_admin_headers
    )
    assert response.json()["api_token_auto_extend"] is False
    items = client.get("/api/v1/alarms", headers=platform_admin_headers).json()
    items = items["items"] if isinstance(items, dict) else items
    assert not [a for a in items if a["type"] == "api_token_auto_extend_failed"]
