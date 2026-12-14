"""Scheduled report mails (ADR 0039): per customer, the Recovery Evidence PDF of the previous
calendar month or quarter, mailed to the customer's report recipients on a set day of the
following month.

Runs as an isolated step of the collector scheduler's tick (`worker/collector_scheduler.py`), at
most every `REPORT_MAILER_INTERVAL_SECONDS`. That loop runs natively on the appliance host, which
has WeasyPrint's libraries since this feature (`appliance/release/host-packages.list`).

State per customer lives on `CustomerNotificationSettings` (the `report_*` columns):
`report_last_period_end` is the last day of the last period delivered, so each period is mailed
once. Switching the mailer on (or changing its schedule) marks the period that is already due as
done -- the first mail is the next one on schedule, not a surprise mail for an old period; "Send
now" covers the current one. Every mailed PDF is archived in `report_history` like a downloaded
one, and a failed send keeps that archived PDF (`report_last_history_id`) and retries it after
`FAILURE_BACKOFF_MINUTES` instead of rendering and archiving the period again. A period whose
send fails until the next one is due is dropped in favour of the newer one.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy.orm import Session

from resurgam_api.alert_mailer import app_display_name, dashboard_url_for, parse_recipients
from resurgam_api.config import Settings
from resurgam_api.mail import MailNotConfiguredError, MailSendError, send_email
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.customer_notification_settings import CustomerNotificationSettings
from resurgam_api.models.report_history import ReportHistory, ReportHistoryContent
from resurgam_api.models.tenancy import Customer
from resurgam_api.reporting.archive import ArchivedReport, build_report, generate_and_archive_pdf

logger = logging.getLogger("resurgam_api.report_mailer")

REPORT_MAILER_INTERVAL_SECONDS = 900
FAILURE_BACKOFF_MINUTES = 60
# Larger PDFs are not attached; the mail links to the report archive instead. Many mail servers
# refuse messages over 10-25 MB, and base64 adds a third.
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
FREQUENCIES = ("monthly", "quarterly")

_TRAFFIC_LIGHT_TEXT = {
    "green": "Green -- nothing to do.",
    "amber": "Amber -- needs attention.",
    "red": "Red -- needs action now.",
}
_TRAFFIC_LIGHT_COLOR = {"green": "#067647", "amber": "#b54708", "red": "#b42318"}


@dataclass(frozen=True)
class ReportPeriod:
    date_from: date
    date_to: date
    send_on: date


def _month_start(day: date) -> date:
    return day.replace(day=1)


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + (day.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def _period_ending_before(frequency: str, month_start: date) -> tuple[date, date]:
    """The month or quarter that ends right before `month_start` (which, for quarterly, is the
    first month of a quarter)."""
    months = 3 if frequency == "quarterly" else 1
    first = _add_months(month_start, -months)
    return first, month_start - timedelta(days=1)


def _send_months(frequency: str, today: date) -> list[date]:
    """First days of the months in which a report is sent, newest first, up to `today`'s month."""
    current = _month_start(today)
    if frequency == "quarterly":
        current = _add_months(current, -((current.month - 1) % 3))
        return [current, _add_months(current, -3)]
    return [current, _add_months(current, -1)]


def due_period(frequency: str, send_day: int, today: date) -> ReportPeriod:
    """The latest period whose send date is today or earlier."""
    for month in _send_months(frequency, today):
        send_on = month.replace(day=send_day)
        if send_on <= today:
            date_from, date_to = _period_ending_before(frequency, month)
            return ReportPeriod(date_from, date_to, send_on)
    raise AssertionError("unreachable: the earlier send month is always in the past")


def next_period(frequency: str, send_day: int, after: date) -> ReportPeriod:
    """The first period that ends after `after` (the last period delivered)."""
    months = 3 if frequency == "quarterly" else 1
    month = _add_months(_month_start(after), 1)
    if frequency == "quarterly":
        month = _add_months(month, (3 - (month.month - 1) % 3) % 3)
    date_from, date_to = _period_ending_before(frequency, month)
    while date_to <= after:
        month = _add_months(month, months)
        date_from, date_to = _period_ending_before(frequency, month)
    return ReportPeriod(date_from, date_to, month.replace(day=send_day))


def upcoming_period(row: CustomerNotificationSettings, today: date) -> ReportPeriod:
    """What the mailer sends next for this customer."""
    due = due_period(row.report_frequency, row.report_send_day, today)
    if row.report_last_period_end is None or row.report_last_period_end < due.date_to:
        return due
    return next_period(row.report_frequency, row.report_send_day, row.report_last_period_end)


def mark_due_period_done(row: CustomerNotificationSettings, today: date) -> None:
    """Called when the mailer is switched on or its schedule changes: the period that is already
    due counts as handled, so the first mail is the next one on schedule."""
    row.report_last_period_end = due_period(row.report_frequency, row.report_send_day, today).date_to
    row.report_last_history_id = None


def _percent(value: float | None) -> str:
    return "--" if value is None else f"{value * 100:.0f}%"


def render_report_mail(
    *,
    app_name: str,
    customer: Customer,
    archived: ArchivedReport,
    attached: bool,
    archive_url: str | None,
    test: bool = False,
) -> tuple[str, str, str]:
    """(subject, text body, HTML body)."""
    report = archived.report
    summary = report.management_summary
    period = f"{report.date_from:%d %b %Y} -- {report.date_to:%d %b %Y}"
    subject = f"[{app_name}] {customer.name}: Recovery Evidence report {report.date_from:%b %Y}"
    if report.date_from.month != report.date_to.month:
        subject = f"[{app_name}] {customer.name}: Recovery Evidence report {report.date_from:%b}-{report.date_to:%b %Y}"
    if test:
        subject += " (sent manually)"

    figures = [
        ("Status", _TRAFFIC_LIGHT_TEXT.get(summary.traffic_light, summary.traffic_light)),
        ("Backups successful", _percent(summary.backup_success_rate)),
        ("Verification passed", _percent(summary.verification_pass_rate)),
        ("Restore tests passed", _percent(summary.restore_test_pass_rate)),
        ("Policy adherence", _percent(summary.policy_adherence_rate)),
        ("Unresolved failed jobs", str(summary.unresolved_failed_jobs)),
    ]
    where = (
        "The PDF is attached."
        if attached
        else "The PDF is too large to attach; download it from the report archive (Reporting -> Recovery Evidence -> History)."
    )
    reason = (
        f"This report was sent manually from {app_name}."
        if test
        else f"You receive this because this address is set as report recipient for {customer.name} in {app_name}."
    )

    text_lines = [f"Recovery Evidence report for {customer.name}, {period}.", "", where, ""]
    text_lines += [f"  {label}: {value}" for label, value in figures]
    text_lines += ["", f"Report ID: {archived.history.id}", f"SHA-256: {archived.history.sha256_checksum}"]
    if archive_url:
        text_lines.append(f"Open {app_name}: {archive_url}")
    text_lines += ["", reason]
    body_text = "\n".join(text_lines)

    color = _TRAFFIC_LIGHT_COLOR.get(summary.traffic_light, "#344054")
    rows = []
    for index, (label, value) in enumerate(figures):
        style = f"color:{color};font-weight:bold" if index == 0 else ""
        rows.append(
            f'<tr><td style="padding:3px 16px 3px 0;color:#475467">{html.escape(label)}</td>'
            f'<td style="padding:3px 0;{style}">{html.escape(value)}</td></tr>'
        )
    html_parts = [
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1d2939">',
        f"<p>Recovery Evidence report for <strong>{html.escape(customer.name)}</strong>, {html.escape(period)}.</p>",
        f"<p>{html.escape(where)}</p>",
        f'<table style="border-collapse:collapse;margin:8px 0 14px">{"".join(rows)}</table>',
        (
            f'<p style="color:#667085;font-size:12px">Report ID {archived.history.id}<br>'
            f"SHA-256 {archived.history.sha256_checksum}</p>"
        ),
    ]
    if archive_url:
        safe_url = html.escape(archive_url, quote=True)
        html_parts.append(f'<p><a href="{safe_url}">Open {html.escape(app_name)}</a></p>')
    html_parts.append(f'<p style="color:#667085;font-size:12px;margin-top:18px">{html.escape(reason)}</p></div>')
    return subject, body_text, "".join(html_parts)


def deliver_report(
    db: Session,
    settings: Settings,
    customer: Customer,
    recipients: list[str],
    archived: ArchivedReport,
    *,
    test: bool = False,
) -> None:
    """Mails an archived report. Raises `MailNotConfiguredError`/`MailSendError` like
    `send_email`."""
    attached = len(archived.pdf) <= MAX_ATTACHMENT_BYTES
    subject, body_text, body_html = render_report_mail(
        app_name=app_display_name(db),
        customer=customer,
        archived=archived,
        attached=attached,
        archive_url=dashboard_url_for(settings),
        test=test,
    )
    send_email(
        db,
        settings,
        to=", ".join(recipients),
        subject=subject,
        body_text=body_text,
        body_html=body_html,
        attachments=[(archived.filename, archived.pdf, "application/pdf")] if attached else None,
    )


def _reuse_archived(
    db: Session, row: CustomerNotificationSettings, customer: Customer, period: ReportPeriod
) -> ArchivedReport | None:
    """The PDF archived by an earlier, failed attempt for the same period, if any."""
    if row.report_last_history_id is None:
        return None
    history = db.get(ReportHistory, row.report_last_history_id)
    if history is None or history.date_from != period.date_from or history.date_to != period.date_to:
        return None
    content = db.get(ReportHistoryContent, history.id)
    if content is None:
        return None
    report = build_report(db, customer, period.date_from, period.date_to, history.framework, None)
    return ArchivedReport(history=history, report=report, pdf=content.pdf_content)


def _process_customer(
    db: Session, settings: Settings, row: CustomerNotificationSettings, customer: Customer, now: datetime
) -> None:
    today = now.date()
    if row.report_last_period_end is None:
        # Switched on before a schedule existed (or by an import): start with the next period.
        mark_due_period_done(row, today)
        db.commit()
        return
    period = due_period(row.report_frequency, row.report_send_day, today)
    if row.report_last_period_end >= period.date_to:
        return
    if (
        row.report_last_error
        and row.report_last_attempt_at
        and now - row.report_last_attempt_at < timedelta(minutes=FAILURE_BACKOFF_MINUTES)
    ):
        return

    recipients = parse_recipients(row.report_notification_email)
    archived = _reuse_archived(db, row, customer, period)
    if archived is None:
        archived = generate_and_archive_pdf(
            db, customer, period.date_from, period.date_to, framework=row.report_framework, user_id=None
        )
        row.report_last_history_id = archived.history.id
    row.report_last_attempt_at = now
    try:
        deliver_report(db, settings, customer, recipients, archived)
    except (MailNotConfiguredError, MailSendError) as exc:
        row.report_last_error = str(exc)
        db.commit()
        logger.warning("report mailer: delivery for customer %s failed: %s", customer.id, exc)
        return

    row.report_last_error = None
    row.report_last_sent_at = now
    row.report_last_period_end = period.date_to
    db.add(
        AuditEvent(
            actor_user_id=None,
            action="customer_report_mailed",
            target_type="report_history",
            target_id=str(archived.history.id),
            detail={
                "customer_id": str(customer.id),
                "date_from": period.date_from.isoformat(),
                "date_to": period.date_to.isoformat(),
                "recipient_count": len(recipients),
                "attached": len(archived.pdf) <= MAX_ATTACHMENT_BYTES,
            },
        )
    )
    db.commit()


def run_report_mailer(db: Session, settings: Settings, now: datetime | None = None) -> None:
    """One pass over every customer with the report mailer on. A failure for one customer is
    logged and rolled back without affecting the others."""
    now = now or datetime.now(UTC)
    rows = (
        db.query(CustomerNotificationSettings)
        .filter(
            CustomerNotificationSettings.report_notifications_enabled.is_(True),
            CustomerNotificationSettings.report_notification_email.isnot(None),
        )
        .all()
    )
    for row in rows:
        customer_id = row.customer_id
        try:
            customer = db.get(Customer, customer_id)
            if customer is None:
                continue
            _process_customer(db, settings, row, customer, now)
        except Exception:
            db.rollback()
            logger.exception("report mailer: pass failed for customer %s", customer_id)
