"""Scheduled report mails (`report_mailer.py`, `api/v1/report_mailer.py`, ADR 0039): period
arithmetic, the settings API (switching on skips the period already due), one mail per period
with the real PDF attached and archived, retries that reuse the archived PDF, send-now, and the
legacy notification-settings endpoint leaving the mailer alone. SMTP is faked at the socket
boundary, as in `test_alert_mailer.py`; the PDF is rendered for real."""

import hashlib
from datetime import UTC, date, datetime
from typing import ClassVar

import pytest

from resurgam_api import report_mailer
from resurgam_api.report_mailer import ReportPeriod, due_period, next_period


class _FakeSmtp:
    sent: ClassVar[list] = []
    fail: ClassVar[bool] = False

    def __init__(self, host, port, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def login(self, username, password):
        pass

    def send_message(self, message):
        import smtplib

        if _FakeSmtp.fail:
            raise smtplib.SMTPException("relay refused")
        _FakeSmtp.sent.append(message)


@pytest.fixture(autouse=True)
def _fake_smtp(monkeypatch):
    from resurgam_api import mail as mail_module

    _FakeSmtp.sent = []
    _FakeSmtp.fail = False
    monkeypatch.setattr(mail_module.smtplib, "SMTP", _FakeSmtp)
    yield


def _configure_mail(client, headers):
    response = client.put(
        "/api/v1/mail-settings",
        json={
            "smtp_host": "mail.internal.example",
            "smtp_port": 25,
            "use_tls": False,
            "from_address": "backup@example.com",
            "enabled": True,
        },
        headers=headers,
    )
    assert response.status_code == 200


def _customer(db_session):
    from resurgam_api.models.tenancy import Customer

    customer = Customer(name="Acme", slug="acme", debitor_number="debitor-acme", match_code="ACM")
    db_session.add(customer)
    db_session.commit()
    return customer.id


def _row(db_session, customer_id):
    from resurgam_api.models.customer_notification_settings import CustomerNotificationSettings

    db_session.expire_all()
    return db_session.query(CustomerNotificationSettings).filter_by(customer_id=customer_id).one()


def _pdf_attachments(message):
    return [part for part in message.iter_attachments() if part.get_content_type() == "application/pdf"]


# --- period arithmetic ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("frequency", "send_day", "today", "expected"),
    [
        # Send day reached: last month.
        ("monthly", 1, date(2026, 12, 1), ReportPeriod(date(2026, 11, 1), date(2026, 11, 30), date(2026, 12, 1))),
        # Send day not reached yet: the month before, sent last month.
        ("monthly", 15, date(2026, 12, 12), ReportPeriod(date(2026, 10, 1), date(2026, 10, 31), date(2026, 11, 15))),
        # Across the year boundary.
        ("monthly", 3, date(2027, 1, 5), ReportPeriod(date(2026, 12, 1), date(2026, 12, 31), date(2027, 1, 3))),
        # Quarterly: in the middle of Q4, Q3 was sent on Oct 1.
        ("quarterly", 1, date(2026, 12, 12), ReportPeriod(date(2026, 7, 1), date(2026, 9, 30), date(2026, 10, 1))),
        # Quarterly before the send day of a quarter's first month: the quarter before that.
        ("quarterly", 10, date(2027, 1, 5), ReportPeriod(date(2026, 7, 1), date(2026, 9, 30), date(2026, 10, 10))),
        ("quarterly", 10, date(2027, 1, 10), ReportPeriod(date(2026, 10, 1), date(2026, 12, 31), date(2027, 1, 10))),
        # February: periods follow the calendar.
        ("monthly", 28, date(2027, 3, 28), ReportPeriod(date(2027, 2, 1), date(2027, 2, 28), date(2027, 3, 28))),
    ],
)
def test_due_period(frequency, send_day, today, expected):
    assert due_period(frequency, send_day, today) == expected


def test_next_period_follows_the_last_delivered_one():
    assert next_period("monthly", 1, date(2026, 11, 30)) == ReportPeriod(
        date(2026, 12, 1), date(2026, 12, 31), date(2027, 1, 1)
    )
    assert next_period("quarterly", 5, date(2026, 9, 30)) == ReportPeriod(
        date(2026, 10, 1), date(2026, 12, 31), date(2027, 1, 5)
    )
    # A monthly end date with a quarterly schedule: the calendar quarter that contains the rest,
    # so December is not skipped.
    assert next_period("quarterly", 1, date(2026, 11, 30)) == ReportPeriod(
        date(2026, 10, 1), date(2026, 12, 31), date(2027, 1, 1)
    )


# --- settings API ---------------------------------------------------------------------------


def test_defaults_when_never_configured(client, platform_admin_headers, db_session):
    customer_id = _customer(db_session)
    body = client.get(f"/api/v1/customers/{customer_id}/report-mailer", headers=platform_admin_headers).json()
    assert body["enabled"] is False
    assert body["recipients"] == []
    assert body["frequency"] == "monthly"
    assert body["send_day"] == 1
    assert body["next_send_on"] is None


def test_validation(client, platform_admin_headers, db_session):
    customer_id = _customer(db_session)
    url = f"/api/v1/customers/{customer_id}/report-mailer"
    assert client.put(url, json={"enabled": True, "recipients": []}, headers=platform_admin_headers).status_code == 422
    assert (
        client.put(url, json={"enabled": True, "recipients": ["nope"]}, headers=platform_admin_headers).status_code
        == 422
    )
    assert (
        client.put(
            url, json={"enabled": True, "recipients": ["a@x.example"], "send_day": 29}, headers=platform_admin_headers
        ).status_code
        == 422
    )
    assert (
        client.put(
            url,
            json={"enabled": True, "recipients": ["a@x.example"], "frequency": "weekly"},
            headers=platform_admin_headers,
        ).status_code
        == 422
    )


def test_switching_on_skips_the_period_already_due(client, platform_admin_headers, db_session):
    customer_id = _customer(db_session)
    body = client.put(
        f"/api/v1/customers/{customer_id}/report-mailer",
        json={"enabled": True, "recipients": ["it@acme.example", "IT@acme.example", "msp@x.example"]},
        headers=platform_admin_headers,
    ).json()
    today = datetime.now(UTC).date()
    due = due_period("monthly", 1, today)
    assert body["recipients"] == ["it@acme.example", "msp@x.example"]
    assert body["last_period_to"] == due.date_to.isoformat()
    upcoming = next_period("monthly", 1, due.date_to)
    assert body["next_period_from"] == upcoming.date_from.isoformat()
    assert body["next_send_on"] == upcoming.send_on.isoformat()


def test_customer_admin_of_another_customer_cannot_see_or_change_it(client, db_session, test_settings):
    from resurgam_api.auth.sessions import create_session_token
    from resurgam_api.models.identity import Role, User, UserRoleAssignment
    from resurgam_api.models.tenancy import Customer

    customer_id = _customer(db_session)
    other = Customer(name="Other", slug="other", debitor_number="debitor-other", match_code="OTH")
    db_session.add(other)
    user = User(email="admin@other.example", display_name="Other admin")
    db_session.add(user)
    db_session.flush()
    role = db_session.query(Role).filter_by(key="customer_admin").one()
    db_session.add(UserRoleAssignment(user_id=user.id, role_id=role.id, scope_type="customer", scope_id=other.id))
    db_session.commit()
    token, _ = create_session_token(user.id, test_settings)
    headers = {"Authorization": f"Bearer {token}"}

    own = client.put(
        f"/api/v1/customers/{other.id}/report-mailer",
        json={"enabled": True, "recipients": ["it@other.example"]},
        headers=headers,
    )
    assert own.status_code == 200
    response = client.put(
        f"/api/v1/customers/{customer_id}/report-mailer",
        json={"enabled": True, "recipients": ["it@acme.example"]},
        headers=headers,
    )
    assert response.status_code == 404
    assert client.get(f"/api/v1/customers/{customer_id}/report-mailer", headers=headers).status_code == 404


# --- the scheduled pass ---------------------------------------------------------------------


def _enable_at(client, headers, db_session, customer_id, *, last_period_end, **overrides):
    body = {"enabled": True, "recipients": ["it@acme.example"], **overrides}
    assert client.put(f"/api/v1/customers/{customer_id}/report-mailer", json=body, headers=headers).status_code == 200
    row = _row(db_session, customer_id)
    row.report_last_period_end = last_period_end
    db_session.commit()


def test_one_mail_per_period_with_the_archived_pdf_attached(client, platform_admin_headers, db_session, test_settings):
    from resurgam_api.models.audit import AuditEvent
    from resurgam_api.models.report_history import ReportHistory, ReportHistoryContent

    _configure_mail(client, platform_admin_headers)
    customer_id = _customer(db_session)
    _enable_at(client, platform_admin_headers, db_session, customer_id, last_period_end=date(2026, 10, 31))

    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 1, 6, 0, tzinfo=UTC))
    assert len(_FakeSmtp.sent) == 1
    message = _FakeSmtp.sent[0]
    assert message["To"] == "it@acme.example"
    assert "Acme: Recovery Evidence report Nov 2026" in message["Subject"]
    (attachment,) = _pdf_attachments(message)
    pdf = attachment.get_payload(decode=True)
    assert pdf.startswith(b"%PDF")
    assert attachment.get_filename() == "recovery-evidence-ACM-2026-11-30.pdf"

    history = db_session.query(ReportHistory).filter_by(customer_id=customer_id).one()
    assert (history.date_from, history.date_to) == (date(2026, 11, 1), date(2026, 11, 30))
    assert history.generated_by_user_id is None
    assert history.sha256_checksum == hashlib.sha256(pdf).hexdigest()
    assert db_session.get(ReportHistoryContent, history.id).pdf_content == pdf
    assert history.sha256_checksum in message.get_body(("plain",)).get_content()

    row = _row(db_session, customer_id)
    assert row.report_last_period_end == date(2026, 11, 30)
    assert row.report_last_error is None
    assert db_session.query(AuditEvent).filter_by(action="customer_report_mailed").count() == 1

    # Later passes the same month: nothing more.
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 20, tzinfo=UTC))
    assert len(_FakeSmtp.sent) == 1
    # Next month: December.
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2027, 1, 1, 0, 15, tzinfo=UTC))
    assert len(_FakeSmtp.sent) == 2
    assert "Dec 2026" in _FakeSmtp.sent[1]["Subject"]


def test_nothing_before_the_send_day(client, platform_admin_headers, db_session, test_settings):
    _configure_mail(client, platform_admin_headers)
    customer_id = _customer(db_session)
    _enable_at(client, platform_admin_headers, db_session, customer_id, last_period_end=date(2026, 10, 31), send_day=15)
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 14, 23, 0, tzinfo=UTC))
    assert _FakeSmtp.sent == []
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 15, 0, 5, tzinfo=UTC))
    assert len(_FakeSmtp.sent) == 1


def test_failed_send_retries_with_the_same_archived_pdf(client, platform_admin_headers, db_session, test_settings):
    from resurgam_api.models.report_history import ReportHistory

    _configure_mail(client, platform_admin_headers)
    customer_id = _customer(db_session)
    _enable_at(client, platform_admin_headers, db_session, customer_id, last_period_end=date(2026, 10, 31))

    _FakeSmtp.fail = True
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 1, 6, 0, tzinfo=UTC))
    row = _row(db_session, customer_id)
    assert "relay refused" in row.report_last_error
    assert row.report_last_period_end == date(2026, 10, 31)
    first_history = row.report_last_history_id
    assert first_history is not None

    # Within the backoff: no new attempt.
    _FakeSmtp.fail = False
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 1, 6, 30, tzinfo=UTC))
    assert _FakeSmtp.sent == []

    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 1, 7, 5, tzinfo=UTC))
    assert len(_FakeSmtp.sent) == 1
    row = _row(db_session, customer_id)
    assert row.report_last_error is None
    assert row.report_last_period_end == date(2026, 11, 30)
    assert row.report_last_history_id == first_history
    # Archived once, not once per attempt.
    assert db_session.query(ReportHistory).filter_by(customer_id=customer_id).count() == 1
    pdf = _pdf_attachments(_FakeSmtp.sent[0])[0].get_payload(decode=True)
    assert hashlib.sha256(pdf).hexdigest() == db_session.get(ReportHistory, first_history).sha256_checksum


def test_without_mail_setup_the_period_stays_open(client, platform_admin_headers, db_session, test_settings):
    customer_id = _customer(db_session)
    _enable_at(client, platform_admin_headers, db_session, customer_id, last_period_end=date(2026, 10, 31))
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 1, 6, 0, tzinfo=UTC))
    status = client.get(f"/api/v1/customers/{customer_id}/report-mailer", headers=platform_admin_headers).json()
    assert "not configured" in status["last_error"]
    assert status["last_period_to"] == "2026-10-31"


def test_quarterly_with_framework_controls(client, platform_admin_headers, db_session, test_settings):
    from resurgam_api.models.report_history import ReportHistory

    _configure_mail(client, platform_admin_headers)
    customer_id = _customer(db_session)
    _enable_at(
        client,
        platform_admin_headers,
        db_session,
        customer_id,
        last_period_end=date(2026, 9, 30),
        frequency="quarterly",
        framework=True,
    )
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2027, 1, 1, 6, 0, tzinfo=UTC))
    assert len(_FakeSmtp.sent) == 1
    assert "Oct-Dec 2026" in _FakeSmtp.sent[0]["Subject"]
    history = db_session.query(ReportHistory).filter_by(customer_id=customer_id).one()
    assert (history.date_from, history.date_to, history.framework) == (date(2026, 10, 1), date(2026, 12, 31), True)


def test_large_pdf_is_linked_not_attached(client, platform_admin_headers, db_session, test_settings, monkeypatch):
    _configure_mail(client, platform_admin_headers)
    customer_id = _customer(db_session)
    _enable_at(client, platform_admin_headers, db_session, customer_id, last_period_end=date(2026, 10, 31))
    monkeypatch.setattr(report_mailer, "MAX_ATTACHMENT_BYTES", 100)
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 1, 6, 0, tzinfo=UTC))
    (message,) = _FakeSmtp.sent
    assert _pdf_attachments(message) == []
    assert "too large to attach" in message.get_body(("plain",)).get_content()


def test_switched_off_mailer_sends_nothing(client, platform_admin_headers, db_session, test_settings):
    _configure_mail(client, platform_admin_headers)
    customer_id = _customer(db_session)
    _enable_at(client, platform_admin_headers, db_session, customer_id, last_period_end=date(2026, 10, 31))
    client.put(
        f"/api/v1/customers/{customer_id}/report-mailer",
        json={"enabled": False, "recipients": ["it@acme.example"]},
        headers=platform_admin_headers,
    )
    report_mailer.run_report_mailer(db_session, test_settings, now=datetime(2026, 12, 1, 6, 0, tzinfo=UTC))
    assert _FakeSmtp.sent == []


# --- send now -------------------------------------------------------------------------------


def test_send_now_mails_and_archives_without_touching_the_schedule(client, platform_admin_headers, db_session):
    from resurgam_api.models.report_history import ReportHistory

    _configure_mail(client, platform_admin_headers)
    customer_id = _customer(db_session)
    url = f"/api/v1/customers/{customer_id}/report-mailer"
    before = client.put(url, json={"enabled": True, "recipients": ["it@acme.example"]}, headers=platform_admin_headers)

    response = client.post(f"{url}/send", json={}, headers=platform_admin_headers)
    assert response.status_code == 200
    body = response.json()
    due = due_period("monthly", 1, datetime.now(UTC).date())
    assert body["sent"] is True
    assert body["attached"] is True
    assert (body["date_from"], body["date_to"]) == (due.date_from.isoformat(), due.date_to.isoformat())
    assert "(sent manually)" in _FakeSmtp.sent[0]["Subject"]
    history = db_session.get(ReportHistory, body["report_id"])
    assert history is not None and history.generated_by_user_id is not None

    after = client.get(url, headers=platform_admin_headers).json()
    assert after["last_period_to"] == before.json()["last_period_to"]
    assert after["last_sent_at"] is None


def test_send_now_custom_period_and_recipients(client, platform_admin_headers, db_session):
    _configure_mail(client, platform_admin_headers)
    customer_id = _customer(db_session)
    url = f"/api/v1/customers/{customer_id}/report-mailer/send"
    assert client.post(url, json={}, headers=platform_admin_headers).status_code == 422  # no recipients
    assert (
        client.post(
            url, json={"recipients": ["x@y.example"], "date_from": "2026-06-01"}, headers=platform_admin_headers
        ).status_code
        == 422
    )
    body = client.post(
        url,
        json={"recipients": ["x@y.example"], "date_from": "2026-06-01", "date_to": "2026-06-30"},
        headers=platform_admin_headers,
    ).json()
    assert body["sent"] is True
    assert _FakeSmtp.sent[0]["To"] == "x@y.example"
    assert "Jun 2026" in _FakeSmtp.sent[0]["Subject"]


def test_send_now_reports_delivery_failure_in_the_body(client, platform_admin_headers, db_session):
    customer_id = _customer(db_session)
    body = client.post(
        f"/api/v1/customers/{customer_id}/report-mailer/send",
        json={"recipients": ["x@y.example"]},
        headers=platform_admin_headers,
    ).json()
    assert body["sent"] is False
    assert "not configured" in body["error"]


# --- legacy endpoint ------------------------------------------------------------------------


def test_notification_settings_put_leaves_the_report_mailer_alone(client, platform_admin_headers, db_session):
    customer_id = _customer(db_session)
    client.put(
        f"/api/v1/customers/{customer_id}/report-mailer",
        json={"enabled": True, "recipients": ["it@acme.example", "msp@x.example"]},
        headers=platform_admin_headers,
    )
    response = client.put(
        f"/api/v1/customers/{customer_id}/notification-settings",
        json={"billing_notification_email": "billing@acme.example", "billing_notifications_enabled": True},
        headers=platform_admin_headers,
    )
    assert response.status_code == 200
    body = client.get(f"/api/v1/customers/{customer_id}/report-mailer", headers=platform_admin_headers).json()
    assert body["enabled"] is True
    assert body["recipients"] == ["it@acme.example", "msp@x.example"]


# --- migration ------------------------------------------------------------------------------


def test_migration_0084_up_and_down():
    """head -> 0083 -> head on a scratch database. A report switch left on from the old form is
    switched off by the upgrade (it never sent anything), and a long recipient list survives the
    downgrade as its first address."""
    import re
    import uuid

    from alembic.config import Config
    from sqlalchemy import create_engine, inspect, text

    from alembic import command
    from tests.conftest import BACKEND_ROOT, TEST_DATABASE_URL, _ensure_database_exists

    url = re.sub(r"/[^/?]+$", "/resurgam_migration_0084_test", TEST_DATABASE_URL)
    _ensure_database_exists(url)
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0083")
    engine = create_engine(url)
    try:
        customer_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM customer_notification_settings"))
            conn.execute(text("DELETE FROM customers WHERE slug = 'mig0084'"))
            conn.execute(
                text(
                    "INSERT INTO customers (id, name, slug, debitor_number, match_code, created_at) "
                    "VALUES (:id, 'Mig', 'mig0084', 'debitor-mig0084', 'MIG', now())"
                ),
                {"id": customer_id},
            )
            conn.execute(
                text(
                    "INSERT INTO customer_notification_settings (id, customer_id, report_notification_email, "
                    "report_notifications_enabled, alarm_notifications_enabled, alarm_min_severity, "
                    "alarm_notify_resolved, billing_notifications_enabled, created_at) "
                    "VALUES (:id, :cid, 'old@x.example', true, false, 'warning', true, false, now())"
                ),
                {"id": uuid.uuid4(), "cid": customer_id},
            )
        command.upgrade(cfg, "head")
        columns = {c["name"] for c in inspect(engine).get_columns("customer_notification_settings")}
        assert {"report_frequency", "report_send_day", "report_last_period_end", "report_last_history_id"} <= columns
        with engine.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT report_notifications_enabled, report_frequency, report_send_day "
                    "FROM customer_notification_settings WHERE customer_id = :cid"
                ),
                {"cid": customer_id},
            ).one()
            assert tuple(row) == (False, "monthly", 1)
            long_list = ", ".join(f"user{i}@example.com" for i in range(15))
            conn.execute(
                text("UPDATE customer_notification_settings SET report_notification_email = :v"), {"v": long_list}
            )
        command.downgrade(cfg, "0083")
        with engine.connect() as conn:
            value = conn.execute(text("SELECT report_notification_email FROM customer_notification_settings")).scalar()
            assert value == "user0@example.com"
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()
