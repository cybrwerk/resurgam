"""ADR 0037 §5: RESURGAM extends its own PVE API token -- mocked HTTP."""

from datetime import UTC, datetime, timedelta

import pytest

from resurgam_api.connectivity.models import TrustConfig
from resurgam_api.connectivity.token_autoextend import (
    AutoExtendError,
    check_auto_extend,
    extend_if_due,
    extension_due,
    setup_commands,
    target_lifetime_seconds,
)
from resurgam_api.connectivity.token_provisioning import TokenPolicy, parse_token_policy
from resurgam_api.models.pbs import TlsTrustMode
from tests.proxmox_fakes import FakeProxmox, FakeResponse

CA = TrustConfig(trust_mode=TlsTrustMode.CA)
TOKEN = "svc@pve!resurgam=d63e505a-e3ec-449a-9bc7-1da610d4ccde"
ENTRY = "/api2/json/access/users/svc@pve/token/resurgam"
OPTIONS = "/api2/json/cluster/options"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
DAY = 86400


def _routes(expire: datetime | None, privsep=1, policy=None, entry_status=200):
    entry = (
        FakeResponse({"data": {"expire": int(expire.timestamp()) if expire else 0, "privsep": privsep}})
        if entry_status == 200
        else FakeResponse(None, entry_status, "Permission check failed")
    )
    return {
        ("GET", OPTIONS): FakeResponse({"data": {"token-policy": policy} if policy else {}}),
        ("GET", ENTRY): entry,
        ("PUT", ENTRY): FakeResponse({"data": {"expire": 1}}),
    }


def test_setup_commands_name_the_token_and_keep_other_groups():
    commands = setup_commands("svc@pve!resurgam")
    assert "pveum user modify svc@pve --groups resurgam --append 1" in commands
    assert any("--tokens 'svc@pve!resurgam' --roles RESURGAM-TokenSelf" in c for c in commands)
    assert any("--privs User.Modify" in c for c in commands)


def test_policy_parses_disallow_extension():
    assert parse_token_policy({"disallow-expiry-extension": "1"}).disallow_extension is True
    assert parse_token_policy("max-lifetime=60,disallow-expiry-extension=1").disallow_extension is True
    assert parse_token_policy({}).disallow_extension is False


def test_due_after_two_thirds_of_the_lifetime():
    policy = TokenPolicy(max_lifetime_seconds=90 * DAY)
    assert target_lifetime_seconds(policy) == 90 * DAY - 3600
    assert target_lifetime_seconds(TokenPolicy()) == 365 * DAY
    assert not extension_due(NOW + timedelta(days=31), policy, NOW)
    assert extension_due(NOW + timedelta(days=29), policy, NOW)


def test_check_without_the_right_lists_the_setup(monkeypatch):
    FakeProxmox(routes=_routes(None, entry_status=403)).install(monkeypatch)
    status = check_auto_extend("pve.example", 8006, CA, TOKEN, 5)
    assert not status.ready and not status.can_read_own_token
    assert "may not read its own entry" in status.message
    assert status.setup_commands == setup_commands("svc@pve!resurgam")


def test_check_ready_reads_the_real_expiry(monkeypatch):
    expire = NOW + timedelta(days=40)
    FakeProxmox(routes=_routes(expire, policy={"max-lifetime": str(90 * DAY)})).install(monkeypatch)
    status = check_auto_extend("pve.example", 8006, CA, TOKEN, 5)
    assert status.ready, status.message
    assert status.expires_at == expire
    assert status.policy.max_lifetime_seconds == 90 * DAY


@pytest.mark.parametrize(
    ("kwargs", "text"),
    [
        ({"policy": {"disallow-expiry-extension": 1}}, "forbids extending"),
        ({"privsep": 0}, "no privilege separation"),
        ({"never": True}, "never expires"),
    ],
)
def test_check_not_ready(monkeypatch, kwargs, text):
    expire = None if kwargs.pop("never", False) else NOW + timedelta(days=10)
    FakeProxmox(routes=_routes(expire, **kwargs)).install(monkeypatch)
    status = check_auto_extend("pve.example", 8006, CA, TOKEN, 5)
    assert not status.ready
    assert text in status.message


def test_root_pam_is_refused(monkeypatch):
    routes = _routes(NOW + timedelta(days=10))
    routes[("GET", "/api2/json/access/users/root@pam/token/resurgam")] = routes.pop(("GET", ENTRY))
    FakeProxmox(routes=routes).install(monkeypatch)
    status = check_auto_extend("pve.example", 8006, CA, "root@pam!resurgam=x", 5)
    assert not status.ready
    assert "dedicated service account" in status.message


def test_extends_when_due(monkeypatch):
    fake = FakeProxmox(routes=_routes(NOW + timedelta(days=5), policy={"max-lifetime": 30 * DAY})).install(monkeypatch)
    expires_at, extended = extend_if_due("pve.example", 8006, CA, TOKEN, 5, NOW)
    assert extended
    sent = int(fake.called("PUT", ENTRY)[0][3]["expire"])
    assert sent == int(NOW.timestamp()) + 30 * DAY - 3600
    assert expires_at == datetime.fromtimestamp(sent, UTC)
    assert set(fake.called("PUT", ENTRY)[0][3]) == {"expire"}  # never regenerate or touch privsep


def test_not_due_changes_nothing(monkeypatch):
    expire = NOW + timedelta(days=300)
    fake = FakeProxmox(routes=_routes(expire)).install(monkeypatch)
    assert extend_if_due("pve.example", 8006, CA, TOKEN, 5, NOW) == (expire, False)
    assert fake.called("PUT", ENTRY) == []


def test_refusal_raises(monkeypatch):
    routes = _routes(NOW + timedelta(days=5))
    routes[("PUT", ENTRY)] = FakeResponse(None, 500, "the datacenter token policy does not allow extending")
    FakeProxmox(routes=routes).install(monkeypatch)
    with pytest.raises(AutoExtendError, match="PVE refused to extend"):
        extend_if_due("pve.example", 8006, CA, TOKEN, 5, NOW)
