# 0040 — Snapshot-level removal detection

Status: Accepted (2026-12-14; gap noted 2026-09-28 with the group-level removal detection, user go
2026-12-14). Builds on the Collector (ADR 0006), the group-level `removed_from_pbs_at` (migration 0051), the
sync-job copy edges (ADR 0032) and the change anomalies (ADR 0035).

## Context

Since 2026-09-28 the Collector notices when a whole backup group or namespace disappears from PBS. One level
down it noticed nothing: a backup pruned or deleted on PBS kept its row and stayed in every snapshot list.
That caused real failures (the File workspace offered a backup PBS no longer had: `path_not_mountable`). It
also hid a security signal. Deleting backups is what attackers do before they encrypt production, and the
deletion of the newest backups, or of backups the retention would have kept, is not something PBS itself
does.

Most removals are normal: PBS prune jobs thin out the history every day, and a sync job with
`remove-vanished` repeats the source's deletions on the copy. A useful check has to tell those apart from the
rest, or it alarms every night.

## Decision

### Marking

`backup_snapshots` gets `removed_from_pbs_at`, `removal_kind` and PBS's `protected` flag (migration 0085).
After each inventory pass the Collector compares every known, not yet removed snapshot of the datastore with
PBS's listing: a snapshot PBS doesn't list any more is marked, one PBS lists again is unmarked. The rows stay;
reports and history still refer to them. Snapshot lists (`GET /backup-groups/{id}/snapshots`), the restore
test plan's "latest backup" and the protection status's backup count use only backups still on PBS;
`include_removed=true` shows the rest with their kind.

Nothing is marked from an **incomplete listing**. When PBS doesn't answer the namespace listing,
`list_snapshots` falls back to the root namespace, and everything elsewhere would look deleted. That
fallback is now reported (`SnapshotListResult.complete`) and skips both the group- and the snapshot-level
marking. Before this ADR it could mark every namespaced group as removed.

Only a removal **between two consecutive passes** is classified. The pass reads, before refreshing anything,
when each group's backups were last seen. A snapshot missing now that was listed then is a fresh removal; one
that was already missing before (a failed pass in between doesn't count, the comparison is with the last
pass that saw the group) is `historic`. The migration marks everything already gone as `historic`, so the
upgrade raises no alarm.

### Classification

In this order, per fresh removal:

| Kind | When | Alarm |
|---|---|---|
| `incomplete` | PBS listed it without a size: a backup still being written. PBS removes a failed backup itself. | — |
| `protected` | It was protected. Prune never removes a protected backup; deleting one needs an unprotect first. | critical |
| `newest` | It is newer than every backup PBS still lists for the workload. Every prune rule keeps the newest backup. | critical |
| `mirrored` | The workload is on the target of a sync job with `remove-vanished` (ADR 0032's copy edges). | — |
| `group_removed` | PBS no longer lists the workload at all. | warning |
| `retention` | A prune job covering it would remove it. | — |
| `against_retention` | Prune jobs cover it, and all of them would have kept it. | warning |
| `bulk` | No prune job covers it, and at least 3 and half or more of the workload's backups went in one pass. | warning |
| `no_policy` | No prune job covers it, nothing else unusual. | — |

**Retention is checked by replaying PBS's own prune.** `inventory/snapshot_removal.prune_removes` follows
`pbs-datastore/src/prune.rs`: newest first; keep-last, then hourly, daily, weekly, monthly, yearly; each rule
skips the backups an earlier rule already decided and the buckets it already kept; buckets in the PBS
server's local time (`PbsInstance.server_timezone`, already read by the Collector); protected backups always
stay; a job without any keep option keeps everything. A prune job covers a workload when it is enabled, on
the same datastore, and its namespace with `max-depth` (now parsed) reaches the workload's namespace. The
replay runs on what the prune could have seen: the backups of the last pass plus any that arrived since,
which is the most a prune in between can have removed. So a removal is called against retention only when
no possible prune explains it. The prune jobs are read from PBS only when there is a removal to classify.

### Alarms, page, acceptance

One alarm per datastore and customer (`snapshot_removal_critical` / `_warning`), listing up to five
workloads. A deleted namespace would otherwise raise one alarm per workload. *Reporting → Deleted
backups* (`GET /snapshot-removals`) lists the suspicious deletions per workload, in the usual customer
scope. A platform admin accepts the open deletions of one or several workloads with a reason
(`POST /snapshot-removals/acceptances`). The acceptance covers everything detected up to then, so later
deletions alarm again. It is append-only (trigger, like the change anomaly acceptances) and audited per
workload. Zabbix gets the counts (`GET /zabbix/snapshot-removals`, template revision 0.3-9: "Backups deleted
outside retention" warning, "Newest or protected backups deleted" high).

## Limits

- **Retention set on the PVE side** (a vzdump job's or the PBS storage's `prune-backups`) is not read.
  ADR 0023 keeps retention in PBS prune jobs. Where PVE prunes instead, the removals count as `no_policy`
  (no alarm), or as `against_retention` if a PBS prune job with a longer retention also covers the workload.
- A manual prune from the PBS GUI with other settings than the jobs shows up as against retention. That is
  intended: someone removed backups the policy keeps.
- Removals in a datastore PBS no longer lists at all are not classified (the datastore is marked removed,
  its groups keep their last state).
- The check sees what changed between two Collector passes, not who did it. PBS's task log has no entry for
  a single snapshot deletion through the API, so "who" stays with PBS's own auth log.

## Consequences

- A deleted backup no longer shows up as restorable, and every removal has a recorded reason.
- Deleting the newest or a protected backup raises a critical alarm within one Collector pass, through the
  Dashboard, the alert mailer, the chat channels and Zabbix.
- One extra PBS call (`GET /config/prune`) per datastore pass, only when something was removed.
