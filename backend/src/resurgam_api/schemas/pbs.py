from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from resurgam_api.models.pbs import ConnectionHealthStatus, TlsTrustMode
from resurgam_api.schemas.connectivity import (
    API_TOKEN_DEPRECATED_DESCRIPTION,
    TOKEN_ID_DESCRIPTION,
    TOKEN_SECRET_DESCRIPTION,
    TokenLoginCredentials,
    combined_token,
    resolve_token_input,
)

_PBS_TOKEN_ID_DESCRIPTION = TOKEN_ID_DESCRIPTION.format(
    example="resurgam@pbs!resurgam", gui="PBS", location="Configuration > Access Control > API Token"
)


class PbsInstanceCreateRequest(BaseModel):
    """Register a PBS instance. Give the API token either as `token_id` +
    `token_secret`, or as `credentials` (RESURGAM logs in once, creates its
    own token `<user>!resurgam` and grants it the required roles), or via
    the deprecated combined `api_token`. The UI runs `POST
    /pbs-instances/{id}/test-connection` right after creating.
    """

    display_name: str = Field(min_length=1, description="Name shown in RESURGAM, e.g. `PBS Zurich 1`.")
    location: str | None = Field(default=None, description="Optional site/location label, e.g. `DC1`.")
    host: str = Field(min_length=1, description="Host name or IP address of the PBS (no scheme, no port).")
    port: int = Field(default=8007, gt=0, le=65535, description="PBS API port, 1-65535 (PBS default 8007).")
    tls_trust_mode: TlsTrustMode = Field(
        description="`ca`: trust the system CA store. `fingerprint`: pin the certificate's SHA-256 fingerprint "
        "(needed for PBS's default self-signed certificate)."
    )
    tls_fingerprint_sha256: str | None = Field(
        default=None,
        description="Confirmed SHA-256 fingerprint (from `POST /pbs-instances/probe-tls`); required for "
        "`fingerprint` mode. Re-verified against the live host on save.",
    )
    token_id: str | None = Field(default=None, description=_PBS_TOKEN_ID_DESCRIPTION)
    token_secret: str | None = Field(default=None, description=TOKEN_SECRET_DESCRIPTION)
    token_expires_at: datetime | None = Field(
        default=None,
        description="When the API token given as `token_id` + `token_secret` expires (the date set in the PBS GUI), "
        "so RESURGAM can warn 30 and 7 days before. Empty = never expires. Ignored with `credentials`: RESURGAM then "
        "records the expiry of the token it creates.",
    )
    credentials: TokenLoginCredentials | None = Field(
        default=None,
        description="Credentials mode instead of a token: RESURGAM creates and stores its own token, the "
        "password is discarded.",
    )
    api_token: str | None = Field(
        default=None,
        json_schema_extra={"deprecated": True},
        description=API_TOKEN_DEPRECATED_DESCRIPTION.format(sep=":"),
    )

    @model_validator(mode="after")
    def _fingerprint_required_when_pinned(self) -> "PbsInstanceCreateRequest":
        if self.tls_trust_mode == TlsTrustMode.FINGERPRINT and not self.tls_fingerprint_sha256:
            raise ValueError("tls_fingerprint_sha256 is required when tls_trust_mode is 'fingerprint'")
        resolve_token_input(
            "pbs",
            token_id=self.token_id,
            token_secret=self.token_secret,
            api_token=self.api_token,
            has_credentials=self.credentials is not None,
            required=True,
        )
        return self

    def stored_token(self) -> str | None:
        """Combined token to store (`user@realm!name:secret`), or None in credentials mode."""
        return combined_token("pbs", token_id=self.token_id, token_secret=self.token_secret, api_token=self.api_token)


class PbsInstanceUpdateRequest(BaseModel):
    """Partial update -- an omitted field leaves the current value
    unchanged. There is no way to clear `location` back to null through
    this endpoint. Token fields: leave them out to keep the stored token;
    `token_secret` alone keeps the stored token ID, `token_id` alone keeps
    the stored secret; `credentials` makes RESURGAM create a new token. The
    token secret is never returned by any endpoint. The UI re-runs the
    connection test after a change to host, port, TLS or token.
    """

    display_name: str | None = Field(default=None, min_length=1, description="New display name.")
    location: str | None = Field(default=None, description="New site/location label.")
    host: str | None = Field(default=None, min_length=1, description="New host name or IP address.")
    port: int | None = Field(default=None, gt=0, le=65535, description="New API port, 1-65535.")
    tls_trust_mode: TlsTrustMode | None = Field(default=None, description="New TLS trust mode (`ca`/`fingerprint`).")
    tls_fingerprint_sha256: str | None = Field(
        default=None, description="New confirmed SHA-256 fingerprint; re-verified against the live host."
    )
    token_id: str | None = Field(default=None, description=_PBS_TOKEN_ID_DESCRIPTION + " Omit to keep the stored one.")
    token_secret: str | None = Field(
        default=None, description=TOKEN_SECRET_DESCRIPTION + " Omit (or leave blank) to keep the stored one."
    )
    token_expires_at: datetime | None = Field(
        default=None,
        description="When the stored API token expires (the date set in the PBS GUI); send null to say it never "
        "expires. Omit to keep the stored date -- except when a new token is given as `token_id` / `token_secret` "
        "without this field: the date is then cleared (unknown). Ignored with `credentials`: RESURGAM records the "
        "expiry of the token it creates.",
    )
    credentials: TokenLoginCredentials | None = Field(
        default=None, description="Let RESURGAM create a new token with these credentials (replaces the stored one)."
    )
    delete_replaced_token: bool = Field(
        default=False,
        description="With `credentials` (renewing the token): after the new token works, delete the token it replaces "
        "on the PBS server, if that token belongs to the same user and has another name. Leave false if the old "
        "token is also used elsewhere. The audit entry records whether the delete succeeded.",
    )
    api_token: str | None = Field(
        default=None,
        json_schema_extra={"deprecated": True},
        description=API_TOKEN_DEPRECATED_DESCRIPTION.format(sep=":"),
    )

    @model_validator(mode="after")
    def _token_fields_valid(self) -> "PbsInstanceUpdateRequest":
        resolve_token_input(
            "pbs",
            token_id=self.token_id,
            token_secret=self.token_secret,
            api_token=self.api_token,
            has_credentials=self.credentials is not None,
            required=False,
        )
        return self


class PbsInstanceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(
        description="ID in RESURGAM.",
    )
    display_name: str = Field(
        description="Name shown in RESURGAM.",
    )
    location: str | None = Field(
        description="Optional free-text location, e.g. `Datacenter A, rack 3`.",
    )
    host: str = Field(
        description="Host name or IP address RESURGAM connects to.",
    )
    port: int = Field(
        description="API port.",
    )
    tls_trust_mode: TlsTrustMode = Field(
        description="`ca` (system CA store) or `fingerprint` (pinned certificate).",
    )
    tls_fingerprint_sha256: str | None = Field(
        description="Pinned SHA-256 certificate fingerprint (`fingerprint` mode only).",
    )
    token_id: str | None = Field(
        default=None,
        description="ID of the stored API token (`user@realm!tokenname`), derived from the stored token. Not "
        "secret; the secret itself is never returned.",
    )
    api_token_expires_at: datetime | None = Field(
        default=None,
        description="When the stored API token expires: recorded when RESURGAM created the token, or entered for a "
        "token created by hand. Null = never expires or not known (a privilege-separated token cannot read its own "
        "expiry from the server). Alarms `api_token_expiring_*` start 30 days before.",
    )
    token_secret_set: bool = Field(
        default=True,
        description="False when no API token secret is stored -- typically a connection imported from a "
        "configuration backup (secrets are never exported). Such a connection reports `auth_failed` (secret not "
        "set) and is skipped by the Collector until the secret is entered via edit (`token_secret`).",
    )
    version: str | None = Field(
        description="Server version reported at the last successful connection test or heartbeat.",
    )
    last_health_check_at: datetime | None = Field(
        description="When the last connection check (test or heartbeat) ran -- the 'last heartbeat'."
    )
    last_health_status: ConnectionHealthStatus = Field(
        description="Classified result of the last connection check: ok, unreachable, tls_mismatch, auth_failed, "
        "missing_privileges, or unknown (never checked)."
    )
    last_collector_sync_at: datetime | None = Field(
        description="When the collector last synced this instance's inventory.",
    )
    server_timezone: str | None = Field(
        default=None,
        description="The PBS server's own timezone (IANA name, e.g. `Europe/Zurich`), read by every Collector "
        "sync. PBS prune rules count days and hours in this zone, so scheduled File Indexing uses it to pick the "
        "snapshot `keep-daily` will keep. Null until the first successful sync; read-only.",
    )
    disabled: bool = Field(
        description="Whether the entry is disabled in RESURGAM (skipped by the connection heartbeat).",
    )
    instant_recoveries_reading: list[str] = Field(
        default_factory=list,
        description=(
            "Datastores of this PBS that VMs run straight from right now (Instant Recovery, ADR 0030), one entry "
            "per running VM. While non-empty, stopping this PBS, its network or a datastore gives those VMs I/O "
            "errors. Read-only."
        ),
    )


DatastoreMaintenanceModeLiteral = Literal["read-only", "offline", "delete", "unmount", "s3-refresh"]


class DatastoreMaintenanceModeOut(BaseModel):
    mode: DatastoreMaintenanceModeLiteral | None = Field(
        description="PBS maintenance mode of the datastore, e.g. `read-only` or `offline`; null = not in maintenance."
    )
    message: str | None = Field(description="Message PBS shows while in maintenance; null if none.")


class SetDatastoreMaintenanceModeRequest(BaseModel):
    mode: DatastoreMaintenanceModeLiteral | None = Field(
        default=None, description="`read-only`, `offline`, or null to end maintenance mode."
    )
    message: str | None = Field(default=None, description="Shown by PBS while the datastore is in maintenance.")
    confirm_instant_recovery: bool = Field(
        default=False,
        description=(
            "Required (true) to set a maintenance mode while an Instant Recovery reads from this datastore "
            "(ADR 0030 §6): `offline` cuts the VM running from the backup off its disks. Without it the call is "
            "refused with 409 `instant_recovery_active`, listing the affected VMs."
        ),
    )


class DatastoreGcScheduleOut(BaseModel):
    gc_schedule: str | None = Field(
        description="PBS calendar event for the datastore's garbage collection, e.g. `daily`; null = no schedule."
    )


class SetDatastoreGcScheduleRequest(BaseModel):
    gc_schedule: str | None = Field(
        default=None,
        description=(
            "PBS calendar event for garbage collection on this datastore, e.g. `daily` or `sat 03:00`. "
            "`null`, an empty string or omitting it removes the schedule, so garbage collection only runs when "
            "started manually."
        ),
    )

    @model_validator(mode="after")
    def _blank_means_clear(self) -> "SetDatastoreGcScheduleRequest":
        if self.gc_schedule is not None and not self.gc_schedule.strip():
            self.gc_schedule = None
        elif self.gc_schedule is not None:
            self.gc_schedule = self.gc_schedule.strip()
        return self


class PbsCapabilitiesOut(BaseModel):
    """Whether the PBS instance's own configured token can actually
    read/write a given job category, computed live from `GET
    /access/permissions` -- never assumed (docs/adr/0023-backup-and-maintenance-job-administration,
    mirroring `pve.PveCapabilitiesOut`'s identical reasoning for PVE).
    """

    can_read: bool = Field(description="True if the PBS token holds every privilege needed to list this job category.")
    can_write: bool = Field(
        description="True if the PBS token holds every privilege needed to create, edit and delete jobs of this category."
    )
    missing_write_privileges: list[str] = Field(
        default_factory=list,
        description=(
            "PBS privileges (checked on path `/`) the token lacks for writing this job category, e.g. "
            '`["Datastore.Modify"]`. Empty when `can_write` is true. Grant these to the API token (or its user) '
            "in PBS under Configuration > Access Control > Permissions to enable editing."
        ),
    )


class PruneJobOut(BaseModel):
    id: str = Field(
        description="PBS prune job ID, e.g. `resurgam-<hex>` for jobs RESURGAM created.",
    )
    store: str = Field(
        description="Datastore the job prunes.",
    )
    schedule: str | None = Field(
        default=None,
        description="PBS calendar event, e.g. `daily`.",
    )
    ns: str | None = Field(
        default=None,
        description="Namespace the job prunes; null/empty = root.",
    )
    keep_last: int | None = Field(
        default=None,
        description="Retention (PBS `keep-last`): the N most recent backups; null = rule not used.",
    )
    keep_hourly: int | None = Field(
        default=None,
        description="Retention (PBS `keep-hourly`): one backup per hour for N hours; null = rule not used.",
    )
    keep_daily: int | None = Field(
        default=None,
        description="Retention (PBS `keep-daily`): one backup per day for N days; null = rule not used.",
    )
    keep_weekly: int | None = Field(
        default=None,
        description="Retention (PBS `keep-weekly`): one backup per week for N weeks; null = rule not used.",
    )
    keep_monthly: int | None = Field(
        default=None,
        description="Retention (PBS `keep-monthly`): one backup per month for N months; null = rule not used.",
    )
    keep_yearly: int | None = Field(
        default=None,
        description="Retention (PBS `keep-yearly`): one backup per year for N years; null = rule not used.",
    )
    disable: bool = Field(
        default=False,
        description="Whether the job's schedule is paused.",
    )
    comment: str | None = Field(
        default=None,
        description="Free-text comment from PBS.",
    )


class PruneJobCreateRequest(BaseModel):
    schedule: str | None = Field(
        default=None,
        description="PBS calendar event, e.g. `daily`, `21:00` or `sat 03:30`. PBS requires a schedule for prune jobs.",
    )
    ns: str | None = Field(
        default=None,
        description="Namespace on this datastore, e.g. `customer-a/prod`. Empty or unset = the root namespace. The job "
        "prunes this namespace.",
    )
    keep_last: int | None = Field(
        default=None,
        description="Retention (PBS prune option `keep-last`): keep the N most recent backups. Unset = this rule is not "
        "used.",
    )
    keep_hourly: int | None = Field(
        default=None,
        description="Retention (PBS prune option `keep-hourly`): keep the newest backup of each of the last N hours. "
        "Unset = this rule is not used.",
    )
    keep_daily: int | None = Field(
        default=None,
        description="Retention (PBS prune option `keep-daily`): keep the newest backup of each of the last N days. Unset "
        "= this rule is not used.",
    )
    keep_weekly: int | None = Field(
        default=None,
        description="Retention (PBS prune option `keep-weekly`): keep the newest backup of each of the last N weeks. "
        "Unset = this rule is not used.",
    )
    keep_monthly: int | None = Field(
        default=None,
        description="Retention (PBS prune option `keep-monthly`): keep the newest backup of each of the last N months. "
        "Unset = this rule is not used.",
    )
    keep_yearly: int | None = Field(
        default=None,
        description="Retention (PBS prune option `keep-yearly`): keep the newest backup of each of the last N years. "
        "Unset = this rule is not used.",
    )
    disable: bool = Field(
        default=False,
        description="Create the job paused: `true` = the schedule does not run until re-enabled. Default `false`.",
    )
    comment: str | None = Field(
        default=None,
        description="Free-text comment shown in PBS.",
    )


_CLEAR_HINT = "Omit to leave unchanged; send `null` (or an empty string) to remove the value on PBS."


class PruneJobUpdateRequest(BaseModel):
    """Partial update. An omitted field is left unchanged; a field sent as
    `null` (or `""`) is removed from the job on PBS via PBS's own `delete`
    parameter (`PUT /config/prune/{id}`, verified against the PBS API
    viewer). `schedule` cannot be removed -- PBS requires one for every
    prune job -- so `schedule: null` is rejected with 400. A body with no
    fields at all is rejected with 400 `no_changes`.
    """

    schedule: str | None = Field(
        default=None,
        description="PBS calendar event, e.g. `daily` or `21:00`. Required by PBS for prune jobs: cannot be cleared.",
    )
    ns: str | None = Field(default=None, description=f"Namespace to prune (empty = root). {_CLEAR_HINT}")
    keep_last: int | None = Field(default=None, ge=1, description=f"Keep the N most recent backups. {_CLEAR_HINT}")
    keep_hourly: int | None = Field(default=None, ge=1, description=f"Hourly backups to keep. {_CLEAR_HINT}")
    keep_daily: int | None = Field(default=None, ge=1, description=f"Daily backups to keep. {_CLEAR_HINT}")
    keep_weekly: int | None = Field(default=None, ge=1, description=f"Weekly backups to keep. {_CLEAR_HINT}")
    keep_monthly: int | None = Field(default=None, ge=1, description=f"Monthly backups to keep. {_CLEAR_HINT}")
    keep_yearly: int | None = Field(default=None, ge=1, description=f"Yearly backups to keep. {_CLEAR_HINT}")
    disable: bool | None = Field(
        default=None, description="True pauses the job's schedule, false re-enables it. `null` resets to PBS's default."
    )
    comment: str | None = Field(default=None, max_length=128, description=f"Free-text comment. {_CLEAR_HINT}")


class VerifyJobOut(BaseModel):
    """No `disable` field -- confirmed live 2026-09-27 that PBS's
    `/config/verify` schema rejects it outright on both create and
    update, unlike prune jobs (see `PruneJobOut`'s sibling, which
    genuinely has one).
    """

    id: str = Field(
        description="PBS verify job ID.",
    )
    store: str = Field(
        description="Datastore the job verifies.",
    )
    schedule: str | None = Field(
        default=None,
        description="PBS calendar event; null = manual only.",
    )
    ns: str | None = Field(
        default=None,
        description="Namespace the job verifies; null/empty = root.",
    )
    outdated_after: int | None = Field(
        default=None,
        description="Days after which a verification counts as outdated; null = never.",
    )
    ignore_verified: bool | None = Field(
        default=None,
        description="Whether already verified (not outdated) snapshots are skipped.",
    )
    comment: str | None = Field(
        default=None,
        description="Free-text comment from PBS.",
    )


class VerifyJobCreateRequest(BaseModel):
    schedule: str | None = Field(
        default=None,
        description="PBS calendar event, e.g. `daily`, `21:00` or `sat 03:30`. Unset = the job only runs when started "
        "manually.",
    )
    ns: str | None = Field(
        default=None,
        description="Namespace on this datastore, e.g. `customer-a/prod`. Empty or unset = the root namespace. The job "
        "verifies this namespace.",
    )
    outdated_after: int | None = Field(
        default=None,
        description="Days after which a snapshot's last verification counts as outdated and is verified again (only with "
        "`ignore_verified`). Unset = PBS default (never outdated).",
    )
    ignore_verified: bool | None = Field(
        default=None,
        description="`true`: skip snapshots that were already verified successfully (and are not outdated). Unset = PBS "
        "default.",
    )
    comment: str | None = Field(
        default=None,
        description="Free-text comment shown in PBS.",
    )


class VerifyJobUpdateRequest(BaseModel):
    """Partial update. An omitted field is left unchanged; a field sent as
    `null` (or `""`) is removed from the job on PBS via PBS's `delete`
    parameter (`PUT /config/verify/{id}`, verified against the PBS API
    viewer). Verify jobs have no `disable` flag on PBS -- clearing
    `schedule` turns the job into a manual-only (run on demand) job.
    """

    schedule: str | None = Field(
        default=None,
        description=f"PBS calendar event. {_CLEAR_HINT} Without a schedule the job only runs when started manually.",
    )
    ns: str | None = Field(default=None, description=f"Namespace to verify (empty = root). {_CLEAR_HINT}")
    outdated_after: int | None = Field(
        default=None, ge=0, description=f"Days after which a verification counts as outdated. {_CLEAR_HINT}"
    )
    ignore_verified: bool | None = Field(
        default=None, description="Skip snapshots whose verification is not outdated. `null` resets to PBS's default."
    )
    comment: str | None = Field(default=None, max_length=128, description=f"Free-text comment. {_CLEAR_HINT}")


class RemoteOut(BaseModel):
    """`password` is deliberately absent -- PBS never returns it (write-only
    on the wire) and RESURGAM never persists it either (docs/adr/0023-backup-and-maintenance-job-administration).
    """

    name: str = Field(
        description="Name of the remote on this PBS.",
    )
    host: str = Field(
        description="Host name or IP address of the other PBS.",
    )
    auth_id: str | None = Field(
        default=None,
        description="User or API token the remote logs in as.",
    )
    port: int | None = Field(
        default=None,
        description="API port of the other PBS; null = 8007.",
    )
    fingerprint: str | None = Field(
        default=None,
        description="Pinned SHA-256 certificate fingerprint of the other PBS, if set.",
    )
    comment: str | None = Field(
        default=None,
        description="Free-text comment from PBS.",
    )


class RemoteCreateRequest(BaseModel):
    name: str = Field(
        description="Name of the new remote on this PBS, e.g. `pbs-offsite`; sync jobs refer to it.",
    )
    host: str = Field(
        description="Host name or IP address of the other PBS, e.g. `192.168.10.25`.",
    )
    auth_id: str = Field(
        description="User or API token on the other PBS that sync jobs log in as, e.g. `sync@pbs` or `sync@pbs!pull`.",
    )
    password: str = Field(
        description="Password or token secret for `auth_id`. Passed to PBS only; RESURGAM never stores it.",
    )
    port: int | None = Field(
        default=None,
        description="API port of the other PBS. Unset = 8007.",
    )
    fingerprint: str | None = Field(
        default=None,
        description="SHA-256 fingerprint of the other PBS's certificate (`aa:bb:...`). Needed when its certificate is "
        "self-signed.",
    )
    comment: str | None = Field(
        default=None,
        description="Free-text comment shown in PBS.",
    )


class RemoteUpdateRequest(BaseModel):
    """Every field optional. `password`, if given, rotates the remote's
    stored credential on *that* server via a plain pass-through PUT --
    RESURGAM still never persists it (see `RemoteOut`).
    """

    host: str | None = Field(
        default=None,
        description="New host name or IP address of the other PBS. Omit to leave unchanged.",
    )
    auth_id: str | None = Field(
        default=None,
        description="New user or API token sync jobs log in as. Omit to leave unchanged.",
    )
    password: str | None = Field(
        default=None,
        description="New password or token secret for the remote (passed to PBS only, never stored by RESURGAM). Omit to "
        "keep the current one.",
    )
    port: int | None = Field(
        default=None,
        description="New API port. Omit to leave unchanged.",
    )
    fingerprint: str | None = Field(
        default=None,
        description="New SHA-256 certificate fingerprint. Omit to leave unchanged.",
    )
    comment: str | None = Field(
        default=None,
        description="New comment. Omit to leave unchanged.",
    )


class SyncJobOut(BaseModel):
    """No `disable` field -- confirmed live 2026-09-27 that PBS's
    `/config/sync` schema rejects it outright on both create and update.
    A sync job can only be removed entirely, not toggled off.
    """

    job_id: str = Field(
        description="PBS sync job ID.",
    )
    local_store: str = Field(
        description="Local datastore the job writes to.",
    )
    remote_store: str = Field(
        description="Source datastore the job pulls from.",
    )
    remote_name: str | None = Field(
        default=None,
        description="Remote the job pulls from; null = local sync on the same PBS.",
    )
    ns: str | None = Field(
        default=None,
        description="Local target namespace; null/empty = root.",
    )
    schedule: str | None = Field(
        default=None,
        description="PBS calendar event; null = manual only.",
    )
    remove_vanished: bool | None = Field(
        default=None,
        description="Whether snapshots that vanished on the source are deleted locally.",
    )
    owner: str | None = Field(
        default=None,
        description="PBS user or token that owns the synced backup groups.",
    )
    comment: str | None = Field(
        default=None,
        description="Free-text comment from PBS.",
    )


class SyncJobCreateRequest(BaseModel):
    remote_store: str = Field(
        description="Name of the source datastore to pull from (on the remote, or on this PBS for a local sync).",
    )
    remote_name: str | None = Field(
        default=None,
        description="Name of a remote configured on this PBS (`GET .../remotes`) to pull from. Unset = local sync from "
        "another datastore on the same PBS.",
    )
    ns: str | None = Field(
        default=None,
        description="Local target namespace the backups are written to. Empty or unset = the root namespace.",
    )
    schedule: str | None = Field(
        default=None,
        description="PBS calendar event, e.g. `daily`, `21:00` or `sat 03:30`. Unset = the job only runs when started "
        "manually.",
    )
    remove_vanished: bool | None = Field(
        default=None,
        description="`true`: delete local snapshots that no longer exist on the source. Unset = PBS default (off).",
    )
    owner: str | None = Field(
        default=None,
        description="PBS user or token that owns the synced backup groups, e.g. `root@pam`. Unset = PBS default "
        "(`root@pam`).",
    )
    comment: str | None = Field(
        default=None,
        description="Free-text comment shown in PBS.",
    )


class SyncJobUpdateRequest(BaseModel):
    """Partial update. An omitted field is left unchanged; a field sent as
    `null` (or `""`) is removed from the job on PBS via PBS's `delete`
    parameter (`PUT /config/sync/{id}`, verified against the PBS API
    viewer). `remote_store` cannot be removed (PBS requires it). PBS sync
    jobs have no `disable` flag; clearing `schedule` is PBS's own way to
    stop a sync job from running automatically -- it then only runs when
    started manually.
    """

    remote_store: str | None = Field(
        default=None, description="Datastore name on the remote PBS to pull from. Required by PBS: cannot be cleared."
    )
    remote_name: str | None = Field(
        default=None, description=f"Name of the configured PBS Remote to pull from. {_CLEAR_HINT}"
    )
    ns: str | None = Field(default=None, description=f"Local target namespace (empty = root). {_CLEAR_HINT}")
    schedule: str | None = Field(
        default=None,
        description=f"PBS calendar event. {_CLEAR_HINT} Without a schedule the job only runs when started manually.",
    )
    remove_vanished: bool | None = Field(
        default=None,
        description="Delete local snapshots that no longer exist on the remote. `null` resets to PBS's default (off).",
    )
    owner: str | None = Field(
        default=None, description=f"PBS user or token that owns the synced backups, e.g. `root@pam`. {_CLEAR_HINT}"
    )
    comment: str | None = Field(default=None, max_length=128, description=f"Free-text comment. {_CLEAR_HINT}")
