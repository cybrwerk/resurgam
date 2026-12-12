"""Chat and webhook notification channels (docs/adr/0038): `notification_channels`
(webhook / Teams / Slack / ntfy / Gotify, per customer or platform-wide), their
per-channel delivery state `notification_channel_alarm_states`, and
`notification_channel` added to `secret_references.purpose`'s allowed values.

Revision ID: 0082
Revises: 0081
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0082"
down_revision: str | None = "0081"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_PURPOSES = (
    "infra_credential",
    "mfa_totp",
    "oidc_client_secret",
    "smtp_password",
    "pbs_encryption_key",
    "update_source_token",
)
_NEW_PURPOSES = _OLD_PURPOSES + ("notification_channel",)


def _purpose_check(purposes: tuple[str, ...]) -> None:
    op.drop_constraint("ck_secret_references_purpose", "secret_references", type_="check")
    allowed = ", ".join(f"'{p}'" for p in purposes)
    op.create_check_constraint("ck_secret_references_purpose", "secret_references", sa.text(f"purpose IN ({allowed})"))


def upgrade() -> None:
    _purpose_check(_NEW_PURPOSES)

    op.create_table(
        "notification_channels",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column(
            "customer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "secret_ref_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("secret_references.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("target_display", sa.String(300), nullable=False),
        sa.Column("url_policy", sa.String(16), nullable=False, server_default="any"),
        sa.Column("min_severity", sa.String(16), nullable=False, server_default="warning"),
        sa.Column("notify_resolved", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("reminder_hours", sa.Integer(), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('webhook', 'teams', 'slack', 'ntfy', 'gotify')", name="ck_notification_channels_kind"
        ),
        sa.CheckConstraint("url_policy IN ('any', 'public_only')", name="ck_notification_channels_url_policy"),
        sa.CheckConstraint("min_severity IN ('warning', 'critical')", name="ck_notification_channels_min_severity"),
        sa.CheckConstraint(
            "reminder_hours IS NULL OR reminder_hours BETWEEN 1 AND 720",
            name="ck_notification_channels_reminder_hours",
        ),
    )
    op.create_index("ix_notification_channels_customer_id", "notification_channels", ["customer_id"])

    op.create_table(
        "notification_channel_alarm_states",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column(
            "channel_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("notification_channels.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("entity_type", sa.String(32), nullable=False),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("alarm_type", sa.String(64), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("first_notified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "channel_id", "entity_type", "entity_id", name="uq_notification_channel_alarm_states_channel_entity"
        ),
    )
    op.create_index(
        "ix_notification_channel_alarm_states_channel_id", "notification_channel_alarm_states", ["channel_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_notification_channel_alarm_states_channel_id", table_name="notification_channel_alarm_states")
    op.drop_table("notification_channel_alarm_states")
    op.drop_index("ix_notification_channels_customer_id", table_name="notification_channels")
    # The channels' secrets go with them; the purpose check can then be narrowed again.
    op.execute("DELETE FROM secret_references WHERE purpose = 'notification_channel'")
    op.drop_table("notification_channels")
    _purpose_check(_OLD_PURPOSES)
