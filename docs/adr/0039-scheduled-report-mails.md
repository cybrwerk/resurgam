# 0039 — Scheduled report mails

Status: Accepted (2026-12-12; idea accepted 2026-09-20, user go 2026-12-12). Builds on the SMTP mailer and the
per-customer alert mailer (0.2.8) and the Recovery Evidence report with its archive (`report_history`).

## Context

The Recovery Evidence PDF is the document an MSP hands to a customer every month. Until now someone had to open
Reporting, pick the customer and period, download the PDF and mail it by hand. `customer_notification_settings`
already had a "report" recipient and switch from the first notification-settings build, but nothing used them:
the switch could be turned on and no report ever went out.

## Decision

### Schedule and period

Per customer: **monthly** (the previous calendar month) or **quarterly** (the previous calendar quarter), sent on
**day 1–28** (UTC) of the month after the period, or of the first month of the next quarter. Days 29–31 are not
offered, so every month has the send day. Calendar periods, not rolling windows: a report for "November" is what
the customer expects, and two reports never overlap.

State lives on the existing `customer_notification_settings` row (migration 0084): `report_frequency`,
`report_send_day`, `report_framework`, and delivery state `report_last_period_end`, `report_last_attempt_at`,
`report_last_sent_at`, `report_last_error`, `report_last_history_id`. The recipient column is widened to several
comma-separated addresses, like the alarm recipient. The migration switches every existing report switch **off**:
it never sent anything, and leaving it on would start mailing on the next pass.

`report_last_period_end` is the last day of the last period delivered, so each period is mailed once.
**Switching the mailer on, or changing frequency or send day, marks the period that is already due as done.**
The first mail is the next one on schedule, not an unexpected mail for an old period. "Send now" covers the
current one. A row that arrives switched on without that date (config import, the legacy endpoint) gets the same
treatment on the first pass.

### Where it runs

As a step of the collector scheduler's loop, every 15 minutes, isolated like the alert mailer and the
notification channels. No new process (ADR 0006).

The collector scheduler runs **natively on the appliance host**, and WeasyPrint needs Pango, Cairo and
GDK-Pixbuf, which until now were only in the backend image (found live: `libpango-1.0-0: cannot open shared
object file` in the host venv). The same runtime libraries and font (`fonts-liberation`) are added to
`appliance/release/host-packages.list`. That list is what the image build and every update bundle already
install offline, so nothing new is needed for delivery. The alternative was rendering in the API container
(a background thread there, or an internal render endpoint the scheduler calls). It was rejected: it would be a
second scheduler inside the API, coordinated across workers, for one job the existing loop already has a slot
for.

### Delivery and archive

Each report is rendered and archived through one shared path (`reporting/archive.py`), the same one the PDF
download endpoint now uses. Every mailed PDF is in `report_history` with its SHA-256, and the mail carries the
report ID and checksum, so a recipient can check the attachment against the archive. Scheduled reports have no
generating user (`generated_by_user_id` null; the audit event `customer_report_mailed` has no actor).

The PDF is attached up to 10 MB. Larger, the mail says so and points to the archive, since many mail servers
refuse big messages and base64 adds a third. The body carries the traffic light and the KPI rates from the
report's management summary.

If sending fails, the error is shown in the panel and the mailer retries after an hour **with the archived
PDF from the failed attempt** (`report_last_history_id`), so retries don't add archive entries. A period that
still hasn't gone out when the next one is due is dropped in favour of the newer one. There is no queue of old
reports, since a fresh report covers the newer period anyway, and old ones can be generated on demand.

### API and access

`GET`/`PUT /customers/{id}/report-mailer` and `POST /customers/{id}/report-mailer/send` (send now: the last full
period or a given one, to the saved or given recipients, archived either way, schedule unchanged). Same access as
the alert mailer: anyone who sees the customer can read it; a platform admin or that customer's customer admin can
change it and send. The legacy `PUT /customers/{id}/notification-settings` keeps its report fields, but they are
"omit to leave unchanged" now. The old form no longer shows them, so it can't wipe the mailer's recipients. The
configuration export carries recipients and schedule.

## Consequences

- Customers get their monthly or quarterly evidence without anyone touching it, and every mailed copy is
  verifiable against the archive.
- The appliance host gains WeasyPrint's runtime libraries (about 15 MB of Debian packages). Native workers can
  render PDFs from now on, which later report types can use.
- Billing notifications (the third category on the old form) are still a recipient field with no sender; out of
  scope here.
