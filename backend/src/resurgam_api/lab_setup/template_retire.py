"""Template housekeeping for the lab setup wizard (0.3.4 live test).

Rebuilding a template used to leave the previous one behind on PVE, and the
build suggested PVE's next free VMID -- in the middle of the production VMs
(e.g. 107) instead of next to the other templates.

- `next_free_template_vmid`: the lowest free VMID from `TEMPLATE_VMID_START`.
- `retire_previous_template`: after a successful build, remove the template
  it replaces -- only one RESURGAM built (template flag + RESURGAM's own
  template name) and only while nothing is cloning from it. Every VM made
  from these templates is a full clone, so finished clones do not depend on
  it; a clone still in progress does, hence the in-use checks.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from sqlalchemy.orm import Session

from resurgam_api.connectivity.pve_api import (
    PveWriteError,
    VmidAvailabilityResult,
    destroy_vm,
    get_vm_config,
    list_guests,
)
from resurgam_api.models.disk_mount import ACTIVE_STATUSES, DiskMount
from resurgam_api.models.restore_test import RestoreTestPlan, RestoreTestPlanStatus
from resurgam_api.models.yara import FINISHED_SCAN_STATUSES, YaraScan

TEMPLATE_VMID_START = 9000

LAB_TEMPLATE = "template_build"
SHARE_HELPER_TEMPLATE = "share_helper_template_build"

# The names RESURGAM's own builds give their templates (lab_build); anything
# else was picked by the operator and is never removed.
RESURGAM_TEMPLATE_NAMES = {
    LAB_TEMPLATE: "resurgam-lab-appliance-template",
    SHARE_HELPER_TEMPLATE: "resurgam-share-helper-template",
}

_ACTIVE_LAB_RUN_STATUSES = (
    RestoreTestPlanStatus.PLANNED.value,
    RestoreTestPlanStatus.PROVISIONING_APPLIANCE.value,
    RestoreTestPlanStatus.RUNNING.value,
)


def next_free_template_vmid(
    host: str, port: int, trust, token: str, timeout: float, *, start: int = TEMPLATE_VMID_START
) -> VmidAvailabilityResult:
    """The lowest VMID >= `start` no guest on the cluster uses. The build's
    own preflight checks it again, so a VM created in between only fails
    that build, it is never overwritten."""
    guests = list_guests(host, port, trust, token, timeout)
    if not guests.reachable:
        return VmidAvailabilityResult(reachable=False, error=guests.error)
    used = {guest.vmid for guest in guests.guests}
    vmid = start
    while vmid in used:
        vmid += 1
    return VmidAvailabilityResult(reachable=True, vmid=vmid, free=True)


@dataclass(frozen=True)
class TemplateRetirement:
    previous_vmid: int
    removed: bool
    # removed | not_found | not_a_resurgam_template | in_use | failed
    reason: str
    detail: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _in_use(db: Session, cluster_id, kind: str) -> str | None:
    if kind == LAB_TEMPLATE:
        active = (
            db.query(RestoreTestPlan)
            .filter(RestoreTestPlan.pve_cluster_id == cluster_id, RestoreTestPlan.status.in_(_ACTIVE_LAB_RUN_STATUSES))
            .count()
        )
        return f"{active} Recovery Lab run(s) on this cluster are still starting or running" if active else None
    mounts = (
        db.query(DiskMount)
        .filter(DiskMount.pve_cluster_id == cluster_id, DiskMount.status.in_(ACTIVE_STATUSES))
        .count()
    )
    scans = (
        db.query(YaraScan)
        .filter(YaraScan.pve_cluster_id == cluster_id, YaraScan.status.notin_(FINISHED_SCAN_STATUSES))
        .count()
    )
    if mounts or scans:
        return f"{mounts} Disk Mount(s) and {scans} malware scan(s) on this cluster are still active"
    return None


def retire_previous_template(
    db: Session,
    cluster,
    trust,
    token: str,
    timeout: float,
    *,
    kind: str,
    previous_vmid: int | None,
    new_vmid: int,
) -> TemplateRetirement | None:
    """Remove `previous_vmid` once `new_vmid` replaced it. None when there
    is nothing to retire. Never raises: a template that stays is reported,
    not an error -- the new template is already in place."""
    if previous_vmid is None or previous_vmid == new_vmid:
        return None
    busy = _in_use(db, cluster.id, kind)
    if busy:
        return TemplateRetirement(previous_vmid, False, "in_use", busy)
    guests = list_guests(cluster.host, cluster.port, trust, token, timeout)
    if not guests.reachable:
        return TemplateRetirement(previous_vmid, False, "failed", guests.error)
    guest = next((g for g in guests.guests if g.vmid == previous_vmid), None)
    if guest is None:
        return TemplateRetirement(previous_vmid, False, "not_found")
    expected = RESURGAM_TEMPLATE_NAMES[kind]
    try:
        config = get_vm_config(cluster.host, cluster.port, trust, token, timeout, node=guest.node, vmid=previous_vmid)
    except PveWriteError as exc:
        return TemplateRetirement(previous_vmid, False, "failed", str(exc))
    if guest.guest_type != "qemu" or str(config.get("template")) != "1" or config.get("name") != expected:
        return TemplateRetirement(
            previous_vmid,
            False,
            "not_a_resurgam_template",
            f"VM {previous_vmid} is not a template named '{expected}', so RESURGAM leaves it alone.",
        )
    try:
        destroy_vm(cluster.host, cluster.port, trust, token, timeout, node=guest.node, vmid=previous_vmid)
    except PveWriteError as exc:
        return TemplateRetirement(previous_vmid, False, "failed", str(exc))
    return TemplateRetirement(previous_vmid, True, "removed")
