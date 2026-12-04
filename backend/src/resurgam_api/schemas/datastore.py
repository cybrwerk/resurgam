from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

DatastoreRoleLiteral = Literal["primary", "offsite"]


class RemoteDatastoreOut(BaseModel):
    name: str = Field(
        description="Datastore name on PBS.",
    )
    path: str | None = Field(
        description="Datastore path on the PBS host, if reported.",
    )
    comment: str | None = Field(
        description="Datastore comment from PBS.",
    )


class ImportDatastoreRequest(BaseModel):
    name: str = Field(
        description="Name of the datastore on the PBS instance, exactly as PBS reports it (see `GET "
        "/pbs-instances/{instance_id}/available-datastores`), e.g. `store1`.",
    )


class AssignCustomerRequest(BaseModel):
    customer_id: UUID = Field(
        description="ID of the customer that owns this datastore's backups (replaces any existing assignment). 400 "
        "`customer_not_found` if it does not exist.",
    )
    role: DatastoreRoleLiteral = Field(
        default="primary",
        description="`primary` (default): the customer's main backup copy; its VMs/CTs/hosts count for per-unit billing. "
        "`offsite`: a second copy (sync/DR target) -- counts for per-GB billing and as the offsite leg of "
        "3-2-1, but not again for per-unit billing.",
    )


class SetDatastoreEncryptionKeyRequest(BaseModel):
    """Deprecated (ADR 0031): the keyfile goes into the key store
    (`/encryption-keys`) by its fingerprint."""

    keyfile_content: str = Field(
        min_length=1,
        description=(
            "Full content (JSON) of the encryption keyfile the backups on this datastore were encrypted with. For "
            "backups made by PVE this is `/etc/pve/priv/storage/<STORAGE-ID>.enc` on a PVE node. Stored encrypted; "
            "never returned by this endpoint. Added to the key store by its fingerprint; uploading another key "
            "adds it next to the first. Password-protected keys are not supported yet."
        ),
    )


class DatastoreOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(description="RESURGAM's id of the datastore.")
    pbs_instance_id: UUID = Field(description="The PBS instance the datastore belongs to.")
    name: str = Field(description="The datastore's name on PBS.")
    path: str | None = Field(
        description="Path on the PBS host as PBS reports it. For an S3 datastore this is the local cache directory."
    )
    comment: str | None = Field(description="The datastore's comment on PBS, if any.")
    created_at: datetime = Field(description="When RESURGAM imported the datastore.")
    customer_id: UUID | None = Field(
        default=None, description="The customer the datastore is assigned to; null if none."
    )
    role: DatastoreRoleLiteral | None = Field(
        default=None,
        description="`primary` or `offsite` (a DR target: counts as offsite for 3-2-1, not counted for per-VM "
        "billing); null while unassigned.",
    )
    # Never the key content or even its secret reference -- matching PVE's
    # own write-only convention for a storage's encryption key (confirmed
    # live: PVE::Storage::Plugin::sensitive_properties never returns it via
    # any API read either). Just enough for the UI to show "configured" vs
    # "not configured" and offer set/clear actions.
    encryption_key_configured: bool = Field(
        default=False,
        description=(
            "Deprecated (ADR 0031): whether this datastore still has a key of its own from before the key store. "
            "The collector moves such keys into the key store, so this becomes false by itself. Use "
            "`key_fingerprints_in_use` and `keys_missing` instead."
        ),
    )
    key_fingerprints_in_use: list[str] = Field(
        default_factory=list,
        description=(
            "Every encryption key fingerprint used by a current backup in this datastore (ADR 0031), sorted. "
            "Empty when no backup is encrypted or the inventory has not been synced since this was added."
        ),
    )
    keys_missing: list[str] = Field(
        default_factory=list,
        description=(
            "Fingerprints from `key_fingerprints_in_use` that are not in the key store (`/encryption-keys`): the "
            "backups encrypted with them cannot be indexed, browsed or restored by RESURGAM until the key is uploaded."
        ),
    )
    encrypted_snapshot_count: int = Field(
        default=0,
        description="How many current backups in this datastore are client-side encrypted.",
    )
    removed_from_pbs_at: datetime | None = Field(
        default=None,
        description=(
            "When the Collector's automatic datastore discovery last found this datastore missing from PBS's "
            "datastore configuration (GET /config/datastore). Null while PBS still lists it. Nothing is deleted "
            "on removal -- customer assignment, inventory and usage history stay; the mark is cleared "
            "automatically if the datastore reappears on PBS. Removed datastores are skipped by the inventory sync."
        ),
    )
    backend_type: str | None = Field(
        default=None,
        description=(
            "PBS 4.x datastore backend (ADR 0033): `filesystem` or `s3`. Null until the Collector's datastore "
            "discovery has run once since RESURGAM 0.3.2. For `s3`, `path` is the local cache directory and the "
            "usage figures (GET /datastores/{id}/usage) describe that cache filesystem, not the bucket."
        ),
    )
    s3_endpoint_name: str | None = Field(
        default=None, description="S3 datastores only: the PBS S3 endpoint id the datastore uses (GET /s3-endpoints)."
    )
    s3_bucket: str | None = Field(default=None, description="S3 datastores only: the bucket on that endpoint.")
    s3_endpoint_host: str | None = Field(
        default=None,
        description="S3 datastores only: host name or IP of the endpoint, once the Collector has read the endpoint list.",
    )
    s3_offsite: bool | None = Field(
        default=None,
        description=(
            "S3 datastores only: whether backups here count as offsite for 3-2-1 -- true unless a platform admin "
            "marked the endpoint on-site (PUT /s3-endpoints/{id}/location). Null for filesystem datastores."
        ),
    )
