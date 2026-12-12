"""Request bodies for each notification channel kind (ADR 0038).

Formats follow each vendor's own documentation (checked 2026-12-11):

- Teams: a Power Automate "Workflows" webhook ("Post to a channel when a
  webhook request is received") takes an Adaptive Card wrapped in a
  `message` with one attachment; 28 KB at most; no auth header.
- Slack: incoming webhook, `text` (required, the notification fallback)
  plus Block Kit `blocks`; success is HTTP 200 with the body `ok`.
- ntfy: "publish as JSON" -- POST to the server's root URL with `topic`;
  priority 1-5; optional `Authorization: Bearer <token>`; ~4 KB message.
- Gotify: POST `<server>/message` with `X-Gotify-Key: <app token>`;
  `client::display` markdown and `client::notification` click extras.
- Generic webhook: RESURGAM's own JSON document, optionally signed with
  HMAC-SHA256 (`X-Resurgam-Signature: sha256=<hex>` over
  `<X-Resurgam-Timestamp>.<body>`), so a receiver can check it came from
  this appliance.

Chat formats list at most `MAX_ITEMS_PER_SECTION` alarms per section and
point to the dashboard for the rest; the webhook document is complete.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime

from resurgam_api.alert_mailer import AlarmDigest, digest_sections, digest_subject

MAX_ITEMS_PER_SECTION = 20
MAX_MESSAGE_CHARS = 500
TEAMS_MAX_BYTES = 27_000
NTFY_MAX_BYTES = 3_900
SLACK_SECTION_CHARS = 2_900

WEBHOOK_SCHEMA_VERSION = 1


@dataclass
class Notification:
    app_name: str
    # Customer name, or None for a platform channel (every customer).
    customer_id: str | None
    customer_name: str | None
    digest: AlarmDigest
    dashboard_url: str | None
    test: bool
    sent_at: datetime

    @property
    def scope_name(self) -> str:
        return self.customer_name or "All customers"

    @property
    def title(self) -> str:
        return digest_subject(self.app_name, self.scope_name, self.digest, test=self.test)

    @property
    def level(self) -> str:
        """critical | warning | reminder | resolved | test -- drives colour and priority."""
        if self.test:
            return "test"
        changed = self.digest.new + self.digest.escalated
        if changed:
            return "critical" if any(a.severity == "critical" for a in changed) else "warning"
        if self.digest.reminder:
            return "reminder"
        return "resolved"

    def sections(self) -> list[tuple[str, list[tuple[str, str]]]]:
        sections = digest_sections(self.digest)
        if self.test and not sections:
            sections.append(("Currently open alarms", []))
        return sections

    def intro(self) -> str:
        if self.test:
            return (
                f"Test message from {self.app_name} for {self.scope_name}. "
                "Alarm notifications for this channel are delivered here."
            )
        return f"Alarm summary for {self.scope_name}."


@dataclass
class OutboundRequest:
    url: str
    headers: dict[str, str]
    body: bytes


def _clip(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _capped(items: list[tuple[str, str]], cap: int) -> tuple[list[tuple[str, str]], int]:
    return items[:cap], max(0, len(items) - cap)


def _json(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _plain_lines(note: Notification, cap: int, markdown: bool) -> list[str]:
    lines = [note.intro(), ""]
    for title, items in note.sections():
        shown, more = _capped(items, cap)
        lines.append(f"**{title}**" if markdown else f"{title}:")
        if not items:
            lines.append("- (none)")
        for severity, message in shown:
            lines.append(f"- [{severity.upper()}] {_clip(message)}")
        if more:
            lines.append(f"- … and {more} more")
        lines.append("")
    if note.dashboard_url:
        lines.append(f"Dashboard: {note.dashboard_url}")
    return lines


# --- generic webhook -------------------------------------------------------


def _alarm_json(alarm) -> dict:
    return alarm.model_dump(mode="json")


def webhook_payload(note: Notification) -> dict:
    digest = note.digest
    return {
        "schema_version": WEBHOOK_SCHEMA_VERSION,
        "event": "test" if note.test else "alarms",
        "sent_at": note.sent_at.isoformat(),
        "app_name": note.app_name,
        "scope": "customer" if note.customer_id else "platform",
        "customer": {"id": note.customer_id, "name": note.customer_name} if note.customer_id else None,
        "level": note.level,
        "title": note.title,
        "text": "\n".join(_plain_lines(note, MAX_ITEMS_PER_SECTION, markdown=False)).strip(),
        "dashboard_url": note.dashboard_url,
        "counts": {
            "new": len(digest.new),
            "escalated": len(digest.escalated),
            "still_open": len(digest.still_open),
            "resolved": len(digest.resolved),
            "open": len(digest.current),
            "critical_open": sum(1 for a in digest.current if a.severity == "critical"),
        },
        "alarms": {
            "new": [_alarm_json(a) for a in digest.new],
            "escalated": [_alarm_json(a) for a in digest.escalated],
            "still_open": [_alarm_json(a) for a in digest.still_open],
            "resolved": [
                {
                    "type": s.alarm_type,
                    "severity": s.severity,
                    "message": s.message,
                    "entity_type": s.entity_type,
                    "entity_id": str(s.entity_id),
                }
                for s in digest.resolved
            ],
        },
    }


def sign_webhook(body: bytes, secret: str, timestamp: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def webhook_request(note: Notification, url: str, signing_secret: str | None) -> OutboundRequest:
    body = _json(webhook_payload(note))
    headers = {"Content-Type": "application/json", "X-Resurgam-Event": "test" if note.test else "alarms"}
    if signing_secret:
        timestamp = str(int(note.sent_at.timestamp()))
        headers["X-Resurgam-Timestamp"] = timestamp
        headers["X-Resurgam-Signature"] = sign_webhook(body, signing_secret, timestamp)
    return OutboundRequest(url, headers, body)


# --- Microsoft Teams (Workflows webhook, Adaptive Card) ---------------------

_TEAMS_COLORS = {"critical": "Attention", "warning": "Warning", "resolved": "Good"}


def _teams_card(note: Notification, cap: int) -> dict:
    body: list[dict] = [
        {
            "type": "TextBlock",
            "text": note.title,
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
            "color": _TEAMS_COLORS.get(note.level, "Default"),
        },
        {"type": "TextBlock", "text": note.intro(), "wrap": True, "isSubtle": True},
    ]
    for title, items in note.sections():
        shown, more = _capped(items, cap)
        body.append({"type": "TextBlock", "text": title, "weight": "Bolder", "wrap": True, "spacing": "Medium"})
        if not items:
            body.append({"type": "TextBlock", "text": "(none)", "isSubtle": True, "wrap": True})
        for severity, message in shown:
            body.append(
                {
                    "type": "ColumnSet",
                    "spacing": "Small",
                    "columns": [
                        {
                            "type": "Column",
                            "width": "auto",
                            "items": [
                                {
                                    "type": "TextBlock",
                                    "text": severity.upper(),
                                    "weight": "Bolder",
                                    "color": _TEAMS_COLORS.get(severity, "Default"),
                                }
                            ],
                        },
                        {
                            "type": "Column",
                            "width": "stretch",
                            "items": [{"type": "TextBlock", "text": _clip(message), "wrap": True}],
                        },
                    ],
                }
            )
        if more:
            body.append({"type": "TextBlock", "text": f"… and {more} more", "isSubtle": True, "wrap": True})
    card: dict = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.2",
        "body": body,
    }
    if note.dashboard_url:
        card["actions"] = [{"type": "Action.OpenUrl", "title": "Open dashboard", "url": note.dashboard_url}]
    return {
        "type": "message",
        "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}
        ],
    }


def teams_request(note: Notification, url: str) -> OutboundRequest:
    # Teams rejects anything over 28 KB: list fewer alarms until it fits.
    for cap in (MAX_ITEMS_PER_SECTION, 10, 5, 0):
        body = _json(_teams_card(note, cap))
        if len(body) <= TEAMS_MAX_BYTES:
            break
    return OutboundRequest(url, {"Content-Type": "application/json"}, body)


# --- Slack (incoming webhook, Block Kit) ------------------------------------

_SLACK_ICONS = {"critical": ":red_circle:", "warning": ":large_orange_circle:", "resolved": ":white_check_mark:"}


def _slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_request(note: Notification, url: str) -> OutboundRequest:
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": _clip(note.title, 150), "emoji": True}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": _slack_escape(note.intro())}]},
    ]
    for title, items in note.sections():
        shown, more = _capped(items, MAX_ITEMS_PER_SECTION)
        lines = [f"*{_slack_escape(title)}*"]
        if not items:
            lines.append("_(none)_")
        for severity, message in shown:
            icon = _SLACK_ICONS.get(severity, "")
            lines.append(f"{icon} *{severity.upper()}* {_slack_escape(_clip(message))}".strip())
        if more:
            lines.append(f"_… and {more} more_")
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": _clip("\n".join(lines), SLACK_SECTION_CHARS)}}
        )
    if note.dashboard_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Open dashboard"},
                        "url": note.dashboard_url,
                    }
                ],
            }
        )
    payload = {"text": note.title, "blocks": blocks}
    return OutboundRequest(url, {"Content-Type": "application/json"}, _json(payload))


# --- ntfy ---------------------------------------------------------------------

_NTFY_PRIORITY = {"critical": 5, "warning": 4, "reminder": 3, "test": 3, "resolved": 2}
_NTFY_TAGS = {
    "critical": ["rotating_light"],
    "warning": ["warning"],
    "reminder": ["hourglass"],
    "resolved": ["white_check_mark"],
    "test": ["test_tube"],
}


def ntfy_request(note: Notification, server_url: str, topic: str, token: str | None) -> OutboundRequest:
    message = "\n".join(_plain_lines(note, MAX_ITEMS_PER_SECTION, markdown=False)).strip()
    encoded = message.encode("utf-8")
    if len(encoded) > NTFY_MAX_BYTES:
        message = encoded[:NTFY_MAX_BYTES].decode("utf-8", errors="ignore").rstrip() + "\n… (more in the dashboard)"
    payload: dict = {
        "topic": topic,
        "title": note.title,
        "message": message,
        "priority": _NTFY_PRIORITY[note.level],
        "tags": _NTFY_TAGS[note.level],
    }
    if note.dashboard_url:
        payload["click"] = note.dashboard_url
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return OutboundRequest(server_url.rstrip("/") + "/", headers, _json(payload))


# --- Gotify -------------------------------------------------------------------

_GOTIFY_PRIORITY = {"critical": 8, "warning": 5, "reminder": 4, "test": 4, "resolved": 2}


def gotify_request(note: Notification, server_url: str, token: str) -> OutboundRequest:
    payload: dict = {
        "title": note.title,
        "message": "\n".join(_plain_lines(note, MAX_ITEMS_PER_SECTION, markdown=True)).strip(),
        "priority": _GOTIFY_PRIORITY[note.level],
        "extras": {"client::display": {"contentType": "text/markdown"}},
    }
    if note.dashboard_url:
        payload["extras"]["client::notification"] = {"click": {"url": note.dashboard_url}}
    headers = {"Content-Type": "application/json", "X-Gotify-Key": token}
    return OutboundRequest(server_url.rstrip("/") + "/message", headers, _json(payload))
