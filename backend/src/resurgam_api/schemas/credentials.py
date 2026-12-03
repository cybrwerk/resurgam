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

    secret_reference_id: UUID = Field(
        description="ID of the stored credential (used to rotate it).",
    )
    description: str = Field(
        description="What the credential is for.",
    )
    owner_type: str = Field(
        description="`pbs_instance` or `pve_cluster`.",
    )
    owner_id: UUID = Field(
        description="ID of the PBS instance or PVE cluster.",
    )
    owner_label: str = Field(
        description="Display name of that PBS instance or PVE cluster.",
    )
    created_at: datetime = Field(
        description="When the credential was first stored.",
    )
    last_rotated_at: datetime = Field(
        description="When this token's value was last set -- equal to created_at until the first rotation."
    )


class RotateCredentialRequest(BaseModel):
    new_value: str = Field(
        description="The new API token in combined form: `user@realm!tokenname:secret` for PBS, "
        "`user@realm!tokenname=secret` for PVE. Replaces the stored value as-is (stored encrypted, not "
        "checked against the server -- run the instance's connection test afterwards).",
    )
