"""Guest identity for restores over an existing VMID (PVE 9.3+, ADR 0014
addendum 2026-12-01). Pure logic, no PVE I/O.

PVE 9.3 gives every guest a permanent `uid` (`meta: ...,uid=...`), and a
backup carries the uid of the guest it was made from. A restore over an
existing guest is refused when both have a uid and they differ ("backup
belongs to another guest"), unless the restore sets
`allow-identity-mismatch`. The overwritten guest then keeps its own uid. A
backup or guest without a uid (made or last written before 9.3) is never
compared. This is PVE's own rule (`PVE::GuestIdentity::prepare_restore`,
read on a 9.3.1 node).
"""

import re

from resurgam_api.restore.checks import CheckEntry, _entry

CHECK = "guest_identity"
# The PVE release that added guest identities and `allow-identity-mismatch`.
FIRST_VERSION = (9, 3)

_UID_RE = re.compile(r"^[a-z0-9]{1,64}$")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)")


def config_uid(config_text: str) -> str | None:
    """The `uid` from a guest config's `meta:` line, main section only (a
    `[snapshot]` section may carry an older one); `None` if there is none."""
    for raw in config_text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            break
        if not line.startswith("meta:"):
            continue
        for part in line[len("meta:") :].strip().split(","):
            key, _, value = part.partition("=")
            if key.strip() == "uid" and _UID_RE.fullmatch(value.strip()):
                return value.strip()
        return None
    return None


def supports_identity_option(version: str | None) -> bool:
    """Whether a node with this `pve-manager` version knows
    `allow-identity-mismatch`; older nodes reject unknown parameters."""
    match = _VERSION_RE.match(version or "")
    return bool(match) and (int(match.group(1)), int(match.group(2))) >= FIRST_VERSION


def check_guest_identity(
    *,
    target_vmid: int,
    target_uid: str | None,
    backup_uid: str | None,
    backup_error: str | None,
    allow_mismatch: bool,
) -> CheckEntry:
    """The `guest_identity` restore check for a restore over an existing VMID.

    - fail: the backup belongs to another guest and the plan did not opt in.
    - warn: it does, and the plan opted in (`allow_identity_mismatch`).
    - unknown: the backup's config could not be read, so PVE may refuse.
    - pass: same guest, or no uid on either side (PVE does not compare).
    """
    if target_uid is None:
        return _entry(
            CHECK,
            "pass",
            f"VMID {target_vmid} has no guest identity yet (PVE before 9.3), so PVE does not compare it with the backup.",
        )
    if backup_error is not None:
        return _entry(
            CHECK,
            "unknown",
            "Could not read the backup's guest identity "
            f"({backup_error}). If the backup belongs to another guest, PVE 9.3 refuses the restore unless "
            "'Overwrite a different guest' is ticked.",
        )
    if backup_uid is None:
        return _entry(
            CHECK,
            "pass",
            "The backup has no guest identity (made before PVE 9.3), so PVE does not compare it with "
            f"VMID {target_vmid}.",
        )
    if backup_uid == target_uid:
        return _entry(CHECK, "pass", f"The backup belongs to the guest at VMID {target_vmid}.")
    if allow_mismatch:
        return _entry(
            CHECK,
            "warn",
            f"The backup belongs to another guest (uid {backup_uid}); VMID {target_vmid} (uid {target_uid}) is "
            "overwritten on purpose and keeps its own uid.",
        )
    return _entry(
        CHECK,
        "fail",
        f"The backup belongs to another guest (uid {backup_uid}) than VMID {target_vmid} (uid {target_uid}). "
        "PVE 9.3 refuses this restore. Tick 'Overwrite a different guest' to overwrite it anyway.",
    )
