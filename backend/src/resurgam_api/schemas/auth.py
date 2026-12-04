from pydantic import BaseModel, Field

from resurgam_api.models.identity import ScopeType


class BreakglassLoginRequest(BaseModel):
    username: str = Field(
        description="Break-glass user name, as set in the appliance's `.env` (`BREAKGLASS_USERNAME`).",
    )
    password: str = Field(
        description="Break-glass password from the appliance's `.env`.",
    )


class BreakglassLoginResponse(BaseModel):
    access_token: str = Field(
        description="Session token (JWT); send it as `Authorization: Bearer <token>`.",
    )
    token_type: str = Field(
        default="bearer",
        description="Always `bearer`.",
    )
    expires_in: int = Field(
        description="Lifetime of the token in seconds.",
    )


class LocalLoginRequest(BaseModel):
    email: str = Field(
        description="E-mail address of the local account, e.g. `admin@example.com`.",
    )
    password: str = Field(
        description="The account's local password.",
    )


class LocalLoginResponse(BaseModel):
    """Exactly one of three outcomes: a real session (`access_token`), a
    hand-off to the MFA step (`mfa_required=True`, `challenge_token`), or --
    when an administrator made MFA mandatory and the account has no second
    factor yet -- forced enrollment (`mfa_enrollment_required=True`,
    `enrollment_token`).
    """

    mfa_required: bool = Field(description="True: verify a second factor with `challenge_token` next.")
    access_token: str | None = Field(default=None, description="The session token, when no further step is needed.")
    token_type: str = Field(
        default="bearer",
        description="Always `bearer`.",
    )
    expires_in: int | None = Field(
        default=None, description="Lifetime in seconds of `access_token` (or of `enrollment_token`)."
    )
    challenge_token: str | None = Field(
        default=None, description="Short-lived token for the /auth/mfa/verify-* and WebAuthn authenticate calls."
    )
    available_methods: list[str] = Field(
        default=[], description="Second factors the account can use: `totp`, `webauthn`, `recovery_code`."
    )
    mfa_enrollment_required: bool = Field(
        default=False,
        description="True: an administrator requires MFA and the account has none yet. Use `enrollment_token` as "
        "the Bearer token for /mfa/totp/enroll + /mfa/totp/confirm or /mfa/webauthn/register-options + "
        "/mfa/webauthn/register (optionally /mfa/recovery-codes/generate), then exchange it for a session with "
        "POST /auth/mfa/enrollment/complete. It reaches no other endpoint.",
    )
    enrollment_token: str | None = Field(
        default=None, description="The enrollment token when `mfa_enrollment_required` is true."
    )


class MfaEnrollmentCompleteRequest(BaseModel):
    enrollment_token: str = Field(description="The `enrollment_token` from POST /auth/local-login.")


class VerifyTotpRequest(BaseModel):
    challenge_token: str = Field(
        description="The `challenge_token` returned by `POST /auth/local-login` (valid for a few minutes).",
    )
    code: str = Field(
        description="Current 6-digit code from the authenticator app.",
    )


class VerifyRecoveryCodeRequest(BaseModel):
    challenge_token: str = Field(
        description="The `challenge_token` returned by `POST /auth/local-login` (valid for a few minutes).",
    )
    code: str = Field(
        description="One unused recovery code; it is used up by this login.",
    )


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(
        description="The account's current password; checked first.",
    )
    new_password: str = Field(
        description="The new password; replaces the current one immediately.",
    )


class RoleAssignmentOut(BaseModel):
    role: str = Field(
        description="Role key: `viewer`, `backup_operator`, `restore_operator`, `customer_admin`, `auditor` or "
        "`platform_admin`.",
    )
    scope_type: ScopeType = Field(
        description="Where the role applies: `global`, `customer`, `pbs_instance`, `datastore` or `pve_cluster`.",
    )
    scope_id: str | None = Field(
        default=None,
        description="ID of the scoped object; null for `global`.",
    )


class WhoAmIResponse(BaseModel):
    user_id: str = Field(
        description="ID of the authenticated user.",
    )
    email: str = Field(
        description="The user's e-mail address.",
    )
    display_name: str = Field(
        description="The user's display name.",
    )
    is_breakglass: bool = Field(
        description="Whether this is the break-glass account from the appliance's `.env`.",
    )
    api_token_id: str | None = Field(
        default=None,
        description=(
            "Set when this request was authenticated with a personal API token instead of a login session: "
            "the token's id. `assignments` then lists only the roles the token grants (and the user still holds)."
        ),
    )
    assignments: list[RoleAssignmentOut] = Field(
        description="Every role the caller holds, with its scope.",
    )
