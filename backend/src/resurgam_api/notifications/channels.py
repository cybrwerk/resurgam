"""Notification channels: target handling, delivery and the periodic pass
(docs/adr/0038).

Each pass mirrors the per-customer alert mailer (`alert_mailer.py`): the
live alarm list is diffed against what this channel already delivered
(`NotificationChannelAlarmState`), and at most one message per channel
goes out -- new, escalated, reminder and (optionally) resolved alarms in
one digest. A platform channel sees every alarm, a customer channel only
that customer's. A failed delivery marks nothing as delivered and backs
off for `FAILURE_BACKOFF_MINUTES`, exactly like the mailer, and never
affects the mail or another channel.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from resurgam_api.alert_mailer import (
    FAILURE_BACKOFF_MINUTES,
    AlarmDigest,
    app_display_name,
    dashboard_url_for,
    diff_alarms,
)
from resurgam_api.config import Settings
from resurgam_api.inventory.alarms import compute_alarms
from resurgam_api.models.notification_channel import (
    NotificationChannel,
    NotificationChannelAlarmState,
    NotificationChannelKind,
    UrlPolicy,
)
from resurgam_api.models.secrets import SecretPurpose, SecretReference
from resurgam_api.models.tenancy import Customer
from resurgam_api.notifications import formats
from resurgam_api.notifications.http import TargetNotAllowedError, check_url_shape, display_target, make_client
from resurgam_api.schemas.alarm import AlarmOut
from resurgam_api.secrets.local_provider import LocalEncryptedSecretsProvider
from resurgam_api.secrets.provider import SecretNotFoundError

logger = logging.getLogger("resurgam_api.notifications")

NOTIFICATION_INTERVAL_SECONDS = 300
NTFY_DEFAULT_SERVER = "https://ntfy.sh"
_URL_KINDS = {
    NotificationChannelKind.WEBHOOK.value,
    NotificationChannelKind.TEAMS.value,
    NotificationChannelKind.SLACK.value,
}


class ChannelTargetError(ValueError):
    """Target settings that cannot be used; the message is shown to the operator."""


@dataclass
class ChannelTarget:
    """Where and how to deliver -- stored encrypted as one JSON value."""

    url: str | None = None
    signing_secret: str | None = None
    server_url: str | None = None
    topic: str | None = None
    token: str | None = None

    def to_json(self) -> str:
        return json.dumps({k: v for k, v in self.__dict__.items() if v})

    @classmethod
    def from_json(cls, value: str) -> ChannelTarget:
        data = json.loads(value)
        return cls(**{k: data.get(k) for k in ("url", "signing_secret", "server_url", "topic", "token")})

    def endpoint(self, kind: str) -> str:
        """The URL the appliance connects to (checked against the URL policy)."""
        if kind in _URL_KINDS:
            return self.url or ""
        return self.server_url or ""


def normalize_target(kind: str, target: ChannelTarget, *, public_only: bool) -> ChannelTarget:
    """Validate the fields `kind` needs, drop the ones it doesn't, and check
    the URL against the policy. Raises `ChannelTargetError`."""

    def clean(value: str | None) -> str | None:
        value = (value or "").strip()
        return value or None

    if kind in _URL_KINDS:
        result = ChannelTarget(url=clean(target.url))
        if not result.url:
            raise ChannelTargetError("A webhook URL is required.")
        if kind == NotificationChannelKind.WEBHOOK.value:
            result.signing_secret = clean(target.signing_secret)
            if result.signing_secret and len(result.signing_secret) < 16:
                raise ChannelTargetError("The signing secret must be at least 16 characters long.")
    elif kind == NotificationChannelKind.NTFY.value:
        result = ChannelTarget(
            server_url=clean(target.server_url) or NTFY_DEFAULT_SERVER,
            topic=clean(target.topic),
            token=clean(target.token),
        )
        if not result.topic or "/" in result.topic or len(result.topic) > 64:
            raise ChannelTargetError("An ntfy topic is required (up to 64 characters, no '/').")
    elif kind == NotificationChannelKind.GOTIFY.value:
        result = ChannelTarget(server_url=clean(target.server_url), token=clean(target.token))
        if not result.server_url:
            raise ChannelTargetError("The Gotify server URL is required.")
        if not result.token:
            raise ChannelTargetError("A Gotify application token is required.")
    else:
        raise ChannelTargetError(f"Unknown channel kind {kind!r}.")
    endpoint = result.endpoint(kind)
    if len(endpoint) > 2000:
        raise ChannelTargetError("The URL is too long.")
    try:
        check_url_shape(endpoint, public_only=public_only)
    except TargetNotAllowedError as exc:
        raise ChannelTargetError(str(exc)) from exc
    return result


# --- secret storage -------------------------------------------------------------


def _reference_key(channel_id: uuid.UUID) -> str:
    return f"notification_channel/{channel_id}"


def store_target(db: Session, settings: Settings, channel: NotificationChannel, target: ChannelTarget) -> None:
    key = _reference_key(channel.id)
    ref = db.query(SecretReference).filter_by(reference_key=key).one_or_none()
    if ref is None:
        ref = SecretReference(
            reference_key=key,
            description=f"Notification channel target ({channel.kind})",
            purpose=SecretPurpose.NOTIFICATION_CHANNEL.value,
        )
        db.add(ref)
        db.flush()
    else:
        ref.last_rotated_at = datetime.now(UTC)
    LocalEncryptedSecretsProvider(db, settings.secrets_local_encryption_key).store(key, target.to_json())
    channel.secret_ref_id = ref.id
    channel.target_display = display_target(target.endpoint(channel.kind))[:300]


def load_target(db: Session, settings: Settings, channel: NotificationChannel) -> ChannelTarget | None:
    if channel.secret_ref_id is None:
        return None
    ref = db.get(SecretReference, channel.secret_ref_id)
    if ref is None:
        return None
    try:
        raw = LocalEncryptedSecretsProvider(db, settings.secrets_local_encryption_key).retrieve(ref.reference_key)
    except SecretNotFoundError:
        return None
    return ChannelTarget.from_json(raw)


def delete_target(db: Session, channel: NotificationChannel) -> None:
    ref = db.get(SecretReference, channel.secret_ref_id) if channel.secret_ref_id else None
    channel.secret_ref_id = None
    if ref is not None:
        db.delete(ref)  # its encrypted value goes with it (ON DELETE CASCADE)


# --- delivery ---------------------------------------------------------------------


class DeliveryError(Exception):
    pass


def build_request(kind: str, note: formats.Notification, target: ChannelTarget) -> formats.OutboundRequest:
    if kind == NotificationChannelKind.WEBHOOK.value:
        return formats.webhook_request(note, target.url or "", target.signing_secret)
    if kind == NotificationChannelKind.TEAMS.value:
        return formats.teams_request(note, target.url or "")
    if kind == NotificationChannelKind.SLACK.value:
        return formats.slack_request(note, target.url or "")
    if kind == NotificationChannelKind.NTFY.value:
        return formats.ntfy_request(note, target.server_url or NTFY_DEFAULT_SERVER, target.topic or "", target.token)
    if kind == NotificationChannelKind.GOTIFY.value:
        return formats.gotify_request(note, target.server_url or "", target.token or "")
    raise DeliveryError(f"unknown channel kind {kind!r}")


def _response_error(response: httpx.Response) -> str | None:
    if 200 <= response.status_code < 300:
        return None
    if 300 <= response.status_code < 400:
        return f"HTTP {response.status_code}: the target redirects (to {response.headers.get('location', '?')}); redirects are not followed -- use the final URL."
    body = response.text.strip().replace("\n", " ")[:300]
    return f"HTTP {response.status_code}" + (f": {body}" if body else "")


def deliver(
    channel: NotificationChannel, target: ChannelTarget, note: formats.Notification, *, url_policy: str | None = None
) -> None:
    """Send one notification. `url_policy` overrides the channel's own (a
    test of unsaved target settings uses the caller's). Raises
    `DeliveryError` with a readable reason."""
    public_only = (url_policy or channel.url_policy) == UrlPolicy.PUBLIC_ONLY.value
    request = build_request(channel.kind, note, target)
    try:
        check_url_shape(request.url, public_only=public_only)
    except TargetNotAllowedError as exc:
        raise DeliveryError(str(exc)) from exc
    try:
        with make_client(public_only=public_only) as client:
            response = client.post(request.url, content=request.body, headers=request.headers)
    except httpx.TimeoutException as exc:
        raise DeliveryError(f"No answer from {display_target(request.url)} within the timeout.") from exc
    except httpx.HTTPError as exc:
        raise DeliveryError(f"Cannot reach {display_target(request.url)}: {exc}") from exc
    error = _response_error(response)
    if error:
        raise DeliveryError(error)


def _notification(
    db: Session, settings: Settings, channel: NotificationChannel, digest: AlarmDigest, *, test: bool, now: datetime
) -> formats.Notification:
    customer = db.get(Customer, channel.customer_id) if channel.customer_id else None
    return formats.Notification(
        app_name=app_display_name(db),
        customer_id=str(customer.id) if customer else None,
        customer_name=customer.name if customer else None,
        digest=digest,
        dashboard_url=dashboard_url_for(settings),
        test=test,
        sent_at=now,
    )


def channel_alarms(db: Session, channel: NotificationChannel, alarms: list[AlarmOut] | None = None) -> list[AlarmOut]:
    """The alarms `channel` reports: all of them for a platform channel,
    the customer's own for a customer channel."""
    if alarms is None:
        alarms = compute_alarms(db, None if channel.customer_id is None else {channel.customer_id})
    if channel.customer_id is None:
        return list(alarms)
    return [a for a in alarms if a.customer_id == channel.customer_id]


def send_test(
    db: Session,
    settings: Settings,
    channel: NotificationChannel,
    target: ChannelTarget,
    *,
    url_policy: str | None = None,
) -> None:
    """A real message marked as a test, listing the currently open alarms.
    Changes no delivery state. Raises `DeliveryError`."""
    digest = AlarmDigest(still_open=channel_alarms(db, channel))
    note = _notification(db, settings, channel, digest, test=True, now=datetime.now(UTC))
    deliver(channel, target, note, url_policy=url_policy)


def _process_channel(
    db: Session, settings: Settings, channel: NotificationChannel, alarms: list[AlarmOut], now: datetime
) -> None:
    if (
        channel.last_error
        and channel.last_attempt_at is not None
        and channel.last_attempt_at > now - timedelta(minutes=FAILURE_BACKOFF_MINUTES)
    ):
        return
    states = db.query(NotificationChannelAlarmState).filter_by(channel_id=channel.id).all()
    digest, below_threshold = diff_alarms(channel.min_severity, channel.reminder_hours, alarms, states, now)
    for state in below_threshold:
        db.delete(state)

    needs_message = bool(
        digest.new or digest.escalated or digest.reminder or (digest.resolved and channel.notify_resolved)
    )
    states_by_key = {(s.entity_type, s.entity_id): s for s in states}
    if not needs_message:
        for state in digest.resolved:
            db.delete(state)
        for alarm in digest.still_open:
            state = states_by_key[(alarm.entity_type, alarm.entity_id)]
            state.severity, state.message = alarm.severity, alarm.message
        db.commit()
        return

    if not channel.notify_resolved:
        for state in digest.resolved:
            db.delete(state)
        digest.resolved = []

    target = load_target(db, settings, channel)
    channel.last_attempt_at = now
    if target is None:
        channel.last_error = "The channel's target settings are missing; edit the channel and enter them again."
        db.commit()
        return
    try:
        deliver(channel, target, _notification(db, settings, channel, digest, test=False, now=now))
    except DeliveryError as exc:
        channel.last_error = str(exc)[:2000]
        db.commit()
        logger.warning("notification channel %s (%s) failed: %s", channel.id, channel.kind, exc)
        return

    for alarm in digest.current:
        state = states_by_key.get((alarm.entity_type, alarm.entity_id))
        if state is None:
            db.add(
                NotificationChannelAlarmState(
                    channel_id=channel.id,
                    entity_type=alarm.entity_type,
                    entity_id=alarm.entity_id,
                    alarm_type=alarm.type,
                    severity=alarm.severity,
                    message=alarm.message,
                    first_notified_at=now,
                    last_notified_at=now,
                )
            )
        else:
            state.alarm_type, state.severity, state.message = alarm.type, alarm.severity, alarm.message
            state.last_notified_at = now
    for state in digest.resolved:
        db.delete(state)
    channel.last_sent_at = now
    channel.last_error = None
    db.commit()


def run_notification_channels(db: Session, settings: Settings, now: datetime | None = None) -> None:
    """One pass over every enabled channel. A failure in one channel is
    logged and rolled back without affecting the others."""
    now = now or datetime.now(UTC)

    # A disabled channel forgets what it delivered, so switching it back on
    # reports everything open at that point -- same rule as the mailer.
    disabled_ids = [c.id for c in db.query(NotificationChannel.id).filter(NotificationChannel.enabled.is_(False)).all()]
    if disabled_ids:
        db.query(NotificationChannelAlarmState).filter(
            NotificationChannelAlarmState.channel_id.in_(disabled_ids)
        ).delete(synchronize_session=False)
        db.commit()

    channels = db.query(NotificationChannel).filter(NotificationChannel.enabled.is_(True)).all()
    if not channels:
        return
    alarms = compute_alarms(db, None)
    for channel in channels:
        channel_id = channel.id
        try:
            _process_channel(db, settings, channel, channel_alarms(db, channel, alarms), now)
        except Exception:
            db.rollback()
            logger.exception("notification channel pass failed for %s", channel_id)
