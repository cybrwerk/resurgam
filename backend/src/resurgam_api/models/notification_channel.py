"""Chat and webhook notification channels (docs/adr/0038).

A channel delivers the same alarm digest as the per-customer alert mailer
(`alert_mailer.py`) to a generic webhook, Microsoft Teams, Slack, ntfy or
Gotify. It belongs to one customer (that customer's alarms) or, with
`customer_id` null, to the platform (every alarm, including those without
a customer).

Everything that grants access to the target -- the Teams/Slack webhook
URL, the ntfy topic and token, the Gotify app token, the webhook signing
secret -- lives in the secrets provider as one JSON value
(`SecretPurpose.NOTIFICATION_CHANNEL`), never in this table.
`target_display` keeps only scheme, host and port for the UI.
"""

import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from resurgam_api.db import Base
from resurgam_api.models.base import CreatedAtMixin, UUIDPrimaryKeyMixin


class NotificationChannelKind(str, Enum):
    WEBHOOK = "webhook"
    TEAMS = "teams"
    SLACK = "slack"
    NTFY = "ntfy"
    GOTIFY = "gotify"


class UrlPolicy(str, Enum):
    # Set by a platform admin: any address, including a self-hosted ntfy
    # or Gotify on the management network.
    ANY = "any"
    # Set by a customer admin: only public addresses over HTTPS, checked
    # against the resolved IP at every connection (ADR 0038).
    PUBLIC_ONLY = "public_only"


class NotificationChannel(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    __tablename__ = "notification_channels"

    # Null = platform channel: receives every alarm.
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    secret_ref_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("secret_references.id", ondelete="SET NULL"), nullable=True
    )
    target_display: Mapped[str] = mapped_column(String(300), nullable=False)
    url_policy: Mapped[str] = mapped_column(String(16), nullable=False, default=UrlPolicy.ANY.value)
    min_severity: Mapped[str] = mapped_column(String(16), nullable=False, default="warning")
    notify_resolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    reminder_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('webhook', 'teams', 'slack', 'ntfy', 'gotify')", name="ck_notification_channels_kind"
        ),
        CheckConstraint("url_policy IN ('any', 'public_only')", name="ck_notification_channels_url_policy"),
        CheckConstraint("min_severity IN ('warning', 'critical')", name="ck_notification_channels_min_severity"),
        CheckConstraint(
            "reminder_hours IS NULL OR reminder_hours BETWEEN 1 AND 720",
            name="ck_notification_channels_reminder_hours",
        ),
    )


class NotificationChannelAlarmState(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    """One alarm a channel already delivered -- the channel's own copy of
    `CustomerAlarmNotificationState`, so a failing webhook never holds
    back the mail or another channel."""

    __tablename__ = "notification_channel_alarm_states"

    channel_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("notification_channels.id", ondelete="CASCADE"), nullable=False, index=True
    )
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    alarm_type: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    first_notified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_notified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "channel_id", "entity_type", "entity_id", name="uq_notification_channel_alarm_states_channel_entity"
        ),
    )
