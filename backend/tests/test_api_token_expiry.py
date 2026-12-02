"""PVE 9.3 token policy: the stored API token expiry of PVE clusters and PBS
instances, its alarms and the Zabbix payload."""

from datetime import UTC, datetime, timedelta


def _pve(client, headers, **overrides) -> dict:
    payload = {
        "display_name": "Primary PVE",
        "host": "pve1.internal.example",
        "port": 8006,
        "tls_trust_mode": "ca",
        "token_id": "root@pam!resurgam",
        "token_secret": "d63e505a-e3ec-449a-9bc7-1da610d4ccde",
    }
    payload.update(overrides)
    response = client.post("/api/v1/pve-clusters", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _pbs(client, headers, **overrides) -> dict:
    payload = {
        "display_name": "Main PBS",
        "host": "pbs1.internal.example",
        "port": 8007,
        "tls_trust_mode": "ca",
        "token_id": "resurgam@pbs!resurgam",
        "token_secret": "d63e505a-e3ec-449a-9bc7-1da610d4ccde",
    }
    payload.update(overrides)
    response = client.post("/api/v1/pbs-instances", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _iso(days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


def _token_alarms(client, headers) -> list[dict]:
    response = client.get("/api/v1/alarms", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    items = body["items"] if isinstance(body, dict) else body
    return [a for a in items if a["type"].startswith("api_token_")]


def test_hand_made_token_expiry_is_stored_and_returned(client, platform_admin_headers):
    cluster = _pve(client, platform_admin_headers, token_expires_at=_iso(60))
    assert cluster["api_token_expires_at"] is not None
    instance = _pbs(client, platform_admin_headers)
    assert instance["api_token_expires_at"] is None


def test_alarms_by_time_left(client, platform_admin_headers):
    _pve(client, platform_admin_headers, display_name="Far", token_expires_at=_iso(60))
    _pve(client, platform_admin_headers, display_name="Soon", host="pve2.internal.example", token_expires_at=_iso(20))
    _pbs(client, platform_admin_headers, display_name="Very soon", token_expires_at=_iso(3))
    _pbs(client, platform_admin_headers, display_name="Gone", host="pbs2.internal.example", token_expires_at=_iso(-1))

    alarms = {a["message"].split("'")[1]: a for a in _token_alarms(client, platform_admin_headers)}
    assert set(alarms) == {"Soon", "Very soon", "Gone"}
    assert (alarms["Soon"]["type"], alarms["Soon"]["severity"]) == ("api_token_expiring_warning", "warning")
    assert alarms["Soon"]["entity_type"] == "pve_cluster"
    assert (alarms["Very soon"]["type"], alarms["Very soon"]["severity"]) == ("api_token_expiring_critical", "critical")
    assert alarms["Very soon"]["entity_type"] == "pbs_instance"
    assert alarms["Gone"]["type"] == "api_token_expired"
    assert "expires in 19 days" in alarms["Soon"]["message"]


def test_disabled_connection_raises_no_alarm(client, platform_admin_headers, db_session):
    from resurgam_api.models.pve import PveCluster

    cluster = _pve(client, platform_admin_headers, token_expires_at=_iso(2))
    row = db_session.get(PveCluster, __import__("uuid").UUID(cluster["id"]))
    row.disabled = True
    db_session.commit()
    assert _token_alarms(client, platform_admin_headers) == []


def test_update_sets_keeps_and_clears_the_expiry(client, platform_admin_headers):
    cluster = _pve(client, platform_admin_headers)
    url = f"/api/v1/pve-clusters/{cluster['id']}"

    response = client.patch(url, json={"token_expires_at": _iso(40)}, headers=platform_admin_headers)
    assert response.json()["api_token_expires_at"] is not None
    # Another change keeps it.
    response = client.patch(url, json={"display_name": "Renamed"}, headers=platform_admin_headers)
    assert response.json()["api_token_expires_at"] is not None
    # A new hand-made secret without a date: unknown again.
    response = client.patch(
        url, json={"token_secret": "0f0e0d0c-0b0a-4909-8807-060504030201"}, headers=platform_admin_headers
    )
    assert response.json()["api_token_expires_at"] is None


def test_zabbix_api_tokens(client, platform_admin_headers):
    empty = client.get("/api/v1/zabbix/api-tokens", headers=platform_admin_headers).json()
    assert empty == {"expired": 0, "expiring_7d": 0, "expiring_30d": 0, "earliest_expiry_days": -1000}

    _pve(client, platform_admin_headers, token_expires_at=_iso(20))
    _pbs(client, platform_admin_headers, token_expires_at=_iso(3))
    _pbs(client, platform_admin_headers, host="pbs2.internal.example", token_expires_at=_iso(-2))
    body = client.get("/api/v1/zabbix/api-tokens", headers=platform_admin_headers).json()
    assert (body["expired"], body["expiring_7d"], body["expiring_30d"]) == (1, 1, 2)
    assert -2.1 < body["earliest_expiry_days"] < -1.9


def test_credentials_rotate_replaces_the_expiry(client, platform_admin_headers):
    cluster = _pve(client, platform_admin_headers, token_expires_at=_iso(5))
    row = next(r for r in client.get("/api/v1/credentials", headers=platform_admin_headers).json())
    assert row["expires_at"] is not None
    rotate = f"/api/v1/credentials/{row['secret_reference_id']}/rotate"

    response = client.post(
        rotate,
        json={"new_value": "root@pam!resurgam2=0f0e0d0c-0b0a-4909-8807-060504030201", "expires_at": _iso(90)},
        headers=platform_admin_headers,
    )
    assert response.status_code == 200, response.text
    out = client.get(f"/api/v1/pve-clusters/{cluster['id']}", headers=platform_admin_headers).json()
    assert out["api_token_expires_at"].startswith(_iso(90)[:10])

    client.post(
        rotate,
        json={"new_value": "root@pam!resurgam3=0f0e0d0c-0b0a-4909-8807-060504030201"},
        headers=platform_admin_headers,
    )
    out = client.get(f"/api/v1/pve-clusters/{cluster['id']}", headers=platform_admin_headers).json()
    assert out["api_token_expires_at"] is None
