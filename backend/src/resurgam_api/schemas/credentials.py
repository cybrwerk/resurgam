from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class CredentialOut(BaseModel):
    """A PBS/PVE API token's `SecretReference`, never the decrypted value
    itself. Deliberately scoped to infra credentials only -- `mfa.py` also
    stores per-user TOTP secrets via `SecretReference`, which must never
    appear here (see `credentials.py`'s own query, which resolves rows
    *from* `PbsInstance`/`PveCluster`, not by listing every
    `SecretReference` row generically).
    """

    secret_reference_id: UUID = Field(description="ID of the stored secret; use it with POST /credentials/{id}/rotate.")
    description: str = Field(description="What the secret is for, e.g. \"API token for PVE cluster 'Primary PVE'\".")
    owner_type: str = Field(description="`pbs_instance` or `pve_cluster`: the connection that uses this token.")
    owner_id: UUID = Field(description="ID of that PBS instance or PVE cluster.")
    owner_label: str = Field(description="Display name of that PBS instance or PVE cluster.")
    created_at: datetime = Field(description="When the token was first stored.")
    last_rotated_at: datetime = Field(
        description="When this token's value was last set -- equal to created_at until the first rotation."
    )
    expires_at: datetime | None = Field(
        default=None,
        description="When the token expires (the connection's `api_token_expires_at`): recorded when RESURGAM created "
        "the token or entered by an admin; null = never expires or not known.",
    )


class RotateCredentialRequest(BaseModel):
    new_value: str = Field(
        min_length=1,
        description="The new API token in combined form: `user@realm!tokenname:secret` for PBS, "
        "`user@realm!tokenname=secret` for PVE. Replaces the stored value as-is (stored encrypted, not "
        "checked against the server -- run the instance's connection test afterwards). Never returned by any "
        "endpoint.",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="When the new token expires (the date set in the PVE/PBS GUI), so RESURGAM can warn 30 and 7 "
        "days before. Empty = never expires or not known; a rotation always replaces the stored date.",
    )
