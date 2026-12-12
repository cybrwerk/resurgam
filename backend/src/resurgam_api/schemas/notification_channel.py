from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

ChannelKindLiteral = Literal["webhook", "teams", "slack", "ntfy", "gotify"]

_KIND_DESCRIPTION = (
    "Where messages go: `webhook` (RESURGAM's JSON document POSTed to any URL, optionally HMAC-signed), `teams` "
    "(Microsoft Teams channel via a Power Automate 'Workflows' webhook URL), `slack` (Slack incoming webhook URL), "
    "`ntfy` (ntfy server + topic, e.g. ntfy.sh or self-hosted) or `gotify` (Gotify server + application token)."
)


class ChannelTargetIn(BaseModel):
    """Target settings. Which fields apply depends on `kind`; the others are
    ignored. Stored encrypted and never returned by the API."""

    url: str | None = Field(
        default=None,
        description="`webhook`, `teams`, `slack`: the full webhook URL. For Teams and Slack the URL itself is the "
        "credential -- treat it like a password.",
        examples=["https://hooks.slack.com/services/T000/B000/XXXX"],
    )
    signing_secret: str | None = Field(
        default=None,
        description="`webhook` only, optional, at least 16 characters: RESURGAM then signs every request with "
        "HMAC-SHA256 and sends `X-Resurgam-Timestamp` and `X-Resurgam-Signature: sha256=<hex>` computed over "
        "`<timestamp>.<raw body>`.",
    )
    server_url: str | None = Field(
        default=None,
        description="`ntfy`: the ntfy server (default https://ntfy.sh). `gotify`: the Gotify server, e.g. "
        "https://gotify.example.com -- messages go to `<server_url>/message`.",
    )
    topic: str | None = Field(
        default=None,
        description="`ntfy` only, required: the topic to publish to (up to 64 characters, no '/'). On a public "
        "server anyone who knows the topic can read it, so pick a hard-to-guess name or use an access token.",
    )
    token: str | None = Field(
        default=None,
        description="`ntfy`: optional access token (sent as `Authorization: Bearer`). `gotify`: required "
        "application token (sent as `X-Gotify-Key`).",
    )


class NotificationChannelOut(BaseModel):
    """A chat or webhook channel that receives alarm notifications."""

    id: UUID = Field(description="Channel ID.")
    customer_id: UUID | None = Field(
        description="The customer whose alarms this channel receives. Null: a platform channel that receives every "
        "alarm, including alarms without a customer (e.g. guests no backup job covers)."
    )
    customer_name: str | None = Field(description="Display name of `customer_id`; null for a platform channel.")
    name: str = Field(description="Label chosen by the operator, e.g. 'Ops Teams channel'.")
    kind: ChannelKindLiteral = Field(description=_KIND_DESCRIPTION)
    enabled: bool = Field(description="Whether alarm notifications are sent to this channel.")
    target_display: str = Field(
        description="Scheme, host and port of the target, e.g. 'https://hooks.slack.com'. The full URL, topic and "
        "tokens are stored encrypted and never returned."
    )
    has_target: bool = Field(
        description="False if the stored target settings could not be read (e.g. after restoring a configuration "
        "backup with a different secrets key); edit the channel and enter them again."
    )
    url_policy: Literal["any", "public_only"] = Field(
        description="`any`: target set by a platform admin, any address allowed. `public_only`: target set by a "
        "customer admin -- only HTTPS to public addresses, checked against the resolved IP on every connection."
    )
    min_severity: Literal["warning", "critical"] = Field(
        description="'warning' sends every alarm; 'critical' only critical ones."
    )
    notify_resolved: bool = Field(description="Also send a message when a delivered alarm clears.")
    reminder_hours: int | None = Field(
        description="Re-send alarms that are still open every this many hours. Null: each alarm is sent once "
        "(and again only if it escalates to critical)."
    )
    open_alarm_count: int = Field(
        description="Alarms this channel would report right now (at or above `min_severity`)."
    )
    notified_alarm_count: int = Field(description="Open alarms this channel already delivered.")
    last_attempt_at: datetime | None = Field(description="When RESURGAM last tried to send to this channel.")
    last_sent_at: datetime | None = Field(description="When the last notification was accepted by the target.")
    last_error: str | None = Field(
        description="Why the last attempt failed (HTTP status and the target's answer, timeout, blocked address), "
        "or null after a successful send. After a failure RESURGAM retries after 15 minutes."
    )
    created_at: datetime = Field(description="When the channel was created.")


class CreateNotificationChannelRequest(BaseModel):
    customer_id: UUID | None = Field(
        default=None,
        description="Customer whose alarms the channel receives. Omitted or null: a platform channel (every alarm) "
        "-- `platform_admin` only. A `customer_admin` may create channels for their own customer.",
    )
    name: str = Field(min_length=1, max_length=100, description="Label shown in the UI and the audit log.")
    kind: ChannelKindLiteral = Field(description=_KIND_DESCRIPTION)
    target: ChannelTargetIn = Field(description="Where to send; see the fields for which apply to `kind`.")
    enabled: bool = Field(default=True, description="Start sending right away.")
    min_severity: Literal["warning", "critical"] = Field(
        default="warning", description="'warning' = every alarm, 'critical' = critical alarms only."
    )
    notify_resolved: bool = Field(default=True, description="Also send when a delivered alarm clears.")
    reminder_hours: int | None = Field(
        default=None, ge=1, le=720, description="Re-send still-open alarms every N hours (1-720). Null: no reminders."
    )


class UpdateNotificationChannelRequest(BaseModel):
    """Partial update: only fields that are set change."""

    name: str | None = Field(default=None, min_length=1, max_length=100, description="New label.")
    target: ChannelTargetIn | None = Field(
        default=None,
        description="New target settings, replacing the stored ones completely. Omitted: the stored target stays. "
        "The channel's `url_policy` follows whoever sets the target last.",
    )
    enabled: bool | None = Field(default=None, description="Turn sending on or off.")
    min_severity: Literal["warning", "critical"] | None = Field(default=None, description="See the create request.")
    notify_resolved: bool | None = Field(default=None, description="See the create request.")
    reminder_hours: int | None = Field(
        default=None, ge=1, le=720, description="Re-send interval in hours; send null explicitly to turn reminders off."
    )


class TestNotificationChannelRequest(BaseModel):
    target: ChannelTargetIn | None = Field(
        default=None,
        description="Try these target settings instead of the stored ones (e.g. before saving). The kind stays the "
        "channel's own. Omitted: the stored target.",
    )


class TestNotificationChannelResponse(BaseModel):
    sent: bool = Field(description="True if the target accepted the test message (HTTP 2xx).")
    error: str | None = Field(description="Why sending failed, or null on success.")
