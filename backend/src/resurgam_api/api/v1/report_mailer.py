import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request
from sqlalchemy.orm import Session

from resurgam_api.alert_mailer import parse_recipients
from resurgam_api.api.v1.customers import get_customer_in_scope_or_404
from resurgam_api.auth.dependency import get_current_user
from resurgam_api.auth.models import AuthenticatedUser
from resurgam_api.auth.scope import require_customer_admin_access_for_customer
from resurgam_api.config import Settings, get_settings
from resurgam_api.db import get_db
from resurgam_api.errors import ResurgamApiError
from resurgam_api.mail import MailNotConfiguredError, MailSendError
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.customer_notification_settings import CustomerNotificationSettings
from resurgam_api.report_mailer import (
    MAX_ATTACHMENT_BYTES,
    deliver_report,
    due_period,
    mark_due_period_done,
    upcoming_period,
)
from resurgam_api.reporting.archive import generate_and_archive_pdf
from resurgam_api.schemas.report_mailer import (
    ReportMailerSettingsOut,
    SendReportNowRequest,
    SendReportNowResponse,
    UpdateReportMailerSettingsRequest,
)

router = APIRouter(tags=["report-mailer"])


def _to_out(row: CustomerNotificationSettings | None) -> ReportMailerSettingsOut:
    if row is None:
        return ReportMailerSettingsOut(
            enabled=False,
            recipients=[],
            frequency="monthly",
            send_day=1,
            framework=False,
            next_period_from=None,
            next_period_to=None,
            next_send_on=None,
            last_period_to=None,
            last_attempt_at=None,
            last_sent_at=None,
            last_error=None,
            last_report_id=None,
        )
    upcoming = None
    if row.report_notifications_enabled:
        upcoming = upcoming_period(row, datetime.now(UTC).date())
    return ReportMailerSettingsOut(
        enabled=row.report_notifications_enabled,
        recipients=parse_recipients(row.report_notification_email),
        frequency=row.report_frequency,  # type: ignore[arg-type]  # CHECK constraint
        send_day=row.report_send_day,
        framework=row.report_framework,
        next_period_from=upcoming.date_from if upcoming else None,
        next_period_to=upcoming.date_to if upcoming else None,
        next_send_on=upcoming.send_on if upcoming else None,
        last_period_to=row.report_last_period_end,
        last_attempt_at=row.report_last_attempt_at,
        last_sent_at=row.report_last_sent_at,
        last_error=row.report_last_error,
        last_report_id=row.report_last_history_id,
    )


@router.get("/customers/{customer_id}/report-mailer", response_model=ReportMailerSettingsOut)
def get_report_mailer(
    customer_id: Annotated[uuid.UUID, Path(description="Customer ID.")],
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> ReportMailerSettingsOut:
    """A customer's scheduled report mail: recipients, schedule, what is sent next, and the last
    delivery. Visible to anyone who can see the customer; defaults (off, monthly on the 1st) when
    never configured."""
    get_customer_in_scope_or_404(db, customer_id, user)
    row = db.query(CustomerNotificationSettings).filter_by(customer_id=customer_id).one_or_none()
    return _to_out(row)


@router.put("/customers/{customer_id}/report-mailer", response_model=ReportMailerSettingsOut)
def update_report_mailer(
    customer_id: Annotated[uuid.UUID, Path(description="Customer ID.")],
    body: UpdateReportMailerSettingsRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> ReportMailerSettingsOut:
    """Set up the scheduled report mail. `platform_admin` or the customer's own `customer_admin`.

    On `send_day` of each month (monthly) or of the first month of each quarter (quarterly), the
    Recovery Evidence PDF of the period just ended is generated, archived in the report history and
    mailed as an attachment. Switching the mailer on, or changing frequency or send day, counts the
    period that is already due as done, so the first mail is the next one on schedule
    (`next_send_on`); use `POST .../report-mailer/send` to send the current one right away."""
    customer = get_customer_in_scope_or_404(db, customer_id, user)
    require_customer_admin_access_for_customer(user, customer.id)

    row = db.query(CustomerNotificationSettings).filter_by(customer_id=customer_id).one_or_none()
    if row is None:
        row = CustomerNotificationSettings(customer_id=customer_id, report_frequency="monthly", report_send_day=1)
        db.add(row)

    new_recipients = ", ".join(body.recipients) or None
    switched_on = body.enabled and not row.report_notifications_enabled
    schedule_changed = body.frequency != row.report_frequency or body.send_day != row.report_send_day
    if new_recipients != row.report_notification_email or body.enabled != row.report_notifications_enabled:
        row.report_last_error = None
    row.report_notification_email = new_recipients
    row.report_notifications_enabled = body.enabled
    row.report_frequency = body.frequency
    row.report_send_day = body.send_day
    row.report_framework = body.framework
    if body.enabled and (switched_on or schedule_changed or row.report_last_period_end is None):
        mark_due_period_done(row, datetime.now(UTC).date())

    db.add(
        AuditEvent(
            actor_user_id=user.user_id,
            action="customer_report_mailer_updated",
            target_type="customer_notification_settings",
            target_id=str(customer_id),
            correlation_id=getattr(request.state, "correlation_id", None),
            detail={
                "enabled": body.enabled,
                "recipient_count": len(body.recipients),
                "frequency": body.frequency,
                "send_day": body.send_day,
                "framework": body.framework,
            },
        )
    )
    db.commit()
    db.refresh(row)
    return _to_out(row)


@router.post("/customers/{customer_id}/report-mailer/send", response_model=SendReportNowResponse)
def send_report_now(
    customer_id: Annotated[uuid.UUID, Path(description="Customer ID.")],
    body: SendReportNowRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(get_current_user),
) -> SendReportNowResponse:
    """Generate the report now and mail it -- the last full period of the saved schedule, or
    `date_from`/`date_to`, to the saved recipients or to `recipients`. The PDF is archived in the
    report history either way. Does not change the schedule. Same access as editing the mailer.
    Delivery problems come back as `sent: false` with the reason, not as an HTTP error."""
    customer = get_customer_in_scope_or_404(db, customer_id, user)
    require_customer_admin_access_for_customer(user, customer.id)

    row = db.query(CustomerNotificationSettings).filter_by(customer_id=customer_id).one_or_none()
    recipients = body.recipients
    if recipients is None:
        recipients = parse_recipients(row.report_notification_email if row else None)
    if not recipients:
        raise ResurgamApiError(
            code="report_mailer_no_recipients",
            message="No recipients: save at least one recipient or pass `recipients`.",
            status_code=422,
        )
    if body.date_from and body.date_to:
        date_from, date_to = body.date_from, body.date_to
    else:
        period = due_period(
            row.report_frequency if row else "monthly", row.report_send_day if row else 1, datetime.now(UTC).date()
        )
        date_from, date_to = period.date_from, period.date_to
    framework = row.report_framework if row else False

    archived = generate_and_archive_pdf(db, customer, date_from, date_to, framework=framework, user_id=user.user_id)
    db.commit()
    error: str | None = None
    try:
        deliver_report(db, settings, customer, recipients, archived, test=True)
    except (MailNotConfiguredError, MailSendError) as exc:
        error = str(exc)

    attached = len(archived.pdf) <= MAX_ATTACHMENT_BYTES
    db.add(
        AuditEvent(
            actor_user_id=user.user_id,
            action="customer_report_sent_manually",
            target_type="report_history",
            target_id=str(archived.history.id),
            correlation_id=getattr(request.state, "correlation_id", None),
            detail={
                "customer_id": str(customer_id),
                "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(),
                "recipient_count": len(recipients),
                "sent": error is None,
            },
        )
    )
    db.commit()
    return SendReportNowResponse(
        sent=error is None,
        recipients=recipients,
        date_from=date_from,
        date_to=date_to,
        report_id=archived.history.id,
        attached=attached,
        error=error,
    )
