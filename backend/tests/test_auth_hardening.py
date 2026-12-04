"""Inputs that used to end in an HTTP 500 during the 0.3.3 function test
(2026-12-03): bcrypt 5 raises for input over 72 bytes (a long password, a
user session sent to a lab-agent endpoint), and the OIDC login without any
identity provider configured."""

import bcrypt
import pytest

from resurgam_api.auth.bcrypt_secrets import BCRYPT_MAX_BYTES, SecretTooLongError, check_secret, hash_secret

LONG = "p" * 80


def test_check_secret_uses_the_first_72_bytes_like_bcrypt_4():
    # A hash bcrypt 4 made of a long password covered only its first 72 bytes.
    old_hash = bcrypt.hashpw(LONG[:BCRYPT_MAX_BYTES].encode(), bcrypt.gensalt()).decode()
    assert check_secret(LONG, old_hash) is True
    assert check_secret("q" * 80, old_hash) is False


def test_check_secret_never_raises():
    assert check_secret("x", "not a bcrypt hash") is False
    assert check_secret("ä" * 100, hash_secret("short")) is False


def test_hash_secret_refuses_more_than_72_bytes():
    hash_secret("ä" * 36)  # 72 bytes in UTF-8
    with pytest.raises(SecretTooLongError):
        hash_secret("ä" * 37)


def _create_user(client, headers, password):
    return client.post(
        "/api/v1/users",
        json={"email": "long@example.com", "display_name": "Long", "password": password},
        headers=headers,
    )


def test_local_login_with_an_overlong_password_is_a_wrong_password(client, platform_admin_headers):
    assert _create_user(client, platform_admin_headers, "correct horse battery").status_code == 200
    response = client.post("/api/v1/auth/local-login", json={"email": "long@example.com", "password": LONG})
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"


def test_setting_an_overlong_password_is_refused(client, platform_admin_headers):
    response = _create_user(client, platform_admin_headers, LONG)
    assert response.status_code == 422
    assert response.json()["code"] == "password_too_long"


def test_breakglass_login_with_an_overlong_password_is_refused(client):
    response = client.post("/api/v1/auth/breakglass-login", json={"username": "admin", "password": LONG})
    assert response.status_code == 401


def test_lab_agent_endpoint_with_a_user_session_is_unauthorized(client, platform_admin_headers):
    created = client.post(
        "/api/v1/pve-clusters",
        json={
            "display_name": "Lab PVE",
            "host": "pve.lab.example",
            "port": 8006,
            "tls_trust_mode": "ca",
            "token_id": "resurgam@pve!resurgam",
            "token_secret": "d63e505a-e3ec-449a-9bc7-1da610d4ccde",
        },
        headers=platform_admin_headers,
    )
    assert created.status_code == 200, created.text
    token = client.post(
        f"/api/v1/pve-clusters/{created.json()['id']}/lab-agent-token", headers=platform_admin_headers
    ).json()["token"]

    # The platform admin's session is a JWT, far longer than 72 bytes.
    response = client.get("/api/v1/lab-agent/jobs", headers=platform_admin_headers)
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"
    assert client.get("/api/v1/lab-agent/jobs", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_oidc_login_without_configuration_redirects_to_the_login_page(client, monkeypatch):
    from resurgam_api.api.v1 import auth as auth_module
    from resurgam_api.auth.oidc import EffectiveOidcConfig

    monkeypatch.setattr(
        auth_module,
        "resolve_effective_oidc_config",
        lambda db, settings: EffectiveOidcConfig(
            issuer="", client_id="", client_secret="", redirect_uri="", source="environment"
        ),
    )
    response = client.get("/api/v1/auth/oidc/login", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].endswith("/login?oidc_error=oidc_not_configured")


def test_oidc_login_with_an_unreachable_provider_redirects_to_the_login_page(client, test_settings, monkeypatch):
    import httpx

    from resurgam_api.api.v1 import auth as auth_module
    from resurgam_api.auth.oidc import EffectiveOidcConfig

    monkeypatch.setattr(
        auth_module,
        "resolve_effective_oidc_config",
        lambda db, settings: EffectiveOidcConfig(
            issuer="https://idp.invalid/application/o/resurgam/",
            client_id="resurgam",
            client_secret="s",
            redirect_uri="https://resurgam.invalid/api/v1/auth/oidc/callback",
            source="environment",
        ),
    )

    class _Client:
        async def authorize_redirect(self, request, redirect_uri):
            raise httpx.ConnectError("no route to host")

    class _OAuth:
        authentik = _Client()

    monkeypatch.setattr(auth_module, "get_oauth_client", lambda config: _OAuth())
    response = client.get("/api/v1/auth/oidc/login", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].endswith("/login?oidc_error=oidc_unavailable")
