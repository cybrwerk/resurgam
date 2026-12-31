# Changelog

Release notes for RESURGAM appliance releases. One `## <version>` section per release, newest
first -- `appliance/release/build-bundle.sh` copies the section for the version in `VERSION` into
the signed update bundle, where the appliance's Updates page shows it before you apply it.

## 0.3.9

Instant Recovery survives a PBS outage, backup plans in the configuration export, and a prune simulator that
matches PBS. Update the lab agent on your nodes too: the outage fix needs it.

- **Instant Recovery survives a PBS outage.** If PBS restarts or the network to it is gone, a VM running
  from its backup is now paused and continues by itself once PBS is back; the guest sees no disk error.
  Before, its disks stopped working for good and only Discard was left. The panel shows "Paused" with the
  reason, and there is a new critical alarm (`instant_recovery_interrupted`). If the node restarts, the VM
  is still lost. Needs the lab agent from this release; VMs already running from a backup keep the old
  behaviour. See ADR 0030 §8.
- **Failed mappings show the real reason.** Recovery Lab, Disk Mounts and Instant Recovery said "failed to
  parse output" when PBS refused to map a backup; now they show its message, e.g. "snapshot does not
  exist".
- **Backup plans are in the configuration export.** Each plan comes with the PVE and PBS jobs it manages,
  so after an import on a new appliance the plan takes over those jobs instead of creating a second pair.
  A job another plan already manages is reported as a conflict. Drift is not exported; the next check
  recomputes it.
- **The prune simulator now shows what PBS really does.** It treated the keep rules as independent and
  so showed some backups as pruned that PBS keeps: PBS runs keep-last, hourly, daily, weekly, monthly
  and yearly one after another, and a later rule doesn't count a period an earlier rule already kept.
  A prune job without any keep option keeps every backup (it showed "everything pruned"), and protected
  backups always stay. The simulator now uses the same algorithm as the deleted-backup detection.

## 0.3.8

Backup plans managed by RESURGAM, detection of deleted backups, scheduled report mails and a File Index
fix for Windows guests. Update from 0.3.7 in System Settings -> Updates (upload the bundle, or let the
update source find it on GitHub). Then update the lab agent on the lab node (Windows file indexing fix)
and re-import the Zabbix template (revision 0.3-10).

- **File index on Windows guests (guest agent methods) works with real amounts of data.** Reading the
  listing back no longer times out after about 120,000 entries. The cause was a 5-second limit per read
  inside Proxmox VE's guest-agent file read, which a Windows guest agent missed on ~1 MB chunks. The
  listing is now written in chunks of at most 256 KiB. Tested on PVE 9.3 with a Windows guest:
  228,660 entries, no timeouts. Needs the lab agent from this release (see ADR 0021).
- **Scheduled report mails.** Each tenant can get its Recovery Evidence report as a PDF by mail, monthly
  (previous calendar month) or quarterly (previous quarter), on a day you choose (Tenants → a tenant, or
  the Customer Panel → "Report mailer"). Every mailed PDF is archived in the report history with its
  checksum, which is also in the mail. Switching it on starts with the next period; "Send now" mails the
  current one right away. If sending fails, the mailer retries hourly with the same PDF. The old "Report
  notifications" address on the tenant's notification form, which never sent anything, has moved into
  this panel and starts switched off. The appliance host gets the PDF libraries the scheduler needs
  (installed by the update). See ADR 0039.
- **Deleted backups are detected.** RESURGAM now notices every backup that disappears from PBS, not
  only whole workloads. A removed backup no longer shows up in snapshot lists, restore pickers or the
  File workspace. Each removal is checked against your PBS prune jobs, replayed with PBS's own
  algorithm: what prune or a "remove vanished" sync job removes stays quiet. Deleting a workload's
  newest or a protected backup raises a critical alarm. Deleting backups the prune jobs would have kept,
  many at once without a prune job, or all of a workload's backups raises a warning. *Reporting →
  Deleted Backups* lists them; platform admins accept a deliberate deletion with a reason. The Zabbix
  template has two new items and triggers; re-import it. Backups already gone before
  the update raise nothing. Also fixed: when PBS didn't answer the namespace listing, the Collector
  could mark every namespaced workload as removed. See ADR 0040.
- **Backup plans (Jobs → Backup Plans).** Define backups in RESURGAM: guests by VMID list, PVE pool or
  PVE tags (RESURGAM keeps the job's VMID list in line with the tags), schedule, PBS storage and
  retention. RESURGAM writes a PVE backup job and a PBS prune job on the storage's namespace. Saving
  writes nothing; the preview shows every field it will write and how many existing backups the new
  retention would delete, and apply writes exactly that. A managed job changed, deleted or switched off
  directly on PVE or PBS raises an alarm (critical when the backup job is gone or off); restore
  RESURGAM's version or adopt the change. Existing PVE jobs can be adopted into a plan without changing
  them. Zabbix template revision 0.3-10 adds two items. See ADR 0041.

## 0.3.7

Chat and webhook notifications, and malware scans of container and host backups. Update from 0.3.5 or
0.3.6 in System Settings -> Updates. The lab agent and the Zabbix template do not need an update.

- **Chat and webhook notifications.** Alarms can now go to Microsoft Teams (Workflows webhook), Slack,
  ntfy, Gotify or any webhook, next to the alert mail: the same summaries, one message per change (new,
  escalated, resolved, optional reminders), never one per alarm. Channels belong to a tenant (Tenants →
  a tenant → "Chat and webhook notifications") or to the platform (System Settings → Notifications); a
  platform channel gets every alarm, including those without a tenant, such as guests no backup job
  covers. Every channel has a "Send test" button. Webhook URLs, topics and tokens are stored encrypted and
  never shown again. Tenant admins can set up channels for their own tenant, but only to public HTTPS
  addresses -- checked against the resolved address on every connection, so a tenant can't make the
  appliance call into your management network. The generic webhook can sign its requests with HMAC-SHA256.
  The configuration export includes the channels without their targets; enter those again after an import.
  See ADR 0038.
- **Malware scans of container and host backups.** The YARA scan now covers container (CT) and host
  backups too, not just VMs. They are scanned on the appliance itself with the Proxmox file-restore tools,
  so they need no scan cluster and no helper VM. Nothing is restored as a folder or mounted; each file is
  checked and deleted again. As with VMs, only files changed since the last scan are read again, either
  one by one or as a single pass through the archive, whichever is faster. Same triggers (by hand, after
  a change anomaly, daily), same results, alarm and Zabbix items. See ADR 0036, stage 2.

## 0.3.5

Follow-ups to 0.3.4: PBS task warnings, more in the Recovery Evidence report, a 3-2-1 fix found in a
live PBS-to-PBS sync test, and two Recovery Lab setup fixes from a live run. Update from 0.3.4 in
System Settings -> Updates. Then re-import the Zabbix template (revision 0.3-8). The lab agent does
not need an update.

- **PBS tasks with warnings are no longer errors.** A task PBS ends with `WARNINGS: n` (e.g. a verify
  that finished with a few warnings) now has its own status `warning`: yellow in Tasks and Jobs,
  not listed as a failed job in the Recovery Evidence report, and a garbage collection with warnings
  still counts as the last GC run. Zabbix gets a separate "ended with warnings" trigger at Warning
  priority (template revision 0.3-8; re-import it). Tasks the Collector still sees on the PBS are
  re-classified at the next sync.
- **3-2-1: pruned backups no longer count as "not copied".** The offsite check counted every
  backup RESURGAM had ever seen, including ones PBS had pruned long ago: a workload with 24
  backups on PBS showed 695 uncopied ones, and the lag could be measured from a backup that no
  longer exists. Only backups PBS still lists count now. Found in a live PBS-to-PBS sync test.
- **Recovery Evidence: client-side encryption per workload.** The encryption section used to cover
  only TLS to the PBS. It now also lists, per workload, whether its newest backup is encrypted,
  signed only or not encrypted, the key fingerprint, and whether RESURGAM's key store holds that
  key -- with a warning for encrypted workloads whose key is not stored.
- **Recovery Evidence: capacity.** A new section per datastore holding the tenant's backups: fill
  level and "full in N days" from the same forecast as Capacity & Trends (percentages only, since a
  datastore may also hold other tenants' backups).
- **Lab compute: rebuilding a template no longer leaves the old one behind.** The probe appliance
  and share helper template builds offer "Remove the previous template" (on by default when one
  exists): after a successful build RESURGAM deletes the template it replaced -- only one it built
  itself (template flag and RESURGAM's template name) and only while no lab run, Disk Mount or
  malware scan on the cluster still uses it; the build log says what happened, the audit log records
  it. API: `replace_previous` on the template build requests, `previous_template` in the job result.
- **Lab compute: templates get VMIDs from 9000 up.** An empty "Template VMID" used PVE's next free
  VMID, which put a new template between the production VMs (e.g. 107). It is now the lowest free
  VMID from 9000 up (`GET /pve-clusters/{id}/lab-setup/next-vmid` too).
- **API docs: the real 422 body.** /docs showed FastAPI's `{"detail": [...]}` for validation errors;
  it now documents what RESURGAM actually returns (`ErrorResponse`: `code`, `message`,
  `correlation_id`, `details.errors`), with an example. All error fields are described.

## 0.3.4

PVE 9.3 API token policy support, plus fixes from the full function test of 0.3.3 against PVE 9.3.1 and
PBS 4.2 (2026-12-03). Update from 0.3.3 in System Settings -> Updates (upload the bundle, or let the
update source find it on GitHub). Then update the lab agent on the lab node (YARA scan cancel) and
re-import the Zabbix template (revision 0.3-7).

- **No more HTTP 500 for long secrets.** bcrypt 5 refuses input over 72 bytes. A local or break-glass
  login with a longer password now gets the normal "wrong password" answer, and setting such a
  password is refused with `password_too_long` (422). A `/lab-agent/*` call with a user session
  instead of the agent's token now gets 401 instead of 500. Passwords stored before keep working.
- **Single sign-on without a provider**: `GET /auth/oidc/login` sends the browser back to the login
  page with "Single sign-on is not set up" (`oidc_not_configured`), or "provider cannot be reached"
  (`oidc_unavailable`), instead of an error page.
- **Maintenance mode message with a comma**: PBS 4.2 accepts it but then fails to write its own
  datastore config. RESURGAM now says so (`maintenance_message_comma`, 422; nothing was changed on
  the PBS) instead of an opaque PBS error.
- **"Index now" no longer waits behind scheduled indexing**: manual file-index jobs are taken first,
  at the next checkpoint of a running scheduled job (minutes instead of hours on large VMs).
- **Recovery Evidence PDF**: dates and times read `2026-12-03 11:27 UTC` instead of
  `2026-12-03 11:27:53.419450+00:00`.
- **File indexing of VMs is much faster.** Each directory looked up the group's previous entries
  without a fitting index, a full table scan (4.2 s per directory on a 6.2M-row index, 5-9 hours for
  a 229k-file VM). It now uses the snapshot/path index (45 ms). If the `proxmox-file-restore`
  helper VM stops answering mid-walk ("client error (Connect)"), the directory is tried again
  instead of failing the job.
- **File indexing survives a restart or update.** A job whose worker stopped (appliance update,
  restart, crash) used to fail after 10 minutes ("worker heartbeat timed out") and start over from
  scratch the next night. It now continues from its checkpoint, up to 3 times; only a job that stops
  the worker every time still fails. Migration 0081.
- **Allowed restore storages are enforced.** A PVE cluster's `allowed_target_storages` was stored
  but not checked. A restore plan or Instant Recovery to another storage now fails its storage
  check, and the Restore Center only offers allowed storages. Empty list = every storage.
- **Cancelling a YARA scan takes effect sooner**: also while disks are mapped and the helper VM
  boots, not only once it is scanning. Needs the lab agent update.
- **Instant Recovery "Move to storage" shows a percent** per disk, read from PVE's move task.
- **Guest-exec indexing after a backup** books the job against the snapshot that backup made, not
  a newer one, when the lab agent relays the trigger late.
- **PBS sync jobs between two datastores of the same PBS** (no remote) no longer break
  `GET /pbs-instances/{id}/sync-jobs` with HTTP 500. `GET /audit-events?actor_user_id=` with a value
  that is not a user ID is now a 422 instead of a database error.
- **API docs**: every response field and every query/path parameter now has a description in /docs.
- **API token expiry and the PVE 9.3 token policy** (ADR 0037): PVE 9.3 can require API tokens to expire
  (datacenter "API token policy"). Under such a policy, "Let RESURGAM create its own token" failed ("the
  datacenter token policy requires an expiration date").
  - RESURGAM now reads the policy and creates a compliant token: the maximum lifetime, 365 days if only
    an expiry is required, or the lifetime you enter ("Token lifetime (days)"; refused if longer than the
    policy allows). PBS tokens can get a lifetime too.
  - For a token created by hand, enter its expiry date ("Token expires on"; also when rotating it under
    Administration → Credentials).
  - Alarms 30 and 7 days before a token expires and once it has expired (Dashboard, alert mailer), a
    badge in the PVE cluster and PBS instance lists, and "token_expired" in the connection check.
  - "Renew token" creates a new token under a dated name and deletes the old one.
  - Optional auto-extend per PVE cluster: with one extra right (User.Modify on a PVE group that holds only
    RESURGAM's service user; the page shows the commands) RESURGAM extends its own token before it expires,
    within the policy's maximum. Audited; an alarm if PVE refuses (e.g. the policy forbids extending).
  - Zabbix: expired and soon-expiring tokens with triggers (template revision 0.3-7; re-import it).
  - API: `token_lifetime_days` in `credentials`, `token_expires_at` and `delete_replaced_token` on PVE
    cluster / PBS instance create and update, `api_token_expires_at` in their responses, `expires_at` on
    `/credentials`, `GET /zabbix/api-tokens`, `POST /pve-clusters/{id}/token-auto-extend/check`,
    `PUT /pve-clusters/{id}/token-auto-extend`, alarm types `api_token_*`. Migration 0080.

## 0.3.3

Change rate, change anomalies and a YARA malware scan on top of 0.3.2, plus fixes for PVE 9.3. Update
from 0.3.2 in System Settings -> Updates (upload the bundle, or let the update source find it on
GitHub). Then update the lab agent on the lab node (YARA scan, Disk Mounts and Windows file indexing
fixes) and re-import the Zabbix template (revision 0.3-6).

- **Change rate per workload** (ADR 0034): how much each VM, container and host changes per day,
  from PBS's own upload statistics in every backup's manifest. It shows both the changed data in the
  guest and the new data on the datastore after compression and deduplication, with 7- and 30-day
  averages that pruned backups don't lower.
  - The Backups pages get a "Change rate" button per workload with a 30/90-day chart.
  - Capacity & Trends shows what the backups add per day and the workloads adding the most.
  - Tenant usage shows the change per tenant, for sizing only (not billed).
  - Zabbix gets the data added in the last 24 h per datastore and the largest single workload
    (re-import the template).
  - The Collector reads each backup's manifest once and backfills existing history over its next
    runs. Migration 0076.
  - API: `GET /backup-groups/{id}/change-rate`, `GET /datastores/{id}/change-rate`, new fields on
    snapshots and customer billing.
- **Change anomalies (possible ransomware)** (ADR 0035): every backup is compared with the 14 days
  before it. A backup that changed at least 5× more than usual, or whose data suddenly no longer
  compresses, raises a warning; both together are critical ("Possible ransomware").
  - New page Reporting → Change Anomalies: the signals, the last backup before it as suggested restore
    point, and "Accept as normal" with an audited reason (platform admins). Thresholds (factor,
    minimum change) are settings on the same page.
  - Alarms on the Dashboard and through the alert mailer, a badge on the workload in the Backups
    pages, suspicious backups marked in the change-rate view.
  - Zabbix: suspicious and critical workload counts with triggers (template revision 0.3-5).
  - API: `GET /change-anomalies`, `POST /change-anomalies/acceptances`,
    `PUT /change-anomalies/thresholds`, `GET /zabbix/change-anomalies`. Migration 0077.
- **Malware scan (YARA)** (ADR 0036): VM backups are checked for known malware with YARA rules, in a
  disposable helper VM without network.
  - The helper is a clone of the Disk Mounts share helper template; no new template is needed. It
    opens the backup's disks read-only, and the lab node never opens the backup's file systems.
  - Only files changed since the workload's last scan are read again. Every file is read when the
    rules change, every 30 days, or on request.
  - Scans start by hand, automatically after a change anomaly (the suspicious backup and the last
    one before it), or daily per workload.
  - New page Reporting → Malware Scan: verdict per scan (clean, hits, incomplete), every hit with
    file and rule, the last clean backup per workload, and accepting false positives with an audited
    reason. A "Scan" button per VM in the Backups pages and on the change-anomaly page.
  - Critical alarm and a "Malware" badge when the newest scanned backup has hits. Zabbix: workloads
    with hits, failed and queued scans (template revision 0.3-6).
  - Rules: none are shipped. Load YARA Forge (core or extended, weekly updates) and/or upload your own
    `.yar` files; every change is compile-checked with the YARA-X 1.25.0 engine in the appliance image.
  - API: `/yara/*`, `GET /zabbix/yara`, lab agent `/lab-agent/yara-scan-jobs/*`. Migration 0078.
  - The helper runs with the node's own CPU type (`cpu: host`): `yr` dies on reduced CPU models.
- **Fixed: Disk Mounts could boot the helper from the backup's disk.** When the backed-up VM was made
  from the same cloud image as the share helper, its disk carries the same root partition ID, and the
  helper started from the backup's read-only copy instead of its own disk: setup never ran and the
  mount timed out. The backup's disks are now attached only after the helper has booted. Update the
  lab agent on the lab node.
- **Restore over a different guest on PVE 9.3** (ADR 0014 addendum): since PVE 9.3 every guest has a
  permanent identity, and PVE refuses to restore a backup over a guest it was not made from.
  - The restore checks now compare the backup with the guest at the target VMID ("Guest identity")
    and stop the plan before PVE would refuse it.
  - New option "Overwrite a different guest" when restoring into an existing VMID. It is sent to
    PVE (`allow-identity-mismatch`) only on nodes with 9.3 or later; the guest keeps its own identity.
    Recorded in the audit log.
  - Rolling a guest back to its own backup, and backups or guests from before 9.3, need nothing.
  - API: `allow_identity_mismatch` on `POST /restore-plans`. Migration 0079.
- **Fixed on PVE 9.3: a taken VMID was reported as an error.** PVE 9.3 words "VMID already taken"
  differently, and RESURGAM read it as a connection error:
  - The restore check said "could not verify" instead of "already in use".
  - The Restore Center's free/taken badge showed an error.
  - A lab template build with a taken VMID failed with a PVE error instead of "VMID taken".
  - A Recovery Lab run of an application group with several members failed whenever one of the next
    VMIDs was taken, instead of skipping it.
- **Fixed: file indexing of Windows VMs over the guest agent** (`guest_exec_live`,
  `guest_exec_ephemeral`): on a Windows 10 guest (PVE 9.3, guest agent 108.0.2) the file scan never
  started. Launching it timed out and the guest agent stopped answering until the VM was restarted.
  The scan script is now sent to PowerShell base64-encoded (`-EncodedCommand`), which the agent
  launches at once. Reading a large scan result back can still time out on Windows; `external_mount`
  stays the recommended method.

## 0.3.2

Monitoring, capacity and 3-2-1 on top of 0.3.1: a Zabbix template, a "full in N days" forecast, 3-2-1
gap detection, S3-backed datastores and a one-line installer for Proxmox VE. Update from 0.3.1 in
System Settings -> Updates (upload the bundle, or let the update source find it on GitHub).

- **Zabbix monitoring**: a ready-made Zabbix 7.0 template, "RESURGAM by HTTP" -- API availability,
  usage of every datastore (warning at 80 %, high at 90 %, and when RESURGAM stops measuring), and
  status and age of the newest backup, verify, prune, garbage collection and sync task per PBS. New page
  Administration → Zabbix monitoring: a wizard that creates the read-only API token, downloads the
  template with this appliance's address filled in, and lists every value to enter in Zabbix. Manual
  section "Zabbix monitoring". API: `GET /zabbix/setup`, `/zabbix/template`, `/zabbix/ca-certificate`;
  `/zabbix/datastores/usage` now also returns `age_seconds`.
- **Capacity forecast**: Reporting → Capacity & Trends shows each datastore's net growth per day
  (last 30 days, after prune and garbage collection) and when it will be full. New alarm *datastore
  full soon* (warning at 30 days, critical at 14), not raised when the usage alarm already says the
  same. Zabbix gets `growth_bytes_per_day` and `days_until_full` with "full within weeks/days"
  triggers (template 0.3-2). Manual section "Capacity forecast". API: `forecast` on
  `GET /datastores/{id}/usage`.
- **Fix: usage history froze.** `GET /datastores/{id}/usage` returned the *oldest* 500 measurements,
  so with the default 15-minute sync the latest values and the 24 h / 30 day change figures stopped
  moving after about 5 days. It now returns the newest 500 and looks up the baselines separately.
- **3-2-1 gaps** (ADR 0032): new page Reporting → 3-2-1 Gaps.
  - *Unprotected guests*: PVE guests no backup job covers, or only a disabled one (from PVE's own
    "not backed up" list plus each job's guest list). Alarm *guest not backed up*, one per cluster.
  - *Offsite copies*: for every workload, whether its copy on another PBS is current, behind or
    missing, following the PBS sync jobs (pull and push, namespaces, `max-depth`, group filters).
    Thresholds default to 36 h (warning) and 72 h (critical). A workload without any sync job raises
    an alarm only when its protection policy requires Sync/DR.
  - Intended gaps can be accepted by a platform admin with a reason and an optional end date. The
    history is kept, never edited, and shown to auditors.
  - The Recovery Evidence report's "1 offsite" leg now uses this per-workload result. Before, it
    counted any sync job on the datastore as offsite protection.
  - Zabbix gets 3-2-1 items (unprotected guests, offsite gaps, largest lag) with triggers. The collector now also lists push sync jobs and local
    sync jobs (a local sync job made the collector fail before).
- **S3-backed datastores** (PBS 4.x, ADR 0033): RESURGAM recognizes datastores in an S3 object store
  and shows bucket and endpoint.
  - They count as offsite for 3-2-1: a copy into one is an offsite copy even on the same PBS, and a
    backup stored on one shows "Stored in S3". A platform admin can mark an endpoint as on-site, with
    a reason (3-2-1 Gaps → S3 endpoints, audited).
  - Capacity: PBS reports the local cache filesystem as an S3 datastore's usage. RESURGAM now labels
    it as the cache, shows the data in the bucket (from the last garbage collection) and the S3
    traffic of the last 30 days, and does not forecast a "full" date for it. Before, the cache disk was
    shown as the datastore's size.
  - Billing: the per-GB estimate uses the bucket size. Pricing plans get an own, optional price per GB
    in S3 (`price_per_s3_gb_month`); left empty, S3 data is not charged (for an S3 provider paid some
    other way). Billing reports the S3 share as `estimated_s3_bytes`.
  - API: `GET /s3-endpoints`, `PUT /s3-endpoints/{id}/location`; new S3 fields on datastores, usage
    measurements and the Zabbix datastore payloads.
- **One-line installer for Proxmox VE**: run
  `bash -c "$(curl -fsSL https://raw.githubusercontent.com/cybrwerk/resurgam/main/appliance/pve-install.sh)"`
  as root on a PVE node. It asks for VM ID, storage, bridge or SDN VNet, VLAN, DHCP or static address
  and size, downloads the release image, checks it against `SHA256SUMS`, creates the VM and waits until
  RESURGAM answers. `--yes` with `RESURGAM_*` variables runs it unattended. README section "Quick
  install".

## 0.3.1

Encryption keys, safer sign-in and fixes on top of the first public beta. Update from 0.3.0 in
System Settings -> Updates (upload the bundle, or let the update source find it on GitHub).

- **Backup encryption is visible** (ADR 0031, stage 1): every backup shows whether it is client-side
  encrypted and with which key (fingerprint), the workload list shows it for the newest backup, and a
  datastore lists the keys its backups use. New alarm when a workload's newest backup uses a different
  key, or none, than the one before it -- older and newer backups then need different keys to restore.
  Filled in by the next inventory sync.
- **Encryption key store** (ADR 0031, stage 2), Administration → Encryption keys: any number of PBS
  encryption keys, stored by fingerprint. RESURGAM now uses exactly the key a backup was made with,
  and no key for unencrypted backups -- before, one key per datastore broke every unencrypted backup
  in that datastore. Keys can be downloaded as keyfile or as a printable key sheet (PDF with QR code),
  and all keys exported to one passphrase-encrypted file and imported into another RESURGAM. Each
  download or export needs your password or authenticator code, is written to the audit log and
  announced to the platform admins by mail. Tenant admins see their tenant's keys on the tenant panel
  and may download them only if a platform admin allows it for that tenant. New alarms: backups
  whose key RESURGAM does not have; keys without a confirmed copy outside RESURGAM. Keys uploaded per
  datastore before are moved into the store automatically. Starting an Instant Recovery, Disk Mount
  or lab run on a backup whose key is missing now says so up front.
- **Key downloads resist password guessing**: a wrong password or authenticator code when confirming
  a key download, key sheet or export is written to the audit log (`step_up_confirmation_failed`);
  after 5 within 15 minutes that account cannot confirm anything until the 15 minutes have passed
  (API: `429 confirmation_locked`).
- **Sign-in resists password guessing**: 5 wrong passwords or codes within 15 minutes lock that
  sign-in for the rest of the 15 minutes, even for the right password -- local sign-in (per email
  address), break-glass, authenticator and recovery codes, and changing the password. A successful
  sign-in starts the count again; the sign-in page says how long to wait (API: `429 login_locked`).
  See the manual, "Too many wrong passwords".
- **Host backups with other archive names**: files from a host backup whose archive is not called
  `root.pxar` (for example `proxmox-backup-client backup data.pxar:/srv`) can now be downloaded,
  zipped and indexed -- before, browsing worked but every download failed. A host backup with several
  archives shows each one as a top-level folder.
- **Wrong address**: opened under any name or IP other than `RESURGAM_DOMAIN`, the appliance now says
  which address to use instead of showing an empty page (API: `421 unknown_host`).
- **Ephemeral file indexing** is marked experimental. It waits for the temporary copy to finish
  booting and is more patient with its guest agent, but it needs fast PBS storage.
- Security updates of third-party packages (Pillow, Authlib, PyJWT, brotlicffi, Mako, Vite and
  others).

## 0.3.0 — first public beta

The first public beta. Everything from the 0.2.x test releases, run through a full function test
against a real PVE 9.2 / PBS 4.2 pair before release. Read the [beta notes](docs/BETA.md) before
deploying: tested versions, known limitations, how to give feedback.

Highlights since the last public notes:
- **Instant Recovery** (0.2.13–0.2.15): start a VM straight from its PBS backup within minutes,
  move it to storage while it keeps running, or discard it.
- **Restore isolation** covers every network card of a restored guest (0.2.15).
- **Disk Mounts** and **agent-built lab templates** work on PVE 9 (0.2.15).
- **Recovery Lab** waits for guests booting from their backup and cleans up after itself on the
  node (0.2.15).
- **Safeguards:** nobody can lock out the last platform admin; datastore maintenance messages may
  contain commas (0.2.16).

New in 0.3.0:
- **File indexing (guest agent):** starting the file scan is retried when the guest agent does not
  answer in time (a guest still booting from its backup). The scan takes a lock in the guest first,
  so a retry can never run two scans side by side.

## 0.2.16

Pre-beta test release (the public beta will be 0.3.0).

From the second part of the function test (2026-11-21), on the parts that touch production:
- **Users:** nobody can disable their own account, and the last active platform admin can neither
  be disabled nor lose that role (the break-glass account does not count). Before, an admin could
  lock everyone out except break-glass.
- **Datastore maintenance mode:** a message containing a comma (for example "Storage upgrade, back
  at 14:00") was rejected by PBS. Messages are now sent quoted, as PBS expects.
- **File indexing (ephemeral method):** the temporary VM's overlay was placed on the tenant's target
  storage, which PVE refuses for LVM storages; it now always uses the lab agent's overlay storage.

Known problem: ephemeral indexing can still fail on guests that boot slowly from their backup (the
guest agent answers, but starting the file scan times out).

## 0.2.15

Pre-beta test release (the public beta will be 0.3.0).

Fixes from a full function test on a real PVE 9 / PBS 4 appliance (2026-11-21).
- **Restore, network isolation:** a full restore now handles every network card, not just the
  first. "Isolated" without an isolated bridge configured used to change nothing at all, so a
  restored VM kept its production networks (VLANs) and would have joined them when started. Now:
  "none" and "isolated" without a bridge unplug every card in place (`link_down=1`), "isolated"
  with a bridge moves every card there, "custom" connects the first card and unplugs the rest.
  Card models and MAC addresses are kept. Containers go through the same step.
- **Restore Center and Disk Mounts:** backups without any tenant (neither the backup group nor its
  datastore assigned to one) can be picked ("No tenant"). Before, they could not be selected in the
  wizard at all.
- **Recovery Lab:** the guest-agent check (Level 1) waits up to 15 minutes for a guest booting
  from its backup instead of failing on the first try. A run that was never started (for example
  because its lab network is missing) no longer starts by itself when polled.
- **Recovery Lab cleanup:** the lab agent now also removes the backup mappings of a run's VMs and
  the probe appliance's cloud-init file once the run's VMs are gone. Both stayed on the node before.
- **Disk Mounts** work again: the agent's guest-agent check used a command name PVE rejects, so no
  share helper ever became ready, and the helper's script could not be started directly.
- **Lab templates built by the paired agent** (probe appliance, Disk Mounts helper) work on PVE 9:
  the tool check failed under the node's `/bin/sh`, and PVE 9 refuses the seed ISO from a plain
  path (it now sits on the snippet storage as an ISO volume and is removed afterwards).

## 0.2.14

Pre-beta test release (the public beta will be 0.3.0).

Instant Recovery fixes from the first test on a real PVE 9 / PBS 4 (ADR 0030, "Live verification
results"). Tested there: Windows 11 with EFI and TPM starts from its backup, and the live move to
storage, Finish, Discard and an agent restart work.
- VMs with a TPM start again: the TPM state is attached as v2.0 right away (PVE refused changing the
  version after the import).
- Isolated network without a chosen bridge: the NIC keeps its VLAN tag, so it can't end up on the
  bridge's untagged network if someone sets its link up.
- If PBS restarts or the connection to it drops while a VM runs from its backup, the VM's disks stop
  working for good (the backup mapping does not reconnect). The agent now reads from every mapping
  once a minute and marks the Instant Recovery as failed after two failed reads (about two minutes),
  with an alarm; Discard cleans it up. The warning in the panel and the manual says so plainly.
  Keeping such a VM alive through a short PBS outage is not possible yet.

Upgrading the lab agent: pair the node again after the update (PVE clusters → the cluster → Set up
lab compute → Lab agent).

## 0.2.13

Pre-beta test release (the public beta will be 0.3.0).

New: **Instant Recovery** (VMs only, ADR 0030). A VM starts straight from its PBS backup within
minutes instead of waiting for a full restore; its disks are moved to storage later, while it
keeps running.
- Restore Center: choose **Instant Recovery** as the restore method. It uses the same wizard,
  checks and four-eyes approval as a full restore. The VM runs on the node of the cluster's lab
  agent and gets the backup's own hardware config (machine type, controllers, NIC models, UUID).
- **Move to storage** copies each disk to the target storage while the VM runs (PVE disk move,
  one disk after another, optional bandwidth limit). Afterwards it is an ordinary VM.
  **Discard** deletes the VM and everything written since the start. The backup is never written to.
- The original network is refused while the original VM runs, and MAC addresses are only kept
  when the original VM is not running. RESURGAM never stops or changes the original VM.
- "VMs running from backups" in the Restore Center lists every Instant Recovery still using a
  backup, with how much it wrote and how full the overlay storage is.
- Alarms: a VM running from its backup longer than 24 h (adjustable per cluster), overlay
  storage 80 % full, and a failed Instant Recovery that left something behind.
- PBS connections show a warning while a VM reads from them. Setting a datastore to maintenance
  mode asks for confirmation first.
- PVE clusters: new switch **Allow Instant Recovery** (off by default). The cluster needs a paired
  lab agent and an overlay storage, both set up with the existing setup wizard.

Known problems, fixed in 0.2.14: a VM with a TPM fails to start, and a PBS outage while a VM runs
from its backup goes unnoticed.

## 0.2.12

Pre-beta test release (the public beta will be 0.3.0).

File indexing:
- Backups taken several times a day kept losing their index: the scheduled run indexed the
  newest snapshot, and PBS pruned it a few hours later. For such backups the schedule now indexes
  the last snapshot of the previous day, the one PBS keeps as the daily. Backups taken once a day
  are unchanged and still get their newest snapshot.
- RESURGAM now reads each PBS server's timezone (PBS counts prune days in it). It is shown in the
  PBS connection's details as **Server timezone**.

## 0.2.11

Pre-beta test release (the public beta will be 0.3.0).

New in the GUI:
- Datastores: **Encryption key** (admins only). Upload or paste the PBS key file of a datastore
  with client-side encrypted backups, replace it, or remove it. RESURGAM needs it to index, browse
  and restore files from those backups. A stored key shows as "Key stored"; the key itself can
  never be displayed again. Password-protected keys are rejected (PVE doesn't support them either).
- Backup jobs: a job disabled "for N hours" now has **Change** next to "Cancel timer", to set a
  new duration counted from now.

File indexing:
- The Windows Update download cache (Delivery Optimization) is skipped by default. Backups still
  on the unchanged default list get it automatically; edited lists are left alone.

## 0.2.10

Pre-beta test release (the public beta will be 0.3.0).

File indexing (from a live run on a Windows 11 and a Linux Mint VM):
- Windows compatibility folders (`Dokumente und Einstellungen` / `Documents and Settings`,
  `Programme`, `Anwendungsdaten`, `Startmenü/Programme` and similar) are skipped by default. They
  only point to other folders, so `Users` and `Program Files` were indexed twice. English and
  German names are covered; for other Windows languages, add the names to the backup's exclude
  list.
- Also skipped by default: `Windows/servicing/LCU` (unpacked Windows updates), Timeshift system
  snapshots and `/usr/share/icons`. Together these were most of the entries on the test VMs.
  Backups still on the unchanged default list get the new patterns automatically; edited lists
  are left alone.
- A folder no longer goes missing from the index when PBS briefly reports a lock error while
  listing it; the listing is retried.
- The database container gets more shared memory, so maintenance (VACUUM) of a large File Index
  no longer fails.

## 0.2.9

Pre-beta test release (the public beta will be 0.3.0).

New:
- Backup jobs: "Disable" can re-enable the job automatically after a number of hours (up to 7
  days). The timer is shown on the job and can be cancelled or changed; the scheduler re-checks
  PVE before switching the job back on.
- Personal API tokens (Profile -> API tokens): each token carries only the roles you pick (from
  the roles you hold yourself), is read-only by default, can be limited to client IP ranges, and
  always expires (at most 18 months). Admins see and can revoke every user's tokens.

File indexing (from a full live run on a real appliance):
- Scheduled indexing indexes only the newest snapshot of each enabled backup instead of queueing
  its whole history (a VM with hundreds of snapshots no longer gets hundreds of jobs). Older
  snapshots can still be indexed on demand.
- Linux kernel headers (`/usr/src/linux-*`) and kernel modules (`/lib/modules`) are skipped by
  default -- they were 75% of a typical Ubuntu VM's index. Backups still on the unchanged default
  list get the new patterns automatically; edited lists are left alone.
- VM indexing is much faster: the pause between folder listings is down from 0.2 s to 0.05 s.
- The file-index and file-restore workers wait for the database at boot instead of crashing once.

## 0.2.8

Security and reliability fixes from a full review of 0.2.4-0.2.7.

Security:
- Lab node pairing: the one-time code no longer travels in the unverified first download; the
  command passes it to the script, which uses it only over the appliance-CA-verified connection.
  Cluster names with control characters are refused and never reach the pairing script raw.
- Mandatory MFA: an enrollment token is single-use and only valid until its own factor is set up
  (no replay, no stale tokens after another enrollment or an admin reset).
- Branding logo: only PNG, JPEG or WebP (checked by content, max. 1 MB); served with nosniff and a
  sandboxing CSP. The web server sends nosniff, Referrer-Policy and X-Frame-Options headers.
- The backend container now sees only the appliance's CA certificate (new `ca-export` sidecar),
  no longer Caddy's private keys.
- Update source: the stored token is never sent to another host (test with a changed URL, or a
  saved repository on a different host clears it); no token over plain HTTP after a redirect.
- Lab agent: storage volumes it may delete are restricted to its own snippets.
- Break-glass is always a platform admin, so emergency access can actually fix an MFA lockout.

Fixes:
- Lab agent survives backend outages (e.g. during an appliance update) without losing a running
  template build or its result.
- Backup Jobs -> Run now: no more missing log lines, long logs are fetched to the end, the job's
  retention settings now apply as on a scheduled run, guests on other nodes are reported.
- File restore: browsing and downloads run in separate lanes -- a long ZIP no longer blocks
  everyone's file browser; very long file names no longer crash the worker; running jobs can be
  cancelled.
- Disk Mounts: teardowns can no longer hang in "stopping" (gives up after 10 attempts; admins can
  force-finish); static addresses inside the lab uplink range are refused; deleting a cluster
  with ended mounts works (active ones must be stopped first).
- SSH-guided and agent-run lab setup jobs no longer run at the same time on one cluster.
- Mail settings: an SMTP password can be set again after it was cleared.

UX and docs:
- Success messages look like success; Disk Mounts usable on phones; Updates tab shows a summary
  with Edit/Remove and an "available" badge; Run now uses the job's name and respects permissions;
  recovery codes can be copied/downloaded during enrollment; the last required factor can't be
  removed from the profile; white-label app title used in more places; German wording cleaned up.
- Operator guide in the manual (pairing, Disk Mounts, Run now, MFA incl. lockout recovery,
  white-label); config export now includes the global MFA switch, the app title and the update
  source (never its token). ADR 0028 (mandatory MFA).

New:
- Dashboard: "Overdue Backups" opens in a window with every overdue workload -- tenant, datastore,
  last backup and age, sortable, searchable and filterable by status.
- Alert mailer per tenant: alarm mails (overdue/critical backups by protection policy, datastore
  capacity) to one or more recipients, warnings or critical only, optional resolved mails and
  reminders, test mail, delivery status with automatic retry. One summary mail per change, never one
  per alarm. Included in the configuration export.
- API documentation from the WebGUI: account menu -> "API documentation" (Swagger UI) and "Download
  OpenAPI (JSON)". The docs now live at `/api/docs`, `/api/redoc` and `/api/openapi.json` (were
  `/docs` and `/openapi.json`, which the appliance's proxy never forwarded).

API changes: new `GET`/`PUT /customers/{id}/alert-mailer` and `POST /customers/{id}/alert-mailer/test`;
`PUT /customers/{id}/notification-settings` leaves the alarm fields unchanged when they are omitted, and
`alarm_notification_email` may hold several comma-separated addresses. `POST /pve-clusters/{id}/backup-jobs/{job}/run` returns `skipped` (objects with
`vmid` and `reason`) instead of `skipped_vmids`; task progress has `more`; the pairing script is
served at `/lab-setup/bootstrap/p/{pairing_id}/script` (the old per-code URL is gone).

## 0.2.7

- White-label: "Restore defaults" (logo, colors and title back to RESURGAM's own look), "Load
  defaults" and "Remove logo" in the branding form, and a custom app title shown in the browser
  tab, top bar, login page and PDF report footer.
- Report Center: the PDF download shows that the report is being generated and reports failures;
  a new generation appears in the report history right away.
- Users & Roles: "Require MFA for all local users" -- a global switch next to the per-user flag.
- Backup Jobs: "Run now" starts a job immediately (like Proxmox's own button) and opens a live
  status viewer with each node's task log.
- Fix: several confirmation dialogs on one page all announced the first one's title to screen
  readers.

## 0.2.6

- Lab node pairing: the Lab Compute wizard pairs a lab node with one command pasted into the node's
  Proxmox shell (one-time code, script fingerprint pinned, appliance CA included) -- no SSH login or
  password entered in RESURGAM. The paired agent then builds the probe appliance template and the
  Disk Mounts share helper template itself, from structured settings only. SSH and manual setup
  remain as alternatives.

## 0.2.5

- Mandatory MFA: administrators can require a second factor per user (Users & Roles -> user ->
  "Require MFA at next login"). A user without one is taken through setting up an authenticator app
  or security key at their next sign-in; the last factor can't be removed while it is required.
  "Reset MFA" removes a user's factors when they lost their phone or key. The Users list shows each
  user's MFA state.
- Mobile layout: button rows, page and panel headers and tabs wrap instead of running off the
  screen; touch-sized controls (40px) and 16px inputs on phones; table row actions stay pinned to
  the right edge; key/value lists stack on phones; Datastores tree, dialogs and forms fixed for
  narrow screens.

## 0.2.4

- Update source (System Settings -> Updates): point RESURGAM at its GitHub repository (or any
  GitHub/GitLab repository) with a personal access token; it checks for newer releases
  (automatically every 24 h or on demand) and downloads a release's signed bundle straight into
  the verify/apply flow -- no more uploading bundles by hand.
- Disk Mounts (Recovery -> Disk Mounts): a disposable helper VM shares the disks of a VM backup
  read-only over SMB or NFS, with per-mount network, credentials, lifetime and approval.
- File restore: folders and multi-selections download as one ZIP; every download is saved through
  a short-lived link, so large files stream straight to disk.

## 0.2.3

- Installs the file-restore tools on the appliance host (offline, from this bundle): CT/host and VM
  file browsing and single-file download work after this update. No other changes.

## 0.2.2

- File restore on the appliance: the workers and update bundles now bring the Proxmox tools
  (proxmox-backup-client, proxmox-file-restore and the micro-VM it boots). This release installs the
  new updater; the tools themselves arrive with the next update (0.2.3), which this updater installs
  offline from the bundle.
- File restore works with PBS servers using a pinned (self-signed) certificate fingerprint.
- Container and host snapshots open directly in the file browser; only VM snapshots ask before
  mounting.
- Recovery Lab setup: guided agent install over SSH (or manual download), the probe appliance
  template built by RESURGAM, and VLAN tag + DHCP or static IP range for the probe uplink.
- Clear messages per backup type when file-restore tools are missing.

## 0.2.1

- First release delivered to an appliance as an in-place update (signed bundle via System Settings ->
  Updates), verifying the update path on a real appliance. No functional changes.

## 0.2.0

- Appliance updates via signed release bundles (System Settings -> Updates, or `resurgam-update` on
  the console), with an automatic database backup before every update and automatic rollback on
  failure (ADR 0024).
- Configuration export/import for moving settings to a fresh appliance (secrets excluded).
