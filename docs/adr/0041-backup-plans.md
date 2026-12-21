# 0041 — Backup plans: RESURGAM-managed backup jobs with drift detection

Status: Accepted (2026-12-14; decisions A–D taken by the user the same day, see the end). Builds on ADR 0023 (job administration),
ADR 0018 (job toggle), ADR 0032 (copy edges), ADR 0040 (prune replay) and the Protection Policies.

## Context

Since ADR 0023 RESURGAM can create, edit and delete every job a PVE/PBS backup setup has: PVE vzdump jobs and
PBS prune, verify, sync and garbage-collection jobs, gated by the token's real privileges. Each job is
edited **on its own**. That is a remote control for PVE and PBS, not the Veeam model the user asked for (idea
2026-09-24, refined 2026-09-26), where the backup product holds the definition of "what is protected, how
often, how long, and where the copy goes" and the hypervisor jobs follow from it.

What is missing today:

- **No single definition.** One protection intent is spread over a vzdump job on PVE (what, when), a prune
  job on PBS (how long), maybe a vzdump `prune-backups` as well (found live 2026-09-27: the real jobs carry
  one next to the PBS prune jobs), a verify job and a sync job. Nothing ties them together.
- **No drift detection.** A job changed or deleted directly in the PVE or PBS GUI is noticed only by
  whoever looks. RESURGAM's own Protection Policy (expected interval, minimum backups, Sync/DR) describes the
  goal but is never compared with the jobs that should reach it.
- **Protection Policies are only a yardstick.** A backup group gets one assigned by hand; a policy can say
  "daily, 14 kept" while the job runs weekly.

## Decision

### 1. Backup plan

A new entity, `backup_plans`, belonging to one customer:

| Part | Content | Rendered into |
|---|---|---|
| Selection | PVE cluster; guests by VMID list, PVE pool, PVE tags, or all guests on given nodes; exclusions | vzdump job `vmid` / `pool` / `all`+`exclude`; tags resolved to `vmid` (decision C) |
| Schedule | PVE calendar event (the existing vzdump schedule assistant) | vzdump `schedule` |
| Target | a PVE storage of type `pbs` (its datastore and namespace are known, `RemoteStorage.pbs_datastore/pbs_namespace`) | vzdump `storage` |
| Options | mode, notes template (`{{guestname}}`, needed for workload names), mail | vzdump options |
| Retention | keep-last/hourly/daily/weekly/monthly/yearly | **see decision A** |
| Verify (optional) | schedule, re-verify after N days | PBS verify job on the target namespace |
| Offsite (optional) | target PBS/datastore/namespace, schedule | PBS sync job (push or pull, ADR 0032 edges) |
| SLA | a Protection Policy, or derived from schedule + retention | `protection_policy_id` of the groups the plan produces |

The plan is RESURGAM's **desired state**. Each rendered job is recorded in `backup_plan_jobs` (plan, system,
job type, remote job id, the rendered configuration, its hash, last applied). Generated jobs get RESURGAM's
own ids (`resurgam-<plan>-<type>`, as ADR 0023 already does for created jobs) and a comment "Managed by
RESURGAM plan <name> -- changes here are reported as drift".

### 2. Preview, then apply

Saving a plan never writes to PVE or PBS by itself. RESURGAM shows a **preview**: every job it will create,
change or delete, field by field, plus a prune simulation of the retention on the workloads the selection
covers today (the ADR 0040 replay, correct PBS algorithm). **Apply** writes the jobs and is audited. Apply is
offered only when the token has the write privileges for every job in the plan (ADR 0023 gating); otherwise
the plan stays a draft and the preview names the missing privileges.

### 3. Drift detection

Every Collector pass already lists the vzdump, prune, verify and sync jobs. For each managed job RESURGAM
compares the live configuration with the rendered one:

- **changed** (a field differs), **missing** (deleted on PVE/PBS), **disabled** (except while a timed
  disable of ADR 0018 is running).
- Each drifted plan raises one alarm `backup_plan_drift` (warning; critical when the vzdump job is missing
  or disabled, because then nothing is backed up). Dashboard, mailer, chat channels and Zabbix as usual.
- On the plan, per drifted field: **Restore** (write RESURGAM's version back) or **Adopt** (take the live
  value into the plan). Both are explicit, audited actions -- see decision B for automatic repair.

The plan also checks its **coverage**: a selected guest that has had no backup in the plan's interval, and
(with pool selection) the guests that joined the pool, show up on the plan. Guests not covered by any job
keep raising `guest_not_backed_up` (ADR 0032).

### 4. Adopting existing jobs

Most installations already have jobs. **Adopt as plan** builds a plan from an existing vzdump job and the
prune/verify/sync jobs that act on its target namespace, without changing anything on PVE/PBS: the rendered
configuration equals the live one, so the plan starts without drift. Jobs that are not adopted stay
unmanaged and editable exactly as today (ADR 0023). No migration of existing jobs is forced.

### 5. Access

Platform admins create, apply, restore and adopt. Customer admins and viewers see their customer's plans,
drift and coverage read-only (stage 1). The configuration export carries plans with the ids and applied
configuration of their jobs (since 0.3.9): an imported plan takes over its existing PVE/PBS jobs instead of
creating a second pair at the next apply, and a job another plan already manages is an import conflict.
Drift and check state are not exported; the next check recomputes them.

## Decisions taken (2026-12-14)

**A. Retention lives in a PBS prune job, one per plan namespace** (not in vzdump `prune-backups`). It matches
ADR 0023 and the ADR 0040 replay. Plans sharing a namespace must share retention: RESURGAM refuses a second
plan with different retention on the same namespace and suggests a namespace per plan or tenant (already
the pattern here). The plan's vzdump job gets `prune-backups keep-all=1`, so PVE never prunes on its own.
Adopting a job that has its own `prune-backups` shows the conflict in the preview and moves the retention
to the prune job on apply.

**B. Drift: alarm plus manual Restore / Adopt.** No automatic repair in stage 1; an opt-in auto-restore
can come later.

**C. Tag selection in stage 1.** Checked on PVE 9.3.1 (`pvesh usage /cluster/backup --command create`):
backup jobs select only by `vmid`, `pool`, or `all` with `exclude` -- no tags. RESURGAM therefore resolves
the plan's tags against the cluster's guest list (`/cluster/resources`, which carries each guest's
`tags`) on every Collector pass and renders the matching VMIDs into the job's `vmid`. When the set
changes, RESURGAM rewrites `vmid` itself -- the plan's own selection, not a drift repair, audited with the
actor "Backup plan (automatic)". It writes only while the live `vmid` still equals what RESURGAM last
rendered; if someone changed it on PVE, that is drift (B) and the automatic update waits for Restore or
Adopt. An empty match never writes an empty job: the job keeps its last list and the plan shows
"no guest has these tags".

**D. Protection Policies stay the SLA yardstick and are linked.** A plan points to a policy; the backup
groups it produces get that policy automatically (unless one was set by hand). Reports and alarms are
unchanged.

## Stages

1. Plans with selection (VMIDs, pool, tags), schedule, target, retention (decision A), preview/apply, adopt existing jobs,
   drift detection + Restore/Adopt, coverage, UI under Jobs → Backup Plans with a wizard, Zabbix item.
2. Verify and offsite parts of a plan, optional auto-restore, SLA derived from schedule.

## Consequences

- RESURGAM becomes the place where backup policy is defined, with PVE and PBS jobs as its rendering -- the
  Veeam model -- while unmanaged jobs keep working.
- A job changed or deleted behind RESURGAM's back is an alarm within one Collector pass; with ADR 0040 both
  halves of "someone switched off the backups" (jobs and existing backups) are covered.
- New tables `backup_plans`, `backup_plan_jobs`; no new process (Collector pass + API).
