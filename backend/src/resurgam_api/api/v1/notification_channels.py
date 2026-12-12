"""Chat and webhook notification channels (docs/adr/0038)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from resurgam_api.alert_mailer import SEVERITY_RANK
from resurgam_api.auth.dependency import get_current_user
from resurgam_api.auth.models import AuthenticatedUser
from resurgam_api.auth.scope import require_customer_admin_access_for_customer, visible_customer_ids
from resurgam_api.config import Settings, get_settings
from resurgam_api.db import get_db
from resurgam_api.errors import ResurgamApiError
from resurgam_api.inventory.alarms import compute_alarms
from resurgam_api.models.audit import AuditEvent
from resurgam_api.models.identity import RoleKey
from resurgam_api.models.notification_channel import NotificationChannel, NotificationChannelAlarmState, UrlPolicy
from resurgam_api.models.tenancy import Customer
from resurgam_api.notifications.channels import (
    ChannelTarget,
    ChannelTargetError,
    DeliveryError,
    channel_alarms,
    delete_target,
    load_target,
    normalize_target,
    send_test,
    store_target,
)
from resurgam_api.schemas.alarm import AlarmOut
from resurgam_api.schemas.notification_channel import (
    ChannelTargetIn,
    CreateNotificationChannelRequest,
    NotificationChannelOut,
    TestNotificationChannelRequest,
    TestNotificationChannelResponse,
    UpdateNotificationChannelRequest,
)

router = APIRouter(prefix="/notification-channels", tags=["notification-channels"])

_CHANNEL_ID = Path(description="Notification channel ID.")


def _is_platform_admin(user: AuthenticatedUser) -> bool:
    return user.has_role(RoleKey.PLATFORM_ADMIN)


def _policy_for(user: AuthenticatedUser) -> UrlPolicy:
    return UrlPolicy.ANY if _is_platform_admin(user) else UrlPolicy.PUBLIC_ONLY


def _require_manage(user: AuthenticatedUser, customer_id: uuid.UUID | None) -> None:
    """Platform channels: platform_admin. Customer channels: platform_admin
    or that customer's customer_admin. 404, not 403, like the other
    customer-scoped endpoints."""
    if customer_id is None:
        if not _is_platform_admin(user):
            raise ResurgamApiError(code="not_found", message="Not found.", status_code=404)
        return
    require_customer_admin_access_for_customer(user, customer_id)


def _get_visible_or_404(db: Session, channel_id: uuid.UUID, user: AuthenticatedUser) -> NotificationChannel:
    channel = db.get(NotificationChannel, channel_id)
    visible = visible_customer_ids(user)
    if channel is None or (visible is not None and (channel.customer_id is None or channel.customer_id not in visible)):
        raise ResurgamApiError(code="not_found", message="Notification channel not found.", status_code=404)
    return channel


def _to_target(body: ChannelTargetIn) -> ChannelTarget:
    return ChannelTarget(
        url=body.url, signing_secret=body.signing_secret, server_url=body.server_url, topic=body.topic, token=body.token
    )


def _normalize(kind: str, body: ChannelTargetIn, user: AuthenticatedUser) -> ChannelTarget:
    try:
        return normalize_target(kind, _to_target(body), public_only=_policy_for(user) == UrlPolicy.PUBLIC_ONLY)
    except ChannelTargetError as exc:
        raise ResurgamApiError(code="invalid_channel_target", message=str(exc), status_code=422) from exc


def _to_out(
    db: Session, settings: Settings, channel: NotificationChannel, alarms: list[AlarmOut] | None = None
) -> NotificationChannelOut:
    min_rank = SEVERITY_RANK.get(channel.min_severity, 1)
    open_keys = {
        (a.entity_type, a.entity_id)
        for a in channel_alarms(db, channel, alarms)
        if SEVERITY_RANK.get(a.severity, 0) >= min_rank
    }
    notified = sum(
        1
        for s in db.query(NotificationChannelAlarmState).filter_by(channel_id=channel.id).all()
        if (s.entity_type, s.entity_id) in open_keys
    )
    customer = db.get(Customer, channel.customer_id) if channel.customer_id else None
    return NotificationChannelOut(
        id=channel.id,
        customer_id=channel.customer_id,
        customer_name=customer.name if customer else None,
        name=channel.name,
        kind=channel.kind,
        enabled=channel.enabled,
        target_display=channel.target_display,
        has_target=load_target(db, settings, channel) is not None,
        url_policy=channel.url_policy,
        min_severity=channel.min_severity,
        notify_resolved=channel.notify_resolved,
        reminder_hours=channel.reminder_hours,
        open_alarm_count=len(open_keys),
        notified_alarm_count=notified,
        last_attempt_at=channel.last_attempt_at,
        last_sent_at=channel.last_sent_at,
        last_error=channel.last_error,
        created_at=channel.created_at,
    )


def _audit(
    request: Request, user: AuthenticatedUser, action: str, channel: NotificationChannel, **detail
) -> AuditEvent:
    return AuditEvent(
        actor_user_id=user.user_id,
        action=action,
        target_type="notification_channel",
        target_id=str(channel.id),
        customer_id=channel.customer_id,
        correlation_id=getattr(request.state, "correlation_id", None),
        detail={
            "name": channel.name,
            "kind": channel.kind,
            "customer_id": str(channel.customer_id) if channel.customer_id else None,
            **detail,
        },
    )


@router.get("", response_model=list[NotificationChannelOut])
def list_notification_channels(
    customer_id: uuid.UUID | None = Query(
        default=None, description="Only this customer's channels. Omitted: every channel the caller may see."
    ),
    platform: bool = Query(
        default=False,
        description="Only platform channels (no customer). `platform_admin` only; ignored together with `customer_id`.",
    ),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[NotificationChannelOut]:
    """Notification channels, platform channels first, then by customer and
    name. A platform admin sees all of them; everyone else sees the
    channels of the customers they belong to (never platform channels)."""
    visible = visible_customer_ids(user)
    query = db.query(NotificationChannel)
    if customer_id is not None:
        if visible is not None and customer_id not in visible:
            return []
        query = query.filter(NotificationChannel.customer_id == customer_id)
    elif platform:
        if visible is not None:
            return []
        query = query.filter(NotificationChannel.customer_id.is_(None))
    elif visible is not None:
        if not visible:
            return []
        query = query.filter(NotificationChannel.customer_id.in_(visible))
    channels = query.all()
    channels.sort(key=lambda c: (c.customer_id is not None, str(c.customer_id or ""), c.name.lower()))
    alarms = compute_alarms(db, visible) if channels else []
    return [_to_out(db, settings, c, alarms) for c in channels]


@router.post("", response_model=NotificationChannelOut, status_code=201)
def create_notification_channel(
    body: CreateNotificationChannelRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NotificationChannelOut:
    """Add a channel. Platform channels (`customer_id` null) are
    `platform_admin` only; a `customer_admin` may add channels for their own
    customer, but only to public HTTPS addresses (`url_policy`
    `public_only`). Nothing is sent until the next notification pass (every
    few minutes) -- use the test endpoint to check the target right away."""
    if body.customer_id is not None and db.get(Customer, body.customer_id) is None:
        raise ResurgamApiError(code="not_found", message="Customer not found.", status_code=404)
    _require_manage(user, body.customer_id)
    target = _normalize(body.kind, body.target, user)
    channel = NotificationChannel(
        id=uuid.uuid4(),
        customer_id=body.customer_id,
        name=body.name.strip(),
        kind=body.kind,
        enabled=body.enabled,
        url_policy=_policy_for(user).value,
        min_severity=body.min_severity,
        notify_resolved=body.notify_resolved,
        reminder_hours=body.reminder_hours,
        target_display="",
    )
    db.add(channel)
    db.flush()
    store_target(db, settings, channel, target)
    db.add(
        _audit(
            request,
            user,
            "notification_channel_created",
            channel,
            target=channel.target_display,
            url_policy=channel.url_policy,
        )
    )
    db.commit()
    db.refresh(channel)
    return _to_out(db, settings, channel)


@router.get("/{channel_id}", response_model=NotificationChannelOut)
def get_notification_channel(
    channel_id: Annotated[uuid.UUID, _CHANNEL_ID],
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NotificationChannelOut:
    """One channel and its delivery status."""
    return _to_out(db, settings, _get_visible_or_404(db, channel_id, user))


@router.put("/{channel_id}", response_model=NotificationChannelOut)
def update_notification_channel(
    channel_id: Annotated[uuid.UUID, _CHANNEL_ID],
    body: UpdateNotificationChannelRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NotificationChannelOut:
    """Change a channel. Same access as creating it. A new `target`
    replaces the stored one and sets `url_policy` from the caller's role;
    changing the target or switching the channel on clears the last error
    so delivery is retried at the next pass."""
    channel = _get_visible_or_404(db, channel_id, user)
    _require_manage(user, channel.customer_id)
    fields = body.model_fields_set
    changed: list[str] = []
    if body.target is not None:
        target = _normalize(channel.kind, body.target, user)
        store_target(db, settings, channel, target)
        channel.url_policy = _policy_for(user).value
        channel.last_error = None
        changed.append("target")
    if body.name is not None:
        channel.name = body.name.strip()
        changed.append("name")
    if body.enabled is not None:
        if body.enabled and not channel.enabled:
            channel.last_error = None
        channel.enabled = body.enabled
        changed.append("enabled")
    if body.min_severity is not None:
        channel.min_severity = body.min_severity
        changed.append("min_severity")
    if body.notify_resolved is not None:
        channel.notify_resolved = body.notify_resolved
        changed.append("notify_resolved")
    if "reminder_hours" in fields:
        channel.reminder_hours = body.reminder_hours
        changed.append("reminder_hours")
    db.add(
        _audit(
            request,
            user,
            "notification_channel_updated",
            channel,
            changed=changed,
            enabled=channel.enabled,
            target=channel.target_display,
            url_policy=channel.url_policy,
        )
    )
    db.commit()
    db.refresh(channel)
    return _to_out(db, settings, channel)


@router.delete("/{channel_id}", status_code=204)
def delete_notification_channel(
    channel_id: Annotated[uuid.UUID, _CHANNEL_ID],
    request: Request,
    db: Session = Depends(get_db),
    user: AuthenticatedUser = Depends(get_current_user),
) -> None:
    """Remove a channel, its stored target and its delivery state. Same
    access as creating it."""
    channel = _get_visible_or_404(db, channel_id, user)
    _require_manage(user, channel.customer_id)
    db.add(_audit(request, user, "notification_channel_deleted", channel))
    delete_target(db, channel)
    db.delete(channel)
    db.commit()


@router.post("/{channel_id}/test", response_model=TestNotificationChannelResponse)
def test_notification_channel(
    channel_id: Annotated[uuid.UUID, _CHANNEL_ID],
    request: Request,
    body: TestNotificationChannelRequest | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: AuthenticatedUser = Depends(get_current_user),
) -> TestNotificationChannelResponse:
    """Send a real message, marked as a test, listing the alarms open right
    now -- to the stored target, or to `target` if given (checked with the
    caller's own URL policy). Changes no delivery state. Same access as
    editing the channel. Delivery problems come back as `sent: false` with
    the reason, not as an HTTP error."""
    channel = _get_visible_or_404(db, channel_id, user)
    _require_manage(user, channel.customer_id)
    url_policy: str | None = None
    if body is not None and body.target is not None:
        target = _normalize(channel.kind, body.target, user)
        url_policy = _policy_for(user).value
    else:
        loaded = load_target(db, settings, channel)
        if loaded is None:
            raise ResurgamApiError(
                code="notification_channel_no_target",
                message="The channel's target settings are missing; pass `target` or edit the channel.",
                status_code=422,
            )
        target = loaded
    error: str | None = None
    try:
        send_test(db, settings, channel, target, url_policy=url_policy)
    except DeliveryError as exc:
        error = str(exc)
    db.add(_audit(request, user, "notification_channel_test_sent", channel, sent=error is None))
    db.commit()
    return TestNotificationChannelResponse(sent=error is None, error=error)
