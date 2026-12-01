# 0035 — Change anomaly detection (ransomware signal)

Status: Accepted (2026-11-28, design approved by the user). Builds on ADR 0034 (change rate per
workload).

## Context

Ransomware that encrypts a guest's disk shows up in its next backup: far more data changed than
usual, and that data no longer compresses (encrypted data is close to random). PBS already counts
both for every backup (ADR 0034). The operator needs to hear about it quickly, and needs the answer
to the first question that follows: which backup is the last one from before it started?

This is a heuristic. A large planned change (OS upgrade, database reload, defragmentation, a new
encrypted volume inside the guest) looks the same. RESURGAM therefore raises alarms that a person
confirms or accepts; it never acts on its own.

## Decision

1. **Signals per backup.** Checked for every backup with figures in the last 14 days (the alarm
   window). The baseline is the backups with figures in the 14 days before that backup, at least 4 of
   them. With fewer (weekly backups, say) it is the last 4 backups within 60 days; with fewer than that
   there is no verdict.
   - **Volume:** the backup's changed data per day (changed bytes over the time its upload covers,
     ADR 0034 §3) is at least `factor` × the median of the baseline's, and its changed data is at
     least `min_changed_bytes`. Defaults 5× and 1 GiB, both platform settings. A baseline median of 0
     (a guest that never changes) makes any change above the minimum count.
   - **Incompressible:** the backup's uploaded data compresses to at least 90 % of its size
     (`upload_compressed_bytes / upload_bytes`), while the baseline's median is at most 75 %. Only
     backups with at least `min_changed_bytes` changed take part: a few small chunks prove nothing.
   - Backups not counted as change (full uploads, the oldest known backup; ADR 0034) and sync-job
     copies are never checked.
2. **Severity.** Both signals: **critical**. One of them: **warning**.
3. **One anomaly per workload** in the alarm window: its newest suspicious backup, with how many
   suspicious backups there are and when the first one was.
   - The **last known-good backup** is the newest backup before the first suspicious one in the
     window that PBS listed at the last sync (a backup's `last_synced_at` matches its group's; pruned
     ones fall behind). RESURGAM shows it as the suggested restore point.
4. **Accepting.** A platform admin can accept a suspicious backup as a normal change, with a reason
   (at least 10 characters). The acceptance is stored per workload and backup time, append-only
   (a trigger rejects UPDATE and DELETE, as for 3-2-1 exceptions), and written to the audit log. An
   accepted backup no longer raises an alarm and is not a "first suspicious" backup for the
   known-good point. Later backups are still checked.
5. **Where it shows.**
   - Alarms `change_anomaly_critical` / `change_anomaly_warning`, one per workload, on the Dashboard
     and through the alert mailer (tenant scope as every alarm).
   - A new page Reporting → Change anomalies: every anomaly with its signals, the last known-good
     backup, and the accept action; the thresholds for platform admins.
   - A badge on the workload in the Backups pages, and the suspicious backups marked in the
     workload's change-rate view.
   - Zabbix: suspicious and critical workload counts (`GET /zabbix/change-anomalies`), with triggers
     (warning when any is suspicious, high when any is critical).
   - API: `GET /change-anomalies`, `POST /change-anomalies/acceptances`,
     `PUT /change-anomalies/thresholds`.
6. **Computed on read**, like every other alarm: no detection job, no stored verdicts. A new backup
   is checked as soon as the Collector has read its upload statistics.

## Live check (2026-11-28, PBS 4.2, read-only, 113 workloads)

One workload flagged with the defaults: a DNS filter VM whose backup of 2026-11-23 changed 1.52 GB
against a usual 0.11 GB per day (13.9×), while compressing normally (38 % vs. 26 %). A warning, most
likely an update inside the guest: the case "Accept as normal" is for. No critical anomaly.

## Consequences

- Detection is at most one Collector pass behind the backup (the manifest is read on the next pass).
- Encrypted backups (client-side encryption) compress before they encrypt, so the incompressible
  signal still works for them; not confirmed live yet (ADR 0034).
- A guest whose data is already incompressible (media files, encrypted volumes) has a high baseline
  ratio and never gets the incompressible signal; only the volume signal applies.
- Slow ransomware that encrypts a little per day stays under the volume factor. The File Index
  signals (renamed files, new extensions) are planned as a second stage for workloads with the File
  Index on.
- Not covered: acting on an anomaly (no automatic snapshot protection or job pause). A possible later
  step is marking the known-good backup "protected" on PBS, which is a write and needs its own
  decision.
