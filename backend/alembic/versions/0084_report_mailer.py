"""Scheduled report mails (ADR 0039): per customer, the Recovery Evidence PDF of the last month or
quarter, mailed on a set day. Extends `customer_notification_settings` -- the report recipient and
switch were already there, unused -- with the schedule and the delivery status.

Revision ID: 0084
Revises: 0083
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0084"
down_revision: str | None = "0083"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "customer_notification_settings"


def upgrade() -> None:
    # Several comma-separated recipients now, like the alarm recipient.
    op.alter_column(TABLE, "report_notification_email", existing_type=sa.String(255), type_=sa.String(1024))
    op.add_column(TABLE, sa.Column("report_frequency", sa.String(16), nullable=False, server_default="monthly"))
    op.add_column(TABLE, sa.Column("report_send_day", sa.SmallInteger(), nullable=False, server_default="1"))
    op.add_column(TABLE, sa.Column("report_framework", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(TABLE, sa.Column("report_last_period_end", sa.Date(), nullable=True))
    op.add_column(TABLE, sa.Column("report_last_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("report_last_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("report_last_error", sa.Text(), nullable=True))
    op.add_column(
        TABLE,
        sa.Column(
            "report_last_history_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("report_history.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_customer_notification_settings_report_frequency", TABLE, "report_frequency IN ('monthly', 'quarterly')"
    )
    op.create_check_constraint(
        "ck_customer_notification_settings_report_send_day", TABLE, "report_send_day BETWEEN 1 AND 28"
    )
    # Nothing ever sent report mails before, so a switch left on from the old form would start
    # mailing on the next pass. Start everyone off; the new panel turns it on deliberately.
    op.execute(f"UPDATE {TABLE} SET report_notifications_enabled = false")


def downgrade() -> None:
    op.drop_constraint("ck_customer_notification_settings_report_send_day", TABLE, type_="check")
    op.drop_constraint("ck_customer_notification_settings_report_frequency", TABLE, type_="check")
    for column in (
        "report_last_history_id",
        "report_last_error",
        "report_last_sent_at",
        "report_last_attempt_at",
        "report_last_period_end",
        "report_framework",
        "report_send_day",
        "report_frequency",
    ):
        op.drop_column(TABLE, column)
    op.execute(
        f"UPDATE {TABLE} SET report_notification_email = split_part(report_notification_email, ',', 1) "
        "WHERE length(report_notification_email) > 255"
    )
    op.alter_column(TABLE, "report_notification_email", existing_type=sa.String(1024), type_=sa.String(255))
