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

_PVE_TOKEN_ID_DESCRIPTION = TOKEN_ID_DESCRIPTION.format(
    example="resurgam@pve!resurgam", gui="PVE", location="Datacenter > Permissions > API Tokens"
)

_UPLINK_VLAN_DESCRIPTION = (
    "Optional 802.1Q VLAN tag (1-4094) for the probe appliance's uplink NIC, sent to PVE as `tag=` on the netX "
    "device. `null` = untagged. The bridge must carry that VLAN (VLAN-aware Linux bridge, OVS bridge, or PVE's "
    "traditional VLAN method on a bridge with a physical port) -- the lab readiness check reports it."
)
_UPLINK_IP_MODE_DESCRIPTION = (
    "How the probe appliance's uplink gets its IPv4 address: `dhcp` (default -- the uplink bridge's LAN hands one "
    "out) or `static_range` (RESURGAM gives every active lab run its own address from range start..end, with the "
    "prefix length, gateway and DNS servers below, via cloud-init). Static needs all of those fields."
)
_UPLINK_RANGE_START_DESCRIPTION = "First IPv4 address RESURGAM may hand out (static_range only), e.g. `192.168.10.50`."
_UPLINK_RANGE_END_DESCRIPTION = (
    "Last IPv4 address RESURGAM may hand out (static_range only); same subnet as the start, not before it. One "
    "address per active lab run (kept until the run is cleaned up)."
)
_UPLINK_PREFIX_DESCRIPTION = "Subnet prefix length of the uplink network (static_range only), 8-30, e.g. `24`."
_UPLINK_GATEWAY_DESCRIPTION = (
    "Default gateway of the uplink network (static_range only); inside the subnet, outside the range."
)
# The name ends up in comments of files RESURGAM writes onto nodes (the lab
# agent's env file, the pairing script): a line break there would start a
# new shell line.
_DISPLAY_NAME_PATTERN = r"^[^\x00-\x1f\x7f]+$"

_UPLINK_DNS_DESCRIPTION = (
    "1-3 IPv4 DNS servers for the probe appliance (static_range only; required there so it can resolve the "
    "RESURGAM backend's host name). Sent to PVE as cloud-init `nameserver`."
)

_ALLOWED_TARGET_STORAGES_DESCRIPTION = (
    "Optional list of PVE storage IDs (e.g. `local-lvm`) a restore on this cluster may write to. A restore plan "
    "(full restore or Instant Recovery) whose `target_storage` is not on the list fails its `storage_capacity` "
    "check. `null` or an empty list = every storage is allowed. Included in config backups."
)
_RESTORE_NETWORK_RULES_DESCRIPTION = (
    "How restore checks classify this cluster's bridges, as a JSON object: "
    '`{"production_bridges": ["vmbr0"], "safe_bridges": ["vmbr9"], "default_bridge": "vmbr9"}`. A restore plan '
    "with network mode `custom` on a production bridge, or on a bridge in neither list, needs an explicit "
    "network-danger acknowledgment; a safe bridge passes. `default_bridge` is pre-filled by the Restore Center. "
    "`null` (not configured) means no bridge is ever treated as safe."
)
_REQUIRE_RESTORE_APPROVAL_DESCRIPTION = (
    "Four-eyes rule: if `true`, every restore plan and disk mount on this cluster needs approval from a second "
    "operator (never the plan's creator) before it can run."
)
_LINKED_PBS_INSTANCE_IDS_DESCRIPTION = (
    "IDs of the PBS instances this cluster restores from. Used by the restore pre-check `pbs_storage_visibility`: "
    "an unlinked PBS gives a warning. Unknown IDs are rejected with 400 `pbs_instance_not_found`."
)
_IS_LAB_COMPUTE_DESCRIPTION = (
    "Whether this cluster may run Recovery Lab runs, disk mounts and lab-agent jobs (several clusters can be lab "
    "compute at once)."
)
_LAB_SDN_ZONE_DESCRIPTION = (
    "Name of an SDN zone that already exists in PVE (e.g. a VLAN/VXLAN/EVPN zone spanning the cluster) that lab "
    "runs use for their isolated networks. `null` = RESURGAM creates and uses its own Simple zone, which forces "
    "all members of a lab run onto one node."
)
_LAB_TEMPLATE_VMID_DESCRIPTION = (
    "VMID of the PVE template VM cloned as the probe appliance for every lab run on this cluster, e.g. `9000`. "
    "No default: lab runs cannot start until it is set (the Lab Compute wizard sets it after building the template)."
)
_LAB_SNIPPET_STORAGE_DESCRIPTION = (
    "A PVE storage with content type `snippets` (e.g. `local`) that resurgam-lab-agent writes each run's probe "
    "appliance cloud-init config to -- required before a run's appliance can ever report back."
)
_LAB_UPLINK_BRIDGE_DESCRIPTION = (
    "An existing, already-connected PVE bridge (e.g. `vmbr0`) for the probe appliance's own uplink NIC -- PVE "
    "never provisions a subnet on the isolated Lab VNet itself; the appliance is dual-homed and reaches the "
    "backend via this bridge."
)


class PveClusterCreateRequest(BaseModel):
    """Register a PVE cluster. Give the API token either as `token_id` +
    `token_secret`, or as `credentials` (RESURGAM logs in once, creates its
    own token `<user>!resurgam`, creates/updates the role `RESURGAM` and
    grants it to the token at `/`), or via the deprecated combined
    `api_token`. The UI runs `POST /pve-clusters/{id}/test-connection` right
    after creating.
    """

    display_name: str = Field(
        min_length=1,
        pattern=_DISPLAY_NAME_PATTERN,
        description="Name shown in RESURGAM, e.g. `PVE Cluster Zurich`. One line: no control characters "
        "(line breaks, tabs).",
    )
    host: str = Field(min_length=1, description="Host name or IP address of any PVE node (no scheme, no port).")
    port: int = Field(default=8006, gt=0, le=65535, description="PVE API port, 1-65535 (PVE default 8006).")
    tls_trust_mode: TlsTrustMode = Field(
        description="`ca`: trust the system CA store. `fingerprint`: pin the certificate's SHA-256 fingerprint "
        "(needed for PVE's default self-signed certificate)."
    )
    tls_fingerprint_sha256: str | None = Field(
        default=None,
        description="Confirmed SHA-256 fingerprint (from `POST /pve-clusters/probe-tls`); required for "
        "`fingerprint` mode. Re-verified against the live host on save.",
    )
    token_id: str | None = Field(default=None, description=_PVE_TOKEN_ID_DESCRIPTION)
    token_secret: str | None = Field(default=None, description=TOKEN_SECRET_DESCRIPTION)
    token_expires_at: datetime | None = Field(
        default=None,
        description="When the API token given as `token_id` + `token_secret` expires (the date set in the PVE GUI), "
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
        description=API_TOKEN_DEPRECATED_DESCRIPTION.format(sep="="),
    )
    allowed_target_storages: list[str] | None = Field(default=None, description=_ALLOWED_TARGET_STORAGES_DESCRIPTION)
    restore_network_rules: dict | None = Field(default=None, description=_RESTORE_NETWORK_RULES_DESCRIPTION)
    require_restore_approval: bool = Field(default=False, description=_REQUIRE_RESTORE_APPROVAL_DESCRIPTION)
    linked_pbs_instance_ids: list[UUID] = Field(default_factory=list, description=_LINKED_PBS_INSTANCE_IDS_DESCRIPTION)
    linked_datastore_ids: list[UUID] = Field(
        default_factory=list,
        description=(
            "Datastores whose backups actually come from this cluster, used only to "
            "resolve real workload/guest names when a backup group's PBS notes are "
            "empty -- distinct from linked_pbs_instance_ids, which governs restore "
            "capability, not name resolution."
        ),
    )
    is_lab_compute: bool = Field(default=False, description=_IS_LAB_COMPUTE_DESCRIPTION)
    lab_sdn_zone_name: str | None = Field(default=None, description=_LAB_SDN_ZONE_DESCRIPTION)
    lab_appliance_template_vmid: int | None = Field(default=None, description=_LAB_TEMPLATE_VMID_DESCRIPTION)
    lab_snippet_storage_id: str | None = Field(default=None, description=_LAB_SNIPPET_STORAGE_DESCRIPTION)
    lab_appliance_uplink_bridge: str | None = Field(default=None, description=_LAB_UPLINK_BRIDGE_DESCRIPTION)
    lab_appliance_uplink_vlan_tag: int | None = Field(default=None, ge=1, le=4094, description=_UPLINK_VLAN_DESCRIPTION)
    lab_appliance_uplink_ip_mode: Literal["dhcp", "static_range"] = Field(
        default="dhcp", description=_UPLINK_IP_MODE_DESCRIPTION
    )
    lab_appliance_uplink_ip_range_start: str | None = Field(
        default=None, max_length=45, description=_UPLINK_RANGE_START_DESCRIPTION
    )
    lab_appliance_uplink_ip_range_end: str | None = Field(
        default=None, max_length=45, description=_UPLINK_RANGE_END_DESCRIPTION
    )
    lab_appliance_uplink_ip_prefix_length: int | None = Field(
        default=None, ge=8, le=30, description=_UPLINK_PREFIX_DESCRIPTION
    )
    lab_appliance_uplink_gateway: str | None = Field(
        default=None, max_length=45, description=_UPLINK_GATEWAY_DESCRIPTION
    )
    lab_appliance_uplink_dns_servers: list[str] = Field(
        default_factory=list, max_length=3, description=_UPLINK_DNS_DESCRIPTION
    )

    @model_validator(mode="after")
    def _fingerprint_required_when_pinned(self) -> "PveClusterCreateRequest":
        if self.tls_trust_mode == TlsTrustMode.FINGERPRINT and not self.tls_fingerprint_sha256:
            raise ValueError("tls_fingerprint_sha256 is required when tls_trust_mode is 'fingerprint'")
        resolve_token_input(
            "pve",
            token_id=self.token_id,
            token_secret=self.token_secret,
            api_token=self.api_token,
            has_credentials=self.credentials is not None,
            required=True,
        )
        return self

    def stored_token(self) -> str | None:
        """Combined token to store (`user@realm!name=secret`), or None in credentials mode."""
        return combined_token("pve", token_id=self.token_id, token_secret=self.token_secret, api_token=self.api_token)


class PveClusterUpdateRequest(BaseModel):
    """Partial update — an omitted field leaves the current value
    unchanged. Token fields: leave them out to keep the stored token;
    `token_secret` alone keeps the stored token ID, `token_id` alone keeps
    the stored secret; `credentials` makes RESURGAM create a new token.
    `linked_pbs_instance_ids`/`linked_datastore_ids`, if given,
    each *replace* their own full set of links (not a merge) — omit
    either entirely to leave that link set untouched. The UI re-runs the
    connection test after a change to host, port, TLS or token.
    """

    display_name: str | None = Field(
        default=None,
        min_length=1,
        pattern=_DISPLAY_NAME_PATTERN,
        description="New display name. One line: no control characters (line breaks, tabs).",
    )
    host: str | None = Field(default=None, min_length=1, description="New host name or IP address.")
    port: int | None = Field(default=None, gt=0, le=65535, description="New API port, 1-65535.")
    tls_trust_mode: TlsTrustMode | None = Field(default=None, description="New TLS trust mode (`ca`/`fingerprint`).")
    tls_fingerprint_sha256: str | None = Field(
        default=None, description="New confirmed SHA-256 fingerprint; re-verified against the live host."
    )
    token_id: str | None = Field(default=None, description=_PVE_TOKEN_ID_DESCRIPTION + " Omit to keep the stored one.")
    token_secret: str | None = Field(
        default=None, description=TOKEN_SECRET_DESCRIPTION + " Omit (or leave blank) to keep the stored one."
    )
    token_expires_at: datetime | None = Field(
        default=None,
        description="When the stored API token expires (the date set in the PVE GUI); send null to say it never "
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
        "on the PVE server, if that token belongs to the same user and has another name. Leave false if the old "
        "token is also used elsewhere. The audit entry records whether the delete succeeded.",
    )
    api_token: str | None = Field(
        default=None,
        json_schema_extra={"deprecated": True},
        description=API_TOKEN_DEPRECATED_DESCRIPTION.format(sep="="),
    )
    allowed_target_storages: list[str] | None = Field(
        default=None, description=_ALLOWED_TARGET_STORAGES_DESCRIPTION + " Omit (or send `null`) to leave unchanged."
    )
    restore_network_rules: dict | None = Field(
        default=None, description=_RESTORE_NETWORK_RULES_DESCRIPTION + " Omit (or send `null`) to leave unchanged."
    )
    require_restore_approval: bool | None = Field(
        default=None, description=_REQUIRE_RESTORE_APPROVAL_DESCRIPTION + " Omit to leave unchanged."
    )
    instant_recovery_enabled: bool | None = Field(
        default=None,
        description=(
            "Allow Instant Recovery on this cluster (ADR 0030): restore plans with `method=instant` run a VM "
            "straight from its PBS backup through the cluster's paired resurgam-lab-agent. Omit to leave unchanged."
        ),
    )
    instant_recovery_alarm_hours: int | None = Field(
        default=None,
        ge=1,
        le=720,
        description="Hours a VM may run from its backup before an alarm asks to move or discard it (default 24).",
    )
    linked_pbs_instance_ids: list[UUID] | None = Field(
        default=None,
        description=_LINKED_PBS_INSTANCE_IDS_DESCRIPTION
        + " Replaces the full set when given; omit to leave unchanged.",
    )
    linked_datastore_ids: list[UUID] | None = Field(
        default=None,
        description=(
            "Datastores whose backups actually come from this cluster, used only to "
            "resolve real workload/guest names when a backup group's PBS notes are "
            "empty. Replaces the full set when given; omit to leave unchanged."
        ),
    )
    is_lab_compute: bool | None = Field(
        default=None, description=_IS_LAB_COMPUTE_DESCRIPTION + " Omit to leave unchanged."
    )
    lab_sdn_zone_name: str | None = Field(
        default=None,
        description=_LAB_SDN_ZONE_DESCRIPTION
        + " Send `null` to go back to the auto-created zone; omit to leave unchanged.",
    )
    lab_appliance_template_vmid: int | None = Field(
        default=None, description=_LAB_TEMPLATE_VMID_DESCRIPTION + " Send `null` to clear; omit to leave unchanged."
    )
    lab_snippet_storage_id: str | None = Field(
        default=None, description=_LAB_SNIPPET_STORAGE_DESCRIPTION + " Send `null` to clear; omit to leave unchanged."
    )
    lab_appliance_uplink_bridge: str | None = Field(
        default=None, description=_LAB_UPLINK_BRIDGE_DESCRIPTION + " Send `null` to clear; omit to leave unchanged."
    )
    lab_appliance_uplink_vlan_tag: int | None = Field(
        default=None, ge=1, le=4094, description=_UPLINK_VLAN_DESCRIPTION + " Send `null` to remove the tag."
    )
    lab_appliance_uplink_ip_mode: Literal["dhcp", "static_range"] | None = Field(
        default=None, description=_UPLINK_IP_MODE_DESCRIPTION + " Omit to leave unchanged."
    )
    lab_appliance_uplink_ip_range_start: str | None = Field(
        default=None, max_length=45, description=_UPLINK_RANGE_START_DESCRIPTION
    )
    lab_appliance_uplink_ip_range_end: str | None = Field(
        default=None, max_length=45, description=_UPLINK_RANGE_END_DESCRIPTION
    )
    lab_appliance_uplink_ip_prefix_length: int | None = Field(
        default=None, ge=8, le=30, description=_UPLINK_PREFIX_DESCRIPTION
    )
    lab_appliance_uplink_gateway: str | None = Field(
        default=None, max_length=45, description=_UPLINK_GATEWAY_DESCRIPTION
    )
    lab_appliance_uplink_dns_servers: list[str] | None = Field(
        default=None, max_length=3, description=_UPLINK_DNS_DESCRIPTION + " Omit to leave unchanged."
    )

    @model_validator(mode="after")
    def _token_fields_valid(self) -> "PveClusterUpdateRequest":
        resolve_token_input(
            "pve",
            token_id=self.token_id,
            token_secret=self.token_secret,
            api_token=self.api_token,
            has_credentials=self.credentials is not None,
            required=False,
        )
        return self


class PveClusterOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(
        description="ID in RESURGAM.",
    )
    display_name: str = Field(
        description="Name shown in RESURGAM.",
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
    allowed_target_storages: list[str] | None = Field(
        description=_ALLOWED_TARGET_STORAGES_DESCRIPTION,
    )
    restore_network_rules: dict | None = Field(
        description=_RESTORE_NETWORK_RULES_DESCRIPTION,
    )
    require_restore_approval: bool = Field(
        description=_REQUIRE_RESTORE_APPROVAL_DESCRIPTION,
    )
    instant_recovery_enabled: bool = Field(
        default=False,
        description="Whether restore plans on this cluster may use Instant Recovery (`method=instant`, ADR 0030).",
    )
    instant_recovery_alarm_hours: int = Field(
        default=24, description="Hours a VM may run from its backup before the `instant_recovery_running_long` alarm."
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
    api_token_auto_extend: bool = Field(
        default=False,
        description="RESURGAM extends this token's expiry itself (PUT /pve-clusters/{id}/token-auto-extend): checked "
        "at most every 12 hours, extended once less than a third of its lifetime is left.",
    )
    api_token_auto_extend_checked_at: datetime | None = Field(
        default=None, description="When auto-extend last checked the token."
    )
    api_token_auto_extend_error: str | None = Field(
        default=None,
        description="Why the last auto-extend check failed (raises the `api_token_auto_extend_failed` alarm); null "
        "when it worked.",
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
    disabled: bool = Field(
        description="Whether the entry is disabled in RESURGAM (skipped by the connection heartbeat).",
    )
    linked_pbs_instance_ids: list[UUID] = Field(
        description=_LINKED_PBS_INSTANCE_IDS_DESCRIPTION,
    )
    linked_datastore_ids: list[UUID] = Field(
        description=(
            "Datastores linked to this cluster for workload-name resolution provenance "
            "(see linked_pbs_instance_ids for the separate restore-capability link)."
        )
    )
    is_lab_compute: bool = Field(
        description=_IS_LAB_COMPUTE_DESCRIPTION,
    )
    lab_sdn_zone_name: str | None = Field(
        description=_LAB_SDN_ZONE_DESCRIPTION,
    )
    lab_appliance_template_vmid: int | None = Field(
        description=_LAB_TEMPLATE_VMID_DESCRIPTION,
    )
    lab_snippet_storage_id: str | None = Field(
        default=None,
        description="A PVE storage (content type 'snippets') resurgam-lab-agent writes each run's probe appliance cloud-init config to -- required before a run's appliance can ever report back.",
    )
    lab_appliance_uplink_bridge: str | None = Field(
        default=None,
        description="An existing, already-connected PVE bridge (e.g. 'vmbr0') for the probe appliance's own uplink NIC -- PVE never provisions a subnet on the isolated Lab VNet itself; the appliance is dual-homed and reaches the backend via this bridge.",
    )
    lab_appliance_uplink_vlan_tag: int | None = Field(default=None, description=_UPLINK_VLAN_DESCRIPTION)
    lab_appliance_uplink_ip_mode: Literal["dhcp", "static_range"] = Field(
        default="dhcp", description=_UPLINK_IP_MODE_DESCRIPTION
    )
    lab_appliance_uplink_ip_range_start: str | None = Field(default=None, description=_UPLINK_RANGE_START_DESCRIPTION)
    lab_appliance_uplink_ip_range_end: str | None = Field(default=None, description=_UPLINK_RANGE_END_DESCRIPTION)
    lab_appliance_uplink_ip_prefix_length: int | None = Field(default=None, description=_UPLINK_PREFIX_DESCRIPTION)
    lab_appliance_uplink_gateway: str | None = Field(default=None, description=_UPLINK_GATEWAY_DESCRIPTION)
    lab_appliance_uplink_dns_servers: list[str] = Field(default_factory=list, description=_UPLINK_DNS_DESCRIPTION)
    lab_agent_node: str | None = Field(
        default=None,
        description="The node the lab agent was paired on with a one-time code (ADR 0027) -- where agent-run "
        "template builds happen. `null` when no agent was paired (an SSH or manual install also leaves it unset).",
    )
    lab_agent_last_seen_at: datetime | None = Field(
        default=None,
        description="When resurgam-lab-agent last authenticated with this cluster's agent token (any /lab-agent/* "
        "call, recorded at 30-second resolution); `null` if it never checked in. See "
        "`GET /pve-clusters/{id}/lab-readiness` for the full Lab Compute checklist.",
    )


class TokenAutoExtendCheckOut(BaseModel):
    """Whether RESURGAM can extend this cluster's API token itself (ADR 0037 §5)."""

    ready: bool = Field(description="True when auto-extend can work: everything below is in place.")
    message: str = Field(description="What is missing, or that it is ready.")
    token_id: str | None = Field(description="The stored token's ID (`user@realm!tokenname`).")
    can_read_own_token: bool = Field(
        description="The token may read its own entry on PVE -- it has `User.Modify` on a group of its user."
    )
    expires_at: datetime | None = Field(
        description="The token's expiry as PVE has it (null = never, or not readable). When readable, RESURGAM "
        "also stores it as the cluster's `api_token_expires_at`."
    )
    privilege_separated: bool | None = Field(
        description="Whether the token is privilege-separated; required (without it PVE demands admin rights)."
    )
    extension_allowed: bool = Field(
        description="False when the datacenter token policy forbids extending tokens (`disallow-expiry-extension`)."
    )
    max_lifetime_seconds: int | None = Field(
        description="The policy's maximum token lifetime; an extension sets the expiry this far ahead (minus up to an "
        "hour), else 365 days."
    )
    setup_commands: list[str] = Field(
        description="`pveum` commands (root on a PVE node) that give the token the one right it needs: its user in a "
        "group of its own and `User.Modify` on that group. The user must be a dedicated service account."
    )


class TokenAutoExtendRequest(BaseModel):
    enabled: bool = Field(
        description="Switch auto-extend on or off. Switching on checks first and fails with "
        "`token_auto_extend_not_ready` (422, details: message and setup commands) if the token cannot extend itself."
    )


class PveNodeOut(BaseModel):
    node: str = Field(
        description="Node name, e.g. `pve1`.",
    )
    status: str | None = Field(
        default=None,
        description="`online` or `offline`, as PVE reports it.",
    )
    cpu: float | None = Field(
        default=None,
        description="Current CPU usage as a fraction (0.0-1.0).",
    )
    maxmem: int | None = Field(
        default=None,
        description="Total memory in bytes.",
    )
    uptime: int | None = Field(
        default=None,
        description="Uptime in seconds.",
    )


class PveStorageOut(BaseModel):
    storage: str = Field(
        description="Storage ID, e.g. `local-lvm`.",
    )
    type: str = Field(
        description="Storage type, e.g. `lvmthin`, `dir`, `zfspool`, `pbs`.",
    )
    content: list[str] = Field(
        description="Content types the storage accepts, e.g. `images`, `rootdir`, `backup`, `snippets`.",
    )
    active: bool | None = Field(
        default=None,
        description="Whether the storage is active on this node.",
    )
    shared: bool | None = Field(
        default=None,
        description="Whether the storage is shared between nodes.",
    )
    avail_bytes: int | None = Field(
        default=None,
        description="Free space in bytes.",
    )
    used_bytes: int | None = Field(
        default=None,
        description="Used space in bytes.",
    )
    total_bytes: int | None = Field(
        default=None,
        description="Total size in bytes.",
    )
    pbs_server: str | None = Field(
        default=None,
        description="For `pbs` storages: the PBS host it points to.",
    )
    pbs_datastore: str | None = Field(
        default=None,
        description="For `pbs` storages: the PBS datastore.",
    )
    pbs_namespace: str | None = Field(
        default=None,
        description="For `pbs` storages: the PBS namespace (empty = root).",
    )


class PveGuestOut(BaseModel):
    vmid: int = Field(
        description="VMID.",
    )
    node: str = Field(
        description="Node the guest is on.",
    )
    guest_type: str = Field(
        description="`qemu` (VM) or `lxc` (container).",
    )
    name: str | None = Field(
        default=None,
        description="Guest name.",
    )
    status: str | None = Field(
        default=None,
        description="Power state, e.g. `running` or `stopped`.",
    )


class PvePoolOut(BaseModel):
    poolid: str = Field(
        description="Resource pool name.",
    )
    comment: str | None = Field(
        default=None,
        description="Pool comment from PVE.",
    )


class PveVmidCheckOut(BaseModel):
    vmid: int = Field(
        description="The VMID that was checked.",
    )
    free: bool = Field(
        description="Whether no guest uses this VMID.",
    )


# Field meanings follow PVE's own `vzdump` / `/cluster/backup` API docs; the
# values are passed to PVE unchanged (Python names -> hyphenated wire names).
_VZDUMP = {
    "schedule": "When the job runs, as a PVE calendar event, e.g. `daily`, `sat 02:00`, `mon..fri 21:30`.",
    "storage": "ID of the PVE storage the backups are written to, e.g. a PBS-backed storage like `pbs-main`.",
    "node": "Only run the job on this PVE node, e.g. `pve1`. Unset = every node runs it for its own guests.",
    "comment": "Free-text description shown in PVE's backup job list.",
    "all_guests": "Back up every guest on the cluster (PVE `all`); combine with `exclude` to skip some.",
    "vmid": "Comma-separated VMIDs to back up, e.g. `100,101,205`. Leave unset when using `all_guests` or `pool`.",
    "pool": "Back up every guest in this PVE resource pool.",
    "exclude": "Comma-separated VMIDs to skip (only with `all_guests`), e.g. `999,1000`.",
    "mode": "Backup mode: `snapshot` (live, no downtime), `suspend` (pauses the guest briefly) or `stop` (shuts the "
    "guest down for the backup, then restarts it). PVE default: `snapshot`.",
    "compress": "Compression for file-based (non-PBS) storages: `0` (none), `1`, `gzip`, `lzo` or `zstd`. Ignored "
    "by PBS storages, which always compress.",
    "notes_template": "Template for the notes PVE attaches to each backup, e.g. `{{guestname}} on {{node}}`. "
    "Variables: `{{cluster}}`, `{{guestname}}`, `{{node}}`, `{{vmid}}`. RESURGAM reads these notes to resolve "
    "workload names.",
    "mailnotification": "Legacy mail setting: `always` or `failure` (send mail only on errors). Newer PVE versions "
    "use the notification system instead.",
    "mailto": "Comma-separated e-mail addresses PVE sends the job report to.",
    "enabled": "Whether PVE runs the job on its schedule. A disabled job keeps its definition.",
    "prune_keep_last": "vzdump-level retention: keep the last N backups. The primary place for retention is still "
    "a PBS Prune Job.",
    "prune_keep_hourly": "vzdump-level retention: keep the last backup of each of the last N hours.",
    "prune_keep_daily": "vzdump-level retention: keep the last backup of each of the last N days.",
    "prune_keep_weekly": "vzdump-level retention: keep the last backup of each of the last N weeks.",
    "prune_keep_monthly": "vzdump-level retention: keep the last backup of each of the last N months.",
    "prune_keep_yearly": "vzdump-level retention: keep the last backup of each of the last N years.",
}
_VZDUMP_UNSENT = " Omit to leave unchanged."
_VZDUMP_PRUNE_UPDATE = (
    " Setting any `prune_keep_*` field rewrites PVE's whole `prune-backups` value, so send the complete set you "
    "want to keep."
)


class VzdumpJobOut(BaseModel):
    """`prune_keep_*` mirrors `PruneJobOut`'s own field names on purpose
    -- see `connectivity.models.VzdumpJob`'s docstring for why this
    exists (real vzdump-level retention found live on this environment,
    2026-09-27) and how the frontend is meant to cross-check it against
    the target storage's real PBS Prune Job(s) rather than treat it as
    the only mechanism.
    """

    id: str = Field(
        description="PVE backup job ID, e.g. `backup-1a2b3c4d-5e6f` or `resurgam-<hex>` for jobs RESURGAM created.",
    )
    enabled: bool = Field(
        description="Whether PVE runs the job on its schedule.",
    )
    schedule: str | None = Field(
        default=None,
        description=_VZDUMP["schedule"],
    )
    storage: str | None = Field(
        default=None,
        description=_VZDUMP["storage"],
    )
    node: str | None = Field(
        default=None,
        description=_VZDUMP["node"],
    )
    comment: str | None = Field(
        default=None,
        description=_VZDUMP["comment"],
    )
    all_guests: bool = Field(
        default=False,
        description=_VZDUMP["all_guests"],
    )
    vmid: str | None = Field(
        default=None,
        description=_VZDUMP["vmid"],
    )
    pool: str | None = Field(
        default=None,
        description=_VZDUMP["pool"],
    )
    exclude: str | None = Field(
        default=None,
        description=_VZDUMP["exclude"],
    )
    mode: str | None = Field(
        default=None,
        description=_VZDUMP["mode"],
    )
    compress: str | None = Field(
        default=None,
        description=_VZDUMP["compress"],
    )
    notes_template: str | None = Field(
        default=None,
        description=_VZDUMP["notes_template"],
    )
    mailnotification: str | None = Field(
        default=None,
        description=_VZDUMP["mailnotification"],
    )
    mailto: str | None = Field(
        default=None,
        description=_VZDUMP["mailto"],
    )
    prune_keep_last: int | None = Field(
        default=None,
        description=_VZDUMP["prune_keep_last"],
    )
    prune_keep_hourly: int | None = Field(
        default=None,
        description=_VZDUMP["prune_keep_hourly"],
    )
    prune_keep_daily: int | None = Field(
        default=None,
        description=_VZDUMP["prune_keep_daily"],
    )
    prune_keep_weekly: int | None = Field(
        default=None,
        description=_VZDUMP["prune_keep_weekly"],
    )
    prune_keep_monthly: int | None = Field(
        default=None,
        description=_VZDUMP["prune_keep_monthly"],
    )
    prune_keep_yearly: int | None = Field(
        default=None,
        description=_VZDUMP["prune_keep_yearly"],
    )
    # An explicit override only -- a job's default, in-design scope is
    # inherited from its target datastore/namespace, not stored here.
    # `None` means no override is set, not "no customer."
    customer_id: UUID | None = Field(
        default=None,
        description="RESURGAM customer override for this job; null = no override (the customer follows from the job's "
        "target datastore).",
    )
    reenable_at: datetime | None = Field(
        default=None,
        description=(
            "When RESURGAM will automatically enable this disabled job again (UTC), set by "
            "'disable for N hours'. Null when the job is enabled or disabled without a time limit. "
            "The collector scheduler enables the job within about a minute after this time."
        ),
    )
    reenable_last_error: str | None = Field(
        default=None,
        description=(
            "Error from the last failed automatic re-enable attempt (e.g. PVE unreachable). The attempt "
            "is retried every minute until it succeeds or the timer is cancelled. Null if no attempt failed."
        ),
    )


REENABLE_HOURS_DESCRIPTION = (
    "Enable the job again automatically after this many hours (1-168, i.e. up to one week). "
    "Omit or set to null to disable the job until someone enables it again."
)


class DisableBackupJobRequest(BaseModel):
    """Optional body for disabling a backup job. Without a body (or with
    `reenable_after_hours` null) the job stays disabled indefinitely."""

    reenable_after_hours: int | None = Field(default=None, ge=1, le=168, description=REENABLE_HOURS_DESCRIPTION)


class BackupJobReenableScheduleRequest(BaseModel):
    """Sets (or replaces) the automatic re-enable timer of an already
    disabled backup job, without changing the job in PVE now."""

    reenable_after_hours: int = Field(
        ge=1, le=168, description="Enable the job again automatically after this many hours from now (1-168)."
    )


class AssignBackupJobCustomerRequest(BaseModel):
    customer_id: UUID = Field(description="ID of the RESURGAM customer this PVE backup job belongs to.")


class VzdumpJobCreateRequest(BaseModel):
    """The common, practically useful field subset for creating a vzdump
    job (docs/adr/0023-backup-and-maintenance-job-administration). The
    intended, primary home for retention is still PBS's own Prune Job,
    not this -- but `prune_keep_*` is offered too, since real vzdump jobs
    on this environment already set their own (2026-09-27). At least one
    of `all_guests`/`vmid`/`pool` should be set so the job actually
    targets something, but this isn't enforced here -- PVE's own real
    error on an empty target set is clearer than a guessed validation
    rule would be.
    """

    schedule: str | None = Field(default=None, description=_VZDUMP["schedule"])
    storage: str | None = Field(default=None, description=_VZDUMP["storage"])
    node: str | None = Field(default=None, description=_VZDUMP["node"])
    comment: str | None = Field(default=None, description=_VZDUMP["comment"])
    all_guests: bool = Field(default=False, description=_VZDUMP["all_guests"])
    vmid: str | None = Field(default=None, description=_VZDUMP["vmid"])
    pool: str | None = Field(default=None, description=_VZDUMP["pool"])
    exclude: str | None = Field(default=None, description=_VZDUMP["exclude"])
    mode: str | None = Field(default=None, description=_VZDUMP["mode"])
    compress: str | None = Field(default=None, description=_VZDUMP["compress"])
    notes_template: str | None = Field(default=None, description=_VZDUMP["notes_template"])
    mailnotification: str | None = Field(default=None, description=_VZDUMP["mailnotification"])
    mailto: str | None = Field(default=None, description=_VZDUMP["mailto"])
    enabled: bool = Field(default=True, description=_VZDUMP["enabled"])
    prune_keep_last: int | None = Field(default=None, description=_VZDUMP["prune_keep_last"])
    prune_keep_hourly: int | None = Field(default=None, description=_VZDUMP["prune_keep_hourly"])
    prune_keep_daily: int | None = Field(default=None, description=_VZDUMP["prune_keep_daily"])
    prune_keep_weekly: int | None = Field(default=None, description=_VZDUMP["prune_keep_weekly"])
    prune_keep_monthly: int | None = Field(default=None, description=_VZDUMP["prune_keep_monthly"])
    prune_keep_yearly: int | None = Field(default=None, description=_VZDUMP["prune_keep_yearly"])


class VzdumpJobUpdateRequest(BaseModel):
    """Every field optional and `None`-means-unsent, matching PVE's own
    confirmed-live partial-update semantics for `PUT /cluster/backup/{id}`
    (ADR 0018) -- only fields an operator actually changed are ever sent.

    `prune_keep_*` is the exception to "one field, one change": PVE's
    `prune-backups` is a single property-string field on the wire (not
    independently-settable sub-keys), so the API layer always sends the
    *complete* set together whenever any one of them is touched -- see
    `api.v1.pve_clusters._vzdump_update_payload`. `clear_prune_backups`
    removes the field entirely (`delete=prune-backups`), for reverting to
    "no vzdump-level retention, PBS Prune Job only" -- mutually exclusive
    with setting any `prune_keep_*` field in the same request.
    """

    schedule: str | None = Field(default=None, description=_VZDUMP["schedule"] + _VZDUMP_UNSENT)
    storage: str | None = Field(default=None, description=_VZDUMP["storage"] + _VZDUMP_UNSENT)
    node: str | None = Field(default=None, description=_VZDUMP["node"] + _VZDUMP_UNSENT)
    comment: str | None = Field(default=None, description=_VZDUMP["comment"] + _VZDUMP_UNSENT)
    all_guests: bool | None = Field(default=None, description=_VZDUMP["all_guests"] + _VZDUMP_UNSENT)
    vmid: str | None = Field(default=None, description=_VZDUMP["vmid"] + _VZDUMP_UNSENT)
    pool: str | None = Field(default=None, description=_VZDUMP["pool"] + _VZDUMP_UNSENT)
    exclude: str | None = Field(default=None, description=_VZDUMP["exclude"] + _VZDUMP_UNSENT)
    mode: str | None = Field(default=None, description=_VZDUMP["mode"] + _VZDUMP_UNSENT)
    compress: str | None = Field(default=None, description=_VZDUMP["compress"] + _VZDUMP_UNSENT)
    notes_template: str | None = Field(default=None, description=_VZDUMP["notes_template"] + _VZDUMP_UNSENT)
    mailnotification: str | None = Field(default=None, description=_VZDUMP["mailnotification"] + _VZDUMP_UNSENT)
    mailto: str | None = Field(default=None, description=_VZDUMP["mailto"] + _VZDUMP_UNSENT)
    enabled: bool | None = Field(default=None, description=_VZDUMP["enabled"] + _VZDUMP_UNSENT)
    prune_keep_last: int | None = Field(
        default=None, description=_VZDUMP["prune_keep_last"] + _VZDUMP_UNSENT + _VZDUMP_PRUNE_UPDATE
    )
    prune_keep_hourly: int | None = Field(
        default=None, description=_VZDUMP["prune_keep_hourly"] + _VZDUMP_UNSENT + _VZDUMP_PRUNE_UPDATE
    )
    prune_keep_daily: int | None = Field(
        default=None, description=_VZDUMP["prune_keep_daily"] + _VZDUMP_UNSENT + _VZDUMP_PRUNE_UPDATE
    )
    prune_keep_weekly: int | None = Field(
        default=None, description=_VZDUMP["prune_keep_weekly"] + _VZDUMP_UNSENT + _VZDUMP_PRUNE_UPDATE
    )
    prune_keep_monthly: int | None = Field(
        default=None, description=_VZDUMP["prune_keep_monthly"] + _VZDUMP_UNSENT + _VZDUMP_PRUNE_UPDATE
    )
    prune_keep_yearly: int | None = Field(
        default=None, description=_VZDUMP["prune_keep_yearly"] + _VZDUMP_UNSENT + _VZDUMP_PRUNE_UPDATE
    )
    clear_prune_backups: bool = Field(
        default=False,
        description="Remove the job's vzdump-level retention entirely (PVE `delete=prune-backups`), leaving "
        "retention to the PBS Prune Job. When `true`, every other field in the request is ignored; do not "
        "combine with `prune_keep_*`.",
    )


class PveCapabilitiesOut(BaseModel):
    """Whether the cluster's own configured PVE token can actually read/
    write vzdump job definitions -- computed live from `GET
    /access/permissions`, never assumed (docs/adr/0023-backup-and-maintenance-job-administration:
    ADR 0018 already found live that schema-documented privileges alone
    don't always predict a real write's success).
    """

    can_read: bool = Field(
        description="The cluster's token may read vzdump job definitions.",
    )
    can_write: bool = Field(
        description="The cluster's token may create, change and delete vzdump jobs.",
    )
