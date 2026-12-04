from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class TotpEnrollResponse(BaseModel):
    secret: str = Field(
        description="Base32 TOTP secret to enter into the authenticator app (shown once).",
    )
    otpauth_uri: str = Field(
        description="The same secret as an `otpauth://totp/...` URI, for a QR code.",
    )


class TotpConfirmRequest(BaseModel):
    code: str = Field(
        description="Current 6-digit code from the authenticator app the secret from `POST /mfa/totp/enroll` was added "
        "to. A correct code activates TOTP for the account.",
    )


class WebauthnCredentialOut(BaseModel):
    id: UUID = Field(
        description="ID of the registered security key.",
    )
    nickname: str = Field(
        description="Name given to the key.",
    )
    created_at: datetime = Field(
        description="When the key was registered.",
    )


class MfaStatusOut(BaseModel):
    totp_enabled: bool = Field(
        description="Whether an authenticator app (TOTP) is active.",
    )
    webauthn_credentials: list[WebauthnCredentialOut] = Field(
        description="Registered security keys.",
    )
    recovery_codes_remaining: int = Field(
        description="Number of unused recovery codes.",
    )
    mfa_required: bool = Field(
        default=False,
        description="True when an administrator requires MFA for this account: the last authenticator app or "
        "security key cannot be removed, and a login without one goes through forced enrollment.",
    )


class RecoveryCodesOut(BaseModel):
    codes: list[str] = Field(
        description="The new one-time recovery codes. Shown only once; store them safely.",
    )


class WebauthnRegisterOptionsRequest(BaseModel):
    nickname: str = Field(
        description="Name for the new security key, shown in the key list, e.g. `YubiKey office`. Empty = `Security key`.",
    )


class WebauthnCeremonyOptionsOut(BaseModel):
    options: dict[str, Any] = Field(
        description="WebAuthn options (JSON) to pass to `navigator.credentials.create()`/`.get()`.",
    )
    ceremony_token: str = Field(
        description="Short-lived token to send back with the browser's response.",
    )


class WebauthnRegisterRequest(BaseModel):
    ceremony_token: str = Field(
        description="The `ceremony_token` from `POST /mfa/webauthn/register-options` (short-lived, bound to this account "
        "and challenge).",
    )
    credential: dict[str, Any] = Field(
        description="The browser's response to `navigator.credentials.create()` with the returned options, as WebAuthn "
        "JSON (`id`, `rawId`, `response`, `type`, ...).",
    )


class WebauthnAuthenticateOptionsRequest(BaseModel):
    challenge_token: str = Field(
        description="The `challenge_token` returned by `POST /auth/local-login`.",
    )


class WebauthnAuthenticateRequest(BaseModel):
    ceremony_token: str = Field(
        description="The `ceremony_token` from `POST /auth/mfa/webauthn/authenticate-options`.",
    )
    credential: dict[str, Any] = Field(
        description="The browser's response to `navigator.credentials.get()` with the returned options, as WebAuthn JSON "
        "(`id`, `rawId`, `response`, `type`, ...).",
    )
