"""Rendering a backup plan into PVE/PBS job configurations and comparing them
(ADR 0041). Pure functions, no I/O.

Configurations are dicts in PVE's/PBS's own wire field names with every value
as a string -- the form PVE/PBS accept on write and the one the live jobs are
normalized into, so "drift" is a plain dict comparison over the managed keys.
Fields RESURGAM doesn't manage (compress, fleecing, bwlimit, ...) are never
compared, written or deleted.
"""

from __future__ import annotations

from collections.abc import Iterable

from resurgam_api.connectivity.models import PbsPruneJob, RemoteGuest
from resurgam_api.models.backup_plan import BackupPlan

VZDUMP_KEYS = (
    "schedule",
    "storage",
    "node",
    "vmid",
    "pool",
    "all",
    "exclude",
    "mode",
    "notes-template",
    "mailnotification",
    "mailto",
    "enabled",
    "prune-backups",
    "comment",
)
PRUNE_KEYS = (
    "store",
    "ns",
    "schedule",
    "keep-last",
    "keep-hourly",
    "keep-daily",
    "keep-weekly",
    "keep-monthly",
    "keep-yearly",
    "max-depth",
    "disable",
    "comment",
)
KEEP_RULES = ("last", "hourly", "daily", "weekly", "monthly", "yearly")


def job_id(plan: BackupPlan) -> str:
    """The id of the jobs RESURGAM creates for a plan, on PVE and on PBS."""
    return f"resurgam-plan-{plan.id.hex[:12]}"


def managed_comment(plan: BackupPlan) -> str:
    return f"{plan.name} -- managed by RESURGAM; change it in RESURGAM, edits here are reported as drift"


def _vmid_list(values: Iterable[int | str]) -> str:
    return ",".join(str(v) for v in sorted({int(v) for v in values}))


def keep_options(plan: BackupPlan) -> dict[str, int]:
    return {
        rule: getattr(plan, f"keep_{rule}")
        for rule in KEEP_RULES
        if getattr(plan, f"keep_{rule}") is not None and getattr(plan, f"keep_{rule}") > 0
    }


# --- Selection -----------------------------------------------------------------------


def covered_vmids(plan: BackupPlan, guests: list[RemoteGuest], pool_members: set[int] | None = None) -> list[int]:
    """The guests the plan backs up right now. Tags: a guest with any of the
    plan's tags. `pool_members` is the pool's membership for pool selection."""
    excluded = {int(v) for v in plan.exclude_vmids or []}
    on_node = [g for g in guests if not plan.node or g.node == plan.node]
    if plan.selection_mode == "vmids":
        chosen = {int(v) for v in plan.vmids or []}
    elif plan.selection_mode == "tags":
        wanted = {t.strip().lower() for t in plan.tags or [] if t.strip()}
        chosen = {g.vmid for g in on_node if wanted & set(g.tags)}
    elif plan.selection_mode == "pool":
        chosen = set(pool_members or ())
    else:
        chosen = {g.vmid for g in on_node}
    return sorted(chosen - excluded)


# --- PVE vzdump job ------------------------------------------------------------------------


def render_vzdump(plan: BackupPlan, tag_vmids: list[int] | None = None) -> dict[str, str]:
    """The vzdump job the plan wants. `tag_vmids` is the tag selection resolved
    against the cluster's guests (tags mode only). Retention is never set
    here: `prune-backups keep-all=1`, the PBS prune job prunes (decision A)."""
    job: dict[str, str] = {
        "schedule": plan.schedule,
        "storage": plan.storage,
        "mode": plan.mode,
        "enabled": "1" if plan.enabled else "0",
        "prune-backups": "keep-all=1",
        "comment": managed_comment(plan),
    }
    if plan.node:
        job["node"] = plan.node
    if plan.notes_template:
        job["notes-template"] = plan.notes_template
    if plan.mailnotification:
        job["mailnotification"] = plan.mailnotification
    if plan.mailto:
        job["mailto"] = plan.mailto
    if plan.selection_mode == "vmids":
        job["vmid"] = _vmid_list(plan.vmids or [])
    elif plan.selection_mode == "tags":
        job["vmid"] = _vmid_list(tag_vmids or [])
    elif plan.selection_mode == "pool":
        job["pool"] = plan.pool or ""
    else:
        job["all"] = "1"
        if plan.exclude_vmids:
            job["exclude"] = _vmid_list(plan.exclude_vmids)
    return job


def _prune_backups_string(raw: object) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        parts = {str(k): str(v) for k, v in raw.items() if v is not None and str(v) != ""}
    else:
        parts = dict(p.split("=", 1) for p in str(raw).split(",") if "=" in p)
    return ",".join(f"{k}={parts[k]}" for k in sorted(parts)) or None


def normalize_vzdump(live: dict) -> dict[str, str]:
    """A live `GET /cluster/backup` entry in the same form as `render_vzdump`."""
    out: dict[str, str] = {}
    for key in VZDUMP_KEYS:
        value = live.get(key)
        if key == "enabled":
            value = "0" if str(value if value is not None else 1) in ("0", "False", "false") else "1"
        elif key == "all":
            value = "1" if str(value) in ("1", "True", "true") else None
        elif key == "prune-backups":
            # PVE's default when unset is keep-all=1 (pvesh usage, PVE 9.3.1).
            value = _prune_backups_string(value) or "keep-all=1"
        elif key in ("vmid", "exclude") and value not in (None, ""):
            value = _vmid_list(str(value).replace(" ", "").split(","))
        if value is None or value == "":
            continue
        out[key] = str(value)
    return out


# --- PBS prune job ---------------------------------------------------------------------------


def render_prune(plan: BackupPlan, store: str) -> dict[str, str] | None:
    """The PBS prune job the plan wants on its namespace (only that namespace:
    `max-depth 0`), or None without retention."""
    keep = keep_options(plan)
    if not keep:
        return None
    job = {
        "store": store,
        "schedule": plan.prune_schedule,
        "max-depth": "0",
        "disable": "0",
        "comment": managed_comment(plan),
    }
    if plan.namespace:
        job["ns"] = plan.namespace
    for rule, count in keep.items():
        job[f"keep-{rule}"] = str(count)
    return job


def normalize_prune(job: PbsPruneJob) -> dict[str, str]:
    out = {
        "store": job.store,
        "ns": job.ns or None,
        "schedule": job.schedule,
        "max-depth": None if job.max_depth is None else str(job.max_depth),
        "disable": "1" if job.disable else "0",
        "comment": job.comment,
    }
    for rule in KEEP_RULES:
        value = getattr(job, f"keep_{rule}")
        out[f"keep-{rule}"] = str(value) if value else None
    return {k: v for k, v in out.items() if v not in (None, "")}


def prune_job_from_config(job_id_: str, config: dict[str, str]) -> PbsPruneJob:
    def num(key: str) -> int | None:
        return int(config[key]) if key in config else None

    return PbsPruneJob(
        id=job_id_,
        store=config["store"],
        schedule=config.get("schedule"),
        ns=config.get("ns"),
        keep_last=num("keep-last"),
        keep_hourly=num("keep-hourly"),
        keep_daily=num("keep-daily"),
        keep_weekly=num("keep-weekly"),
        keep_monthly=num("keep-monthly"),
        keep_yearly=num("keep-yearly"),
        disable=config.get("disable") == "1",
        comment=config.get("comment"),
        max_depth=num("max-depth"),
    )


# --- Comparing ---------------------------------------------------------------------------------


def diff(expected: dict[str, str], actual: dict[str, str]) -> list[dict[str, str | None]]:
    """Field by field, over both sides' keys."""
    return [
        {"field": key, "expected": expected.get(key), "actual": actual.get(key)}
        for key in sorted(set(expected) | set(actual))
        if expected.get(key) != actual.get(key)
    ]


def write_plan(current: dict[str, str] | None, desired: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """What to send to turn `current` into `desired`: the changed values, and
    the managed keys to delete."""
    current = current or {}
    changes = {k: v for k, v in desired.items() if current.get(k) != v}
    delete = sorted(k for k in current if k not in desired)
    return changes, delete
