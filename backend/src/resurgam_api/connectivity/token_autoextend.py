"""Auto-extend: RESURGAM pushes its own PVE API token's expiry forward
(ADR 0037 §5). Opt-in per PVE cluster.

PVE 9.3 rules (read on a 9.3.1 node, `PVE/API2/User.pm`, "An API token does
not count as its owning user"):
- `GET`/`PUT /access/users/{user}/token/{id}` need `self` (never true for a
  token) or `User.Modify` on a group the token's user is in. With that right
  the token may read its own entry and change its `expire`, as long as it
  stays privilege-separated and does not regenerate its secret.
- Regenerating the secret, or creating a token, needs `Permissions.Modify`
  on `/` -- practically admin. RESURGAM never asks for that.
- The datacenter token policy still applies to the change: `max-lifetime`
  (counted from the change) and `disallow-expiry-extension` (then PVE
  refuses any later date; RESURGAM reports it and the expiry alarms remain).

So the operator puts RESURGAM's service user into a group of its own and
grants the token `User.Modify` on just that group (`setup_commands`). The
token's user must be a dedicated service account: `User.Modify` on a group
lets the token change every user in it, so `root@pam` is refused.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import quote

from resurgam_api.connectivity._http import request_json
from resurgam_api.connectivity.models import TrustConfig
from resurgam_api.connectivity.token_format import token_id_from_stored
from resurgam_api.connectivity.token_provisioning import DEFAULT_REQUIRED_LIFETIME_DAYS, TokenPolicy, parse_token_policy

AUTO_EXTEND_GROUP = "resurgam"
AUTO_EXTEND_ROLE = "RESURGAM-TokenSelf"
# Extend once less than this share of the lifetime is left.
EXTEND_WHEN_LEFT_FRACTION = 1 / 3
_DAY = 86400
_REFUSED_USERS = {"root@pam"}


class AutoExtendError(Exception):
    """A check or extension that did not work, with a message for the operator."""


@dataclass(frozen=True)
class AutoExtendStatus:
    token_id: str | None
    can_read_own_token: bool
    expires_at: datetime | None  # the server's value; None = never expires (or unreadable)
    privilege_separated: bool | None
    policy: TokenPolicy
    extension_allowed: bool  # the policy does not forbid moving the expiry later
    ready: bool  # auto-extend can work as configured
    message: str
    setup_commands: tuple[str, ...] = field(default=())


def setup_commands(token_id: str | None) -> tuple[str, ...]:
    """`pveum` commands (root on any PVE node) that let `token_id` extend
    itself: its user in a group of its own, `User.Modify` on that group for
    the user and the token. `--append 1` keeps the user's other groups."""
    full = token_id or "resurgam@pve!resurgam"
    user = full.split("!", 1)[0]
    return (
        f'pveum group add {AUTO_EXTEND_GROUP} --comment "RESURGAM service account only"',
        f"pveum user modify {user} --groups {AUTO_EXTEND_GROUP} --append 1",
        f"pveum role add {AUTO_EXTEND_ROLE} --privs User.Modify",
        f"pveum acl modify /access/groups/{AUTO_EXTEND_GROUP} --users {user} --roles {AUTO_EXTEND_ROLE}",
        f"pveum acl modify /access/groups/{AUTO_EXTEND_GROUP} --tokens '{full}' --roles {AUTO_EXTEND_ROLE}",
    )


def _token_path(token_id: str) -> str:
    user, _, name = token_id.partition("!")
    return f"/api2/json/access/users/{quote(user, safe='@')}/token/{quote(name, safe='')}"


def _read_policy(host: str, port: int, trust: TrustConfig, token: str, timeout: float) -> TokenPolicy:
    data, _error = request_json(
        "GET", host, port, trust, token, "/api2/json/cluster/options", timeout, auth_scheme="PVEAPIToken"
    )
    return parse_token_policy(data.get("token-policy") if isinstance(data, dict) else None)


def check_auto_extend(host: str, port: int, trust: TrustConfig, token: str, timeout: float) -> AutoExtendStatus:
    """Whether auto-extend can work for the stored `token`, and the token's
    real expiry if the token may read its own entry. Never raises for HTTP
    problems; the message says what is missing."""
    token_id = token_id_from_stored(token)
    commands = setup_commands(token_id)
    policy = _read_policy(host, port, trust, token, timeout)
    base = {"token_id": token_id, "policy": policy, "setup_commands": commands}
    if not token_id or "!" not in token_id:
        return AutoExtendStatus(
            can_read_own_token=False,
            expires_at=None,
            privilege_separated=None,
            extension_allowed=not policy.disallow_extension,
            ready=False,
            message="The stored token has no readable token ID.",
            **base,
        )
    user = token_id.split("!", 1)[0]
    data, error = request_json(
        "GET", host, port, trust, token, _token_path(token_id), timeout, auth_scheme="PVEAPIToken"
    )
    if error is not None or not isinstance(data, dict):
        missing = error is not None and error.startswith("HTTP 403")
        return AutoExtendStatus(
            can_read_own_token=False,
            expires_at=None,
            privilege_separated=None,
            extension_allowed=not policy.disallow_extension,
            ready=False,
            message=(
                f"The token may not read its own entry ({error}). Run the setup commands as root on a PVE node."
                if missing
                else f"Could not read the token's entry: {error}"
            ),
            **base,
        )
    expire = int(data.get("expire") or 0)
    privsep = str(data.get("privsep", "1")) not in {"0", "false"}
    expires_at = datetime.fromtimestamp(expire, UTC) if expire else None
    problems: list[str] = []
    if user in _REFUSED_USERS:
        problems.append(f"{user} is not a dedicated service account; auto-extend is only allowed for one.")
    if not privsep:
        problems.append("The token has no privilege separation; PVE then requires admin rights to extend it.")
    if policy.disallow_extension:
        problems.append("The datacenter token policy forbids extending tokens (disallow-expiry-extension).")
    if expires_at is None:
        problems.append("The token never expires, so there is nothing to extend.")
    ready = not problems
    return AutoExtendStatus(
        can_read_own_token=True,
        expires_at=expires_at,
        privilege_separated=privsep,
        extension_allowed=not policy.disallow_extension,
        ready=ready,
        message="Ready: RESURGAM can extend this token itself." if ready else " ".join(problems),
        **base,
    )


def target_lifetime_seconds(policy: TokenPolicy) -> int:
    """How far ahead an extension sets the expiry: the policy's maximum
    lifetime (minus the same clock margin as at creation), else 365 days."""
    if policy.max_lifetime_seconds is not None:
        return policy.max_lifetime_seconds - min(3600, policy.max_lifetime_seconds // 10)
    return DEFAULT_REQUIRED_LIFETIME_DAYS * _DAY


def extension_due(expires_at: datetime, policy: TokenPolicy, now: datetime) -> bool:
    """Due once less than a third of the target lifetime is left."""
    left = (expires_at - now).total_seconds()
    return left < target_lifetime_seconds(policy) * EXTEND_WHEN_LEFT_FRACTION


def extend_if_due(
    host: str, port: int, trust: TrustConfig, token: str, timeout: float, now: datetime | None = None
) -> tuple[datetime | None, bool]:
    """Extends the token when due. Returns (the server's expiry afterwards,
    whether it was extended). Raises `AutoExtendError` when auto-extend
    cannot work or PVE refuses."""
    now = now or datetime.now(UTC)
    status = check_auto_extend(host, port, trust, token, timeout)
    if not status.ready:
        raise AutoExtendError(status.message)
    assert status.expires_at is not None and status.token_id is not None
    if not extension_due(status.expires_at, status.policy, now):
        return status.expires_at, False
    new_expire = int(now.timestamp()) + target_lifetime_seconds(status.policy)
    if new_expire <= int(status.expires_at.timestamp()):
        return status.expires_at, False
    _data, error = request_json(
        "PUT",
        host,
        port,
        trust,
        token,
        _token_path(status.token_id),
        timeout,
        auth_scheme="PVEAPIToken",
        data={"expire": str(new_expire)},
    )
    if error is not None:
        raise AutoExtendError(f"PVE refused to extend the token: {error}")
    return datetime.fromtimestamp(new_expire, UTC), True
