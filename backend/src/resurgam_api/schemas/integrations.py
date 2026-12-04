from pydantic import BaseModel, Field


class OidcSettingsOut(BaseModel):
    issuer: str = Field(
        description="OIDC issuer URL in effect.",
    )
    client_id: str = Field(
        description="OIDC client ID in effect.",
    )
    redirect_uri: str = Field(
        description="Callback URL RESURGAM sends to the identity provider.",
    )
    enabled: bool = Field(
        description="Whether settings saved in RESURGAM are in effect (false = `.env` values apply).",
    )
    client_secret_configured: bool = Field(
        description="Whether a client secret is stored (the secret itself is never returned).",
    )
    source: str = Field(
        description="`database` (saved in RESURGAM) or `environment` (from the appliance's `.env`).",
    )


class UpdateOidcSettingsRequest(BaseModel):
    issuer: str = Field(
        description="OIDC issuer URL of the identity provider, e.g. `https://auth.example.com/application/o/resurgam/`. "
        "Its `/.well-known/openid-configuration` must be reachable from RESURGAM.",
    )
    client_id: str = Field(
        description="Client ID of the RESURGAM application registered at the identity provider.",
    )
    client_secret: str | None = Field(
        default=None,
        description="Client secret of that application. Required the first time (400 `client_secret_required`); omit "
        "later to keep the stored one. Stored encrypted, never returned.",
    )
    redirect_uri: str = Field(
        description="Callback URL registered at the identity provider: "
        "`https://<resurgam-host>/api/v1/auth/oidc/callback`.",
    )
    enabled: bool = Field(
        default=True,
        description="`true` (default): these settings are used for SSO login. `false`: they are kept but the OIDC values "
        "from the appliance's `.env` apply again.",
    )


class OidcDiscoveryTestRequest(BaseModel):
    issuer: str = Field(
        description="OIDC issuer URL to test; RESURGAM fetches `<issuer>/.well-known/openid-configuration`. Nothing is "
        "saved.",
    )


class OidcDiscoveryTestResponse(BaseModel):
    reachable: bool = Field(
        description="Whether the issuer's discovery document could be fetched and parsed.",
    )
    error: str | None = Field(
        default=None,
        description="Why not, if `reachable` is false.",
    )
