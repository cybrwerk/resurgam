"""Chat and webhook notification channels (ADR 0038): API and access
rules, the per-channel digest pass, the request formats per kind, and the
public-address guard for channels a customer admin sets up. Outbound HTTP
is faked with `httpx.MockTransport`; alarms come from real datastore usage
rows, as in `test_alert_mailer.py`.
"""

import json
import socket
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from resurgam_api.connectivity.models import DatastoreListResult, RemoteDatastore


class _Outbox:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.body = "ok"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, text=self.body)

    def json(self, index=-1) -> dict:
        return json.loads(self.requests[index].content)


@pytest.fixture
def outbox(monkeypatch):
    from resurgam_api.notifications import channels as channels_module

    box = _Outbox()
    policies: list[bool] = []

    def fake_client(*, public_only):
        policies.append(public_only)
        return httpx.Client(transport=httpx.MockTransport(box.handler), follow_redirects=False)

    monkeypatch.setattr(channels_module, "make_client", fake_client)
    box.policies = policies
    return box


def _headers_with_role(client, db_session, test_settings, role_key, scope_type, scope_id=None, email="ca@example.com"):
    from resurgam_api.auth.sessions import create_session_token
    from resurgam_api.models.identity import Role, User, UserRoleAssignment

    user = User(email=email, display_name="Customer Admin")
    db_session.add(user)
    db_session.flush()
    role = db_session.query(Role).filter_by(key=role_key).one()
    db_session.add(UserRoleAssignment(user_id=user.id, role_id=role.id, scope_type=scope_type, scope_id=scope_id))
    db_session.commit()
    token, _ = create_session_token(user.id, test_settings)
    return {"Authorization": f"Bearer {token}"}


def _setup(client, headers, db_session, monkeypatch, *, assign=True):
    from resurgam_api.api.v1 import pbs_instances as pbs_instances_module
    from resurgam_api.models.tenancy import Customer

    customer = Customer(name="Acme", slug="acme", debitor_number="debitor-acme", match_code="ACM")
    db_session.add(customer)
    db_session.commit()
    instance = client.post(
        "/api/v1/pbs-instances",
        json={
            "display_name": "PBS",
            "host": "pbs1.internal.example",
            "port": 8007,
            "tls_trust_mode": "ca",
            "api_token": "test@pbs!token:secretvalue",
        },
        headers=headers,
    ).json()
    monkeypatch.setattr(
        pbs_instances_module,
        "list_datastores",
        lambda *a, **kw: DatastoreListResult(reachable=True, datastores=[RemoteDatastore(name="store1")]),
    )
    datastore = client.post(
        f"/api/v1/pbs-instances/{instance['id']}/datastores", json={"name": "store1"}, headers=headers
    ).json()
    if assign:
        client.post(
            f"/api/v1/datastores/{datastore['id']}/assign-customer",
            json={"customer_id": str(customer.id)},
            headers=headers,
        )
    return customer.id, datastore["id"]


_clock = [datetime(2026, 12, 1, tzinfo=UTC)]


def _set_usage(db_session, datastore_id, percent):
    from resurgam_api.models.usage import UsageMeasurement

    _clock[0] += timedelta(minutes=1)
    db_session.add(
        UsageMeasurement(
            datastore_id=datastore_id,
            used_bytes=percent * 10,
            available_bytes=1000 - percent * 10,
            total_bytes=1000,
            captured_at=_clock[0],
        )
    )
    db_session.commit()


def _run(db_session, test_settings, now):
    from resurgam_api.notifications.channels import run_notification_channels

    run_notification_channels(db_session, test_settings, now=now)


SLACK_URL = "https://hooks.slack.com/services/T000/B000/secretpart"


def _create(client, headers, **overrides):
    body = {"name": "Ops Slack", "kind": "slack", "target": {"url": SLACK_URL}, **overrides}
    response = client.post("/api/v1/notification-channels", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


# --- API and access -------------------------------------------------------------


def test_create_platform_channel_never_returns_the_secret(client, platform_admin_headers, db_session):
    from resurgam_api.models.secrets import SecretReference

    created = _create(client, platform_admin_headers)
    assert created["customer_id"] is None
    assert created["target_display"] == "https://hooks.slack.com"
    assert created["url_policy"] == "any"
    assert created["has_target"] is True
    assert "secretpart" not in json.dumps(created)
    listed = client.get("/api/v1/notification-channels", headers=platform_admin_headers).json()
    assert [c["id"] for c in listed] == [created["id"]]
    assert "secretpart" not in json.dumps(listed)
    ref = db_session.query(SecretReference).filter_by(reference_key=f"notification_channel/{created['id']}").one()
    assert ref.purpose == "notification_channel"


def test_target_fields_are_checked_per_kind(client, platform_admin_headers):
    url = "/api/v1/notification-channels"
    bad = [
        {"name": "x", "kind": "slack", "target": {}},
        {"name": "x", "kind": "ntfy", "target": {"topic": "a/b"}},
        {"name": "x", "kind": "gotify", "target": {"server_url": "https://gotify.example"}},
        {"name": "x", "kind": "webhook", "target": {"url": "https://h.example/x", "signing_secret": "short"}},
        {"name": "x", "kind": "webhook", "target": {"url": "ftp://h.example/x"}},
        {"name": "x", "kind": "webhook", "target": {"url": "https://user:pw@h.example/x"}},
    ]
    for body in bad:
        response = client.post(url, json=body, headers=platform_admin_headers)
        assert response.status_code == 422, body
    # A platform admin may target internal systems, e.g. a self-hosted ntfy.
    ntfy = _create(
        client, platform_admin_headers, kind="ntfy", target={"server_url": "http://10.0.0.5:8080", "topic": "backups"}
    )
    assert ntfy["target_display"] == "http://10.0.0.5:8080"


def test_customer_admin_scope_and_public_only_policy(
    client, platform_admin_headers, db_session, test_settings, monkeypatch
):
    customer_id, _ = _setup(client, platform_admin_headers, db_session, monkeypatch)
    platform = _create(client, platform_admin_headers)
    headers = _headers_with_role(client, db_session, test_settings, "customer_admin", "customer", customer_id)
    url = "/api/v1/notification-channels"

    # No platform channels for a customer admin -- neither creating nor seeing them.
    assert (
        client.post(url, json={"name": "x", "kind": "slack", "target": {"url": SLACK_URL}}, headers=headers).status_code
        == 404
    )
    assert client.get(f"{url}/{platform['id']}", headers=headers).status_code == 404
    assert client.get(url, headers=headers).json() == []

    for target_url in (
        "http://hooks.example.com/x",
        "https://10.1.2.3/hook",
        "https://localhost/hook",
        "https://pve.local/x",
    ):
        response = client.post(
            url,
            json={"name": "x", "kind": "webhook", "customer_id": str(customer_id), "target": {"url": target_url}},
            headers=headers,
        )
        assert response.status_code == 422, target_url

    own = _create(client, headers, customer_id=str(customer_id))
    assert own["url_policy"] == "public_only"
    assert [c["id"] for c in client.get(url, headers=headers).json()] == [own["id"]]

    # A platform admin re-entering the target lifts the restriction; a
    # customer admin changing it again restores it.
    updated = client.put(
        f"{url}/{own['id']}", json={"target": {"url": SLACK_URL}}, headers=platform_admin_headers
    ).json()
    assert updated["url_policy"] == "any"
    renamed = client.put(f"{url}/{own['id']}", json={"name": "Renamed"}, headers=headers).json()
    assert renamed["url_policy"] == "any"  # target untouched
    again = client.put(f"{url}/{own['id']}", json={"target": {"url": SLACK_URL}}, headers=headers).json()
    assert again["url_policy"] == "public_only"


def test_other_customers_admin_cannot_touch_the_channel(
    client, platform_admin_headers, db_session, test_settings, monkeypatch
):
    from resurgam_api.models.tenancy import Customer

    customer_id, _ = _setup(client, platform_admin_headers, db_session, monkeypatch)
    other = Customer(name="Other", slug="other", debitor_number="debitor-other", match_code="OTH")
    db_session.add(other)
    db_session.commit()
    channel = _create(client, platform_admin_headers, customer_id=str(customer_id))
    headers = _headers_with_role(client, db_session, test_settings, "customer_admin", "customer", other.id)
    url = f"/api/v1/notification-channels/{channel['id']}"
    assert client.get(url, headers=headers).status_code == 404
    assert client.put(url, json={"enabled": False}, headers=headers).status_code == 404
    assert client.delete(url, headers=headers).status_code == 404
    assert client.post(f"{url}/test", headers=headers).status_code == 404


def test_customer_viewer_sees_but_cannot_change(client, platform_admin_headers, db_session, test_settings, monkeypatch):
    customer_id, _ = _setup(client, platform_admin_headers, db_session, monkeypatch)
    channel = _create(client, platform_admin_headers, customer_id=str(customer_id))
    headers = _headers_with_role(client, db_session, test_settings, "viewer", "customer", customer_id)
    url = f"/api/v1/notification-channels/{channel['id']}"
    assert client.get(url, headers=headers).status_code == 200
    assert client.put(url, json={"enabled": False}, headers=headers).status_code == 404


def test_delete_removes_target_and_audit(client, platform_admin_headers, db_session):
    from resurgam_api.models.audit import AuditEvent
    from resurgam_api.models.secrets import LocalSecretValue, SecretReference

    channel = _create(client, platform_admin_headers)
    key = f"notification_channel/{channel['id']}"
    assert (
        client.delete(f"/api/v1/notification-channels/{channel['id']}", headers=platform_admin_headers).status_code
        == 204
    )
    db_session.expire_all()
    assert db_session.query(SecretReference).filter_by(reference_key=key).count() == 0
    assert db_session.get(LocalSecretValue, key) is None
    actions = [e.action for e in db_session.query(AuditEvent).filter_by(target_id=channel["id"]).all()]
    assert sorted(actions) == ["notification_channel_created", "notification_channel_deleted"]


# --- the periodic pass ---------------------------------------------------------------


def test_digest_new_repeat_escalate_resolve(
    client, platform_admin_headers, db_session, test_settings, monkeypatch, outbox
):
    customer_id, datastore_id = _setup(client, platform_admin_headers, db_session, monkeypatch)
    _set_usage(db_session, datastore_id, 85)
    _create(client, platform_admin_headers, customer_id=str(customer_id))
    now = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)

    _run(db_session, test_settings, now)
    assert len(outbox.requests) == 1
    assert str(outbox.requests[0].url) == SLACK_URL
    body = outbox.json()
    assert body["text"] == "[RESURGAM] Acme: 1 new alarm"
    assert "store1: 85.0% used" in json.dumps(body)

    _run(db_session, test_settings, now + timedelta(minutes=5))
    assert len(outbox.requests) == 1

    _set_usage(db_session, datastore_id, 97)
    _run(db_session, test_settings, now + timedelta(minutes=10))
    assert len(outbox.requests) == 2
    assert "Escalated to critical" in json.dumps(outbox.json())

    _set_usage(db_session, datastore_id, 40)
    _run(db_session, test_settings, now + timedelta(minutes=15))
    assert len(outbox.requests) == 3
    assert "resolved" in outbox.json()["text"]
    _run(db_session, test_settings, now + timedelta(minutes=20))
    assert len(outbox.requests) == 3


def test_failure_marks_nothing_and_backs_off(
    client, platform_admin_headers, db_session, test_settings, monkeypatch, outbox
):
    customer_id, datastore_id = _setup(client, platform_admin_headers, db_session, monkeypatch)
    _set_usage(db_session, datastore_id, 85)
    channel = _create(client, platform_admin_headers, customer_id=str(customer_id))
    now = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
    outbox.status, outbox.body = 404, "no_service"

    _run(db_session, test_settings, now)
    status = client.get(f"/api/v1/notification-channels/{channel['id']}", headers=platform_admin_headers).json()
    assert status["last_error"] == "HTTP 404: no_service"
    assert status["notified_alarm_count"] == 0

    _run(db_session, test_settings, now + timedelta(minutes=5))
    assert len(outbox.requests) == 1  # backing off

    outbox.status, outbox.body = 200, "ok"
    _run(db_session, test_settings, now + timedelta(minutes=16))
    assert len(outbox.requests) == 2
    status = client.get(f"/api/v1/notification-channels/{channel['id']}", headers=platform_admin_headers).json()
    assert status["last_error"] is None
    assert status["notified_alarm_count"] == 1


def test_platform_channel_gets_alarms_without_customer(
    client, platform_admin_headers, db_session, test_settings, monkeypatch, outbox
):
    customer_id, datastore_id = _setup(client, platform_admin_headers, db_session, monkeypatch, assign=False)
    _set_usage(db_session, datastore_id, 85)
    _create(client, platform_admin_headers, name="Customer", customer_id=str(customer_id))
    _create(client, platform_admin_headers, name="Platform")
    _run(db_session, test_settings, datetime(2026, 12, 3, 8, 0, tzinfo=UTC))
    assert len(outbox.requests) == 1  # only the platform channel: the datastore has no customer
    assert outbox.json()["text"] == "[RESURGAM] All customers: 1 new alarm"


def test_disabled_channel_forgets_and_reports_again(
    client, platform_admin_headers, db_session, test_settings, monkeypatch, outbox
):
    customer_id, datastore_id = _setup(client, platform_admin_headers, db_session, monkeypatch)
    _set_usage(db_session, datastore_id, 85)
    channel = _create(client, platform_admin_headers, customer_id=str(customer_id))
    url = f"/api/v1/notification-channels/{channel['id']}"
    now = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
    _run(db_session, test_settings, now)
    client.put(url, json={"enabled": False}, headers=platform_admin_headers)
    _run(db_session, test_settings, now + timedelta(minutes=5))
    client.put(url, json={"enabled": True}, headers=platform_admin_headers)
    _run(db_session, test_settings, now + timedelta(minutes=10))
    assert len(outbox.requests) == 2


def test_customer_channel_uses_the_public_only_client(
    client, platform_admin_headers, db_session, test_settings, monkeypatch, outbox
):
    customer_id, datastore_id = _setup(client, platform_admin_headers, db_session, monkeypatch)
    _set_usage(db_session, datastore_id, 85)
    headers = _headers_with_role(client, db_session, test_settings, "customer_admin", "customer", customer_id)
    _create(client, headers, customer_id=str(customer_id))
    _run(db_session, test_settings, datetime(2026, 12, 3, 8, 0, tzinfo=UTC))
    assert outbox.policies == [True]


def test_test_endpoint_sends_and_reports_errors(
    client, platform_admin_headers, db_session, test_settings, monkeypatch, outbox
):
    customer_id, datastore_id = _setup(client, platform_admin_headers, db_session, monkeypatch)
    _set_usage(db_session, datastore_id, 85)
    channel = _create(
        client,
        platform_admin_headers,
        kind="webhook",
        target={"url": "https://hook.example/in"},
        customer_id=str(customer_id),
    )
    url = f"/api/v1/notification-channels/{channel['id']}/test"

    response = client.post(url, headers=platform_admin_headers).json()
    assert response == {"sent": True, "error": None}
    body = outbox.json()
    assert body["event"] == "test"
    assert body["customer"]["name"] == "Acme"
    assert len(body["alarms"]["still_open"]) == 1

    outbox.status, outbox.body = 500, "boom"
    response = client.post(
        url, json={"target": {"url": "https://other.example/in"}}, headers=platform_admin_headers
    ).json()
    assert response == {"sent": False, "error": "HTTP 500: boom"}
    assert str(outbox.requests[-1].url) == "https://other.example/in"
    # Testing other settings never changes the stored target or state.
    stored = client.get(f"/api/v1/notification-channels/{channel['id']}", headers=platform_admin_headers).json()
    assert stored["target_display"] == "https://hook.example"
    assert stored["last_error"] is None


def test_redirects_are_reported_not_followed(
    client, platform_admin_headers, db_session, test_settings, monkeypatch, outbox
):
    channel = _create(client, platform_admin_headers, kind="webhook", target={"url": "https://hook.example/in"})
    outbox.status, outbox.body = 302, ""
    response = client.post(f"/api/v1/notification-channels/{channel['id']}/test", headers=platform_admin_headers).json()
    assert response["sent"] is False
    assert "redirects are not followed" in response["error"]
    assert len(outbox.requests) == 1


# --- formats ---------------------------------------------------------------------------


def _note(n_new=1, severity="warning", test=False):
    import uuid

    from resurgam_api.alert_mailer import AlarmDigest
    from resurgam_api.notifications.formats import Notification
    from resurgam_api.schemas.alarm import AlarmOut

    alarms = [
        AlarmOut(
            type="datastore_usage_warning",
            severity=severity,
            customer_id=None,
            message=f"store{i}: 85.0% used " + "x" * 200,
            entity_type="datastore",
            entity_id=uuid.uuid4(),
        )
        for i in range(n_new)
    ]
    return Notification(
        app_name="RESURGAM",
        customer_id=None,
        customer_name=None,
        digest=AlarmDigest(new=alarms),
        dashboard_url="https://resurgam.example/",
        test=test,
        sent_at=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
    )


def test_webhook_signature_verifies():
    import hashlib
    import hmac

    from resurgam_api.notifications.formats import webhook_request

    request = webhook_request(_note(), "https://hook.example/in", "a-long-signing-secret")
    timestamp = request.headers["X-Resurgam-Timestamp"]
    expected = hmac.new(b"a-long-signing-secret", timestamp.encode() + b"." + request.body, hashlib.sha256).hexdigest()
    assert request.headers["X-Resurgam-Signature"] == f"sha256={expected}"
    body = json.loads(request.body)
    assert body["schema_version"] == 1
    assert body["scope"] == "platform"
    assert body["counts"]["new"] == 1
    assert "X-Resurgam-Signature" not in webhook_request(_note(), "https://hook.example/in", None).headers


def test_teams_card_shape_and_size_cap():
    from resurgam_api.notifications.formats import TEAMS_MAX_BYTES, teams_request

    request = teams_request(_note(n_new=300, severity="critical"), "https://x.logic.azure.com/workflows/1")
    body = json.loads(request.body)
    assert body["type"] == "message"
    attachment = body["attachments"][0]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert attachment["content"]["version"] == "1.2"
    assert attachment["content"]["body"][0]["color"] == "Attention"
    assert attachment["content"]["actions"][0]["url"] == "https://resurgam.example/"
    assert len(request.body) <= TEAMS_MAX_BYTES
    assert "more" in request.body.decode()


def test_slack_ntfy_gotify_shapes():
    from resurgam_api.notifications.formats import NTFY_MAX_BYTES, gotify_request, ntfy_request, slack_request

    slack = json.loads(slack_request(_note(), SLACK_URL).body)
    assert slack["text"] == "[RESURGAM] All customers: 1 new alarm"
    assert slack["blocks"][0]["type"] == "header"

    ntfy = ntfy_request(_note(n_new=100, severity="critical"), "https://ntfy.sh", "backups", "tk_abc")
    assert ntfy.url == "https://ntfy.sh/"
    assert ntfy.headers["Authorization"] == "Bearer tk_abc"
    payload = json.loads(ntfy.body)
    assert payload["topic"] == "backups"
    assert payload["priority"] == 5
    assert payload["click"] == "https://resurgam.example/"
    assert len(payload["message"].encode()) <= NTFY_MAX_BYTES + 40

    gotify = gotify_request(_note(test=True), "https://gotify.example/", "app-token")
    assert gotify.url == "https://gotify.example/message"
    assert gotify.headers["X-Gotify-Key"] == "app-token"
    payload = json.loads(gotify.body)
    assert payload["extras"]["client::display"]["contentType"] == "text/markdown"
    assert payload["priority"] == 4
    assert "test alert" in payload["title"]


# --- public-only guard ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "address,public",
    [
        ("8.8.8.8", True),
        ("10.0.0.1", False),
        ("192.168.1.10", False),
        ("127.0.0.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("::1", False),
        ("fd00::1", False),
        ("::ffff:10.0.0.1", False),
        ("2001:4860:4860::8888", True),
        ("224.0.0.1", False),
    ],
)
def test_is_public_address(address, public):
    from resurgam_api.notifications.http import is_public_address

    assert is_public_address(address) is public


def test_public_only_client_refuses_private_resolution(monkeypatch):
    from resurgam_api.notifications import http as http_module

    monkeypatch.setattr(
        http_module.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", port))],
    )
    with http_module.make_client(public_only=True) as client, pytest.raises(httpx.ConnectError) as exc:
        client.post("https://innocent.example/hook", content=b"{}")
    assert "10.20.30.40" in str(exc.value)
    assert "not a public address" in str(exc.value)


def test_public_only_client_refuses_mixed_answers(monkeypatch):
    from resurgam_api.notifications import http as http_module

    monkeypatch.setattr(
        http_module.socket,
        "getaddrinfo",
        lambda host, port, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", port)),
        ],
    )
    with http_module.make_client(public_only=True) as client, pytest.raises(httpx.ConnectError):
        client.post("https://innocent.example/hook", content=b"{}")
