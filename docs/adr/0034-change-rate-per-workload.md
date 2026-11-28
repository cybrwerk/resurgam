# 0034 — Change rate per workload

Status: Accepted (2026-11-28, design approved by the user). Data source checked live 2026-11-28 against
PBS 4.2 (read-only).

## Context

The question "how much data does this VM change per day?" comes up for three reasons: sizing a datastore
or an offsite link, explaining a customer's storage growth, and noticing a VM that suddenly changes far
more than usual (the baseline for ransomware detection, the next roadmap item). RESURGAM so far only
knew each snapshot's *logical* size, which is the whole disk every time.

## Facts this design relies on (PBS source and a live PBS 4.2)

- Every finished snapshot's manifest (`index.json.blob`) carries `unprotected.chunk_upload_stats`:
  `count`, `size`, `compressed_size`, `duplicates`. PBS writes it in `finish_backup()` from the backup
  session's own counters, summed over all archives of the snapshot.
- It only counts chunks the client actually **uploaded**. Chunks the client reused from the previous
  snapshot's index are not uploaded and not counted. `duplicates` are uploaded chunks the datastore
  already had (from another VM, or an older snapshot); they are included in `size` and
  `compressed_size`.
- Readable with `GET /admin/datastore/{store}/download-decoded?ns=&backup-type=&backup-id=&backup-time=&file-name=index.json.blob`,
  which needs `Datastore.Read`. RESURGAM's documented token already has it. The snapshot listing has no
  such figures.
- Live, VM 1204 at 14:00: `size` 478 MB, `compressed_size` 74.5 MB, 114 chunks, 2 duplicates. The client
  log for that backup says "484.0 MiB dirty of 100.0 GiB total".
- **Without a dirty bitmap** (a VM restarted since the last backup, a stopped VM, a new disk), QEMU reads
  the whole disk, but the client still compares every chunk against the previous snapshot's index and
  uploads only the ones that differ. Live: VM 2021 after its bitmap was "created new" read 64 GiB
  ("reused 61.92 GiB") and its manifest says `size` 2.24 GB; the day after, with a bitmap, 1.38 GB.
  Stopped VMs (no bitmap at all) show a few MB. So the figure means "what changed since the previous
  snapshot", whether or not the bitmap survived.
- **A full upload** happens when there is no usable previous snapshot: the first backup of a group, or a
  previous snapshot the client won't use as a base (deleted, failed verification, other encryption
  key). Then every non-zero chunk is uploaded and `size` is about the whole used disk. Most of those
  chunks already exist on the datastore, so they show up as `duplicates`.
- A copy made by a sync job carries the **source's** figures in its manifest (the manifest is copied).
- The manifest is signed, not encrypted, so encrypted snapshots should carry the same figures. Not
  confirmed live: no encrypted backup exists on the test PBS right now.

## Decision

1. **Collector.**
   - The four values are stored on `backup_snapshots`: `upload_chunk_count`, `upload_bytes` (= `size`),
     `upload_compressed_bytes` and `upload_duplicate_chunks`, plus `upload_stats_state`. The state is
     null = not read yet, `ok`, `absent` (the manifest has no stats, e.g. written by an old PBS) or
     `unavailable` (PBS answered 400/404 for the manifest, or the backup was pruned before RESURGAM read
     it: PBS still lists its group but not the backup).
   - After each datastore's inventory sync, the Collector reads the manifest of up to
     `change_rate_manifest_reads_per_pass` (default 200) snapshots that PBS still lists and that have no
     state yet, newest first. New snapshots are read on the next pass. Existing history is backfilled
     over the following passes: 3 300 snapshots take about 17 passes.
   - A network error or any other HTTP error leaves the state null, so the snapshot is tried again; after
     three failures the pass stops reading. A backup younger than 24 h without a manifest may still be
     running and is tried again too. A manifest is never re-read once it has a state; it doesn't change.
2. **Figures per snapshot.**
   - **Changed data** = `upload_bytes`: what changed in the guest since the previous snapshot,
     uncompressed, in 4 MiB chunk steps for VMs.
   - **Added to the datastore** = `upload_compressed_bytes × (1 − duplicates / count)`: the new data on
     PBS's disk, after compression and deduplication. The duplicates are not known per chunk, so the
     proportional share is an estimate.
   - A snapshot's changed data is **not counted as change** when it is a full upload (at least half of
     at least 16 uploaded chunks were duplicates), or when it is the oldest snapshot RESURGAM knows of
     the group. The oldest one may be the group's first backup, which uploads everything without
     duplicates; RESURGAM can't tell that apart from an older one whose predecessor was pruned, so it
     drops that single data point. Such snapshots still count as added data. Ransomware that encrypts a
     disk produces new chunks, not duplicates, so it is not mistaken for a full upload.
3. **Daily figures.** Per backup group, by UTC day: changed bytes, added bytes, backups, backups not
   counted. The 7- and 30-day averages are per day **over the time the uploads cover**, not over calendar
   days. Prune keeps only some older backups (live: 10 of a VM's 30 daily backups in the last 30 days),
   and each kept one still holds just the change since the backup before it; dividing by 30 calendar
   days showed 0.57 GB/day for a VM that changes 1.7 GB/day.
   - A backup's upload covers the gap to the previous backup RESURGAM knows of. RESURGAM keeps the rows
     of pruned backups, so after RESURGAM has watched a group for a while that is the real gap.
   - The gap is capped at the group's usual interval: the lower median of the gaps between its last 60
     known backups. History from before RESURGAM watched only shows the kept backups, a week or more
     apart, but each of them holds one interval's change. A backup that really came after a longer
     break (failed backups in between) is slightly overstated by this; that's accepted.
   - For a guest backed up several times a day, blocks rewritten between two backups count every time:
     the figure is what the backups transfer and store, not the unique change per day.
   - Window totals (sum of the backups with figures) are reported per workload, but are not used for
     sizing or ranking.
4. **Copies.** A group that is a copy (on an offsite-role datastore or in the namespace a sync job
   writes to, as in ADR 0032) carries the source's figures. Its change rate is shown, marked as a copy,
   but left out of datastore and customer totals so the same change is not counted twice.
5. **API.**
   - `GET /backup-groups/{id}/change-rate?days=` — daily series and the summary for one workload.
   - `GET /datastores/{id}/change-rate?days=&limit=` — the datastore's change per day (sum over its
     workloads) and the workloads adding the most data per day.
   - Customer billing gets the 30-day average changed and added bytes per day, for sizing. Billing
     itself stays on stored GB; change is not billed.
   - Tenant users see only their own groups, as with snapshots.
6. **Zabbix.** The datastore usage payload gets the added bytes of the last 24 h and the workload with
   the most added data in that time (name and bytes). Not one item per VM: that would be thousands.
7. **Ransomware baseline (next step).** The per-day history is what the anomaly check compares against
   (today's changed data vs. the median of the last 14 days).

## Live verification (2026-11-28, PBS 4.2, read-only)

- The backfill read 1 423 manifests in 7 Collector passes of 15–17 s (200 reads each). 1 967 older rows
  were pruned on PBS before they could be read and were marked without a call; the only rows left
  unread belong to groups or a datastore removed from PBS.
- Per backup the stored figures match the probe and the client logs (VM 1204: 478 MB changed with the
  bitmap reporting 484 MiB dirty; VM 2021 after a lost bitmap: 2.24 GB, the next day 1.38 GB).
- With the covered-time averages the 7- and 30-day figures agree (VM 2021: 1.73 / 1.70 GB per day;
  VM 1204, every 2 h: 6.53 / 6.55 GB). No full upload in the last 30 days on that PBS; the two oldest
  known backups of new groups were left out as `oldest_known`.

## Consequences

- One extra GET per snapshot, once. RESURGAM still never writes to PBS for any of this.
- Figures only exist for snapshots PBS still had when RESURGAM read them. Snapshots that were pruned
  before the first read stay without figures; the API reports how many snapshots in the window have
  figures.
- Host (`pxar`) backups use dynamic chunks; the figures mean the same, but the step size is not 4 MiB.
- Not covered: change per disk (the stats are summed over all archives), and the change since a VM's
  last *successful* backup when backups fail in between (the next snapshot carries the whole gap).
