# 0038 — Chat and webhook notification channels

Status: Accepted (2026-12-11, approved by the user; idea accepted 2026-11-12). Adds notification channels next
to the per-customer alert mailer (`alert_mailer.py`, 0.2.8).

## Context

Alarms (`inventory/alarms.py`) reach people by mail (per-customer alert mailer) and Zabbix. Most operators
also run a chat tool or a push service, and some alarms belong to no customer at all (guests no backup job
covers, Instant Recovery problems, unassigned datastores or groups) -- the mailer has no recipient for those, so
they only show on the Dashboard and in Zabbix.

A webhook differs from a mail address in one important way: **the appliance itself makes the HTTP request**.
Customer admins can already edit their own alarm-mail recipients. Letting them enter an arbitrary URL would let
a tenant make the appliance call addresses on the operator's management network (PVE/PBS APIs, the appliance's
own services) -- a server-side request forgery (SSRF) path across the tenant boundary.

## Decision

### Channels

`notification_channels`: one row per channel, kind `webhook`, `teams`, `slack`, `ntfy` or `gotify`.

- `customer_id` set: the channel receives that customer's alarms. Null: a **platform channel** that receives
  every alarm, including those without a customer. Platform channels are managed and seen by platform admins
  only (user decision 2026-12-11).
- Same knobs as the mailer: minimum severity, "send when resolved", reminder interval.
- The target -- Teams/Slack webhook URL (the URL is the credential), ntfy server + topic + optional token,
  Gotify server + application token, webhook URL + optional signing secret -- is one JSON value in the secrets
  provider (`SecretPurpose.NOTIFICATION_CHANNEL`, its own HKDF subkey, ADR 0005). The API never returns it;
  `target_display` keeps scheme, host and port for the UI. A partial update without `target` keeps the stored
  one.

### Delivery

One pass per collector-scheduler tick interval (5 min, right after the mailer, isolated the same way).
`alert_mailer.diff_alarms` -- the mailer's own diff, factored out -- compares the live alarms with
`notification_channel_alarm_states` (per channel, so a broken webhook never holds back the mail or another
channel). At most one message per channel and pass: new, escalated, reminder and optionally resolved alarms
as one digest, with the same title text as the mail subject (`digest_subject`). A failed delivery marks nothing
as delivered and backs off 15 minutes; the error is shown on the channel. Disabling a channel forgets what it
delivered. A test endpoint sends a real message marked as a test, optionally to unsaved target settings.

Formats follow each vendor's documentation (checked 2026-12-11):

| Kind | Request |
|---|---|
| Teams | Power Automate "Workflows" webhook: `{"type":"message","attachments":[{"contentType":"application/vnd.microsoft.card.adaptive","content":<Adaptive Card 1.2>}]}`, at most 28 KB (fewer alarms listed until it fits), no auth header. Office 365 connectors are retired and not supported. |
| Slack | Incoming webhook: `text` (fallback, required) + Block Kit `blocks`; success is `200 ok`. |
| ntfy | "Publish as JSON" to the server root: `topic`, `title`, `message` (≤ ~4 KB), `priority` 5/4/3/2 for critical/warning/reminder/resolved, `tags`, `click`; optional `Authorization: Bearer`. |
| Gotify | `POST <server>/message`, `X-Gotify-Key`, markdown via `client::display`, click URL via `client::notification`; priority 8/5/4/2. |
| Webhook | RESURGAM's own document (`schema_version` 1): scope, customer, level, title, text, counts and the full alarm objects per section. Optional HMAC-SHA256: `X-Resurgam-Timestamp` and `X-Resurgam-Signature: sha256=<hex>` over `<timestamp>.<raw body>`. |

Chat formats list at most 20 alarms per section and link to the dashboard (`FRONTEND_ORIGIN`); the webhook
document is always complete.

### Who may point the appliance where (`url_policy`)

User decision 2026-12-11: platform admins may use any URL; customer admins may manage their own customer's
channels, but only to public HTTPS hosts.

- The policy is stored per channel and **follows whoever set the target last**: a platform admin entering the
  target sets `any`, a customer admin sets `public_only`. Changing other fields keeps it.
- `public_only` is enforced where the connection is made, not on the URL text: a custom `httpcore` network
  backend resolves the host, refuses the connection if *any* resolved address is not globally routable
  (private, loopback, link-local incl. 169.254.169.254, CGNAT, ULA, multicast, IPv4-mapped forms), and connects
  to the checked address. TLS still verifies the certificate against the URL's host name. A DNS answer that
  changes between check and connect (rebinding) cannot slip through.
- Additionally, before storing: `https://` only, no credentials in the URL, no IP literals that are not public,
  no `localhost`/`.local`/`.internal` names.
- For every channel: redirects are never followed (a 3xx is reported as an error naming the location), proxy
  environment variables are ignored, 10 s timeout.

### Configuration export

Channels are exported without their targets (`target_set` flag, ADR 0024 rule "never secrets"). The import
creates them without a target and lists each under "to re-enter"; until then the channel reports "target
settings are missing" instead of sending.

## Consequences

- Alarms without a customer can finally reach someone outside the Dashboard -- through platform channels.
- Customer admins can wire their own chat tools without operator involvement, without gaining a way into the
  management network. A self-hosted ntfy/Gotify on a private address needs a platform admin.
- Self-signed certificates on a self-hosted target are not supported yet (TLS is always verified); a CA-signed
  certificate or plain `http://` on the internal network (platform admins only) works.
- No per-alarm-type routing yet (e.g. "only capacity alarms to this channel"); the severity filter is the only
  filter, same as the mailer.
