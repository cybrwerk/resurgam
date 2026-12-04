# 0037 — API token expiry and the PVE 9.3 token policy

Status: Accepted (2026-12-03, approved by the user). Changes the credentials-mode token creation
(`connectivity/token_provisioning.py`) and adds expiry tracking for the API tokens of PVE clusters and
PBS instances.

## Context

PVE 9.3 adds a datacenter **token policy** (`datacenter.cfg` `token-policy`, read on a 9.3.1 node in
`PVE::DataCenterConfig` and `PVE::AccessControl::assert_token_policy`):

| Option | Effect |
|---|---|
| `require-expiry` | New tokens, and changes to a token's expiry, need an expiration date. |
| `max-lifetime` (seconds) | An expiry later than now + this is refused. Implies `require-expiry`. |
| `disallow-expiry-extension` | An existing token's expiry may not move later or be removed. |
| `default-to-max-lifetime` | A token created without expiry gets the maximum instead of being refused. |
| `allow-extension-on-regenerate` | Extending is allowed when the secret is regenerated in the same request. |
| `require-privilege-separation` | Tokens without privilege separation are refused. |

The policy is checked only when a token is created or its expiry/privilege separation changes; existing
tokens keep working (verified live). `GET /cluster/options` returns `token-policy` to every user, also
without `Sys.Audit`.

RESURGAM's credentials mode created PVE tokens with `expire=0` and `privsep=1`. Under `require-expiry`
or `max-lifetime` (without `default-to-max-lifetime`) PVE refused that: "the datacenter token policy
requires an expiration date". Tokens that expire also need to be noticed before they stop working.

Two PVE facts shape the design (both verified live on 9.3.1):

- A privilege-separated token cannot read its own token entry (`GET /access/users/{user}/token/{id}`
  answers 403: the `self` check compares the token ID, not its user). Nor can an API token create
  tokens. So RESURGAM cannot ask the server when its token expires.
- An expired token gets a plain HTTP 401; the reason ("token ... access expired") is only in PVE's log.

## Decision

1. **Read the policy, create a compliant token.** Before creating a PVE token, read
   `GET /cluster/options` → `token-policy` (an object; values may come as strings). The expiry is:
   - the operator's `token_lifetime_days` if given; refused with `token_lifetime_too_long` (422) before
     anything is created if it exceeds `max-lifetime`;
   - otherwise `max-lifetime` minus a margin (an hour, at most a tenth of the lifetime), because PVE
     compares with its own clock;
   - otherwise, if only `require-expiry` is set, 365 days;
   - otherwise no expiry (as before).

   `privsep=1` already meets `require-privilege-separation`. A refusal that mentions the token policy
   becomes `token_policy_refused` with PVE's own text. PBS has no such policy; `expire` is sent there
   only when the operator chose a lifetime. If the policy cannot be read (PVE before 9.3), RESURGAM
   creates the token as before and PVE still enforces whatever applies.

2. **Store the expiry.** `pve_clusters.api_token_expires_at` and `pbs_instances.api_token_expires_at`
   (migration 0080), null = never or unknown. Set from the created token in credentials mode, or from
   `token_expires_at` for a token entered by hand. A hand-made token replaced without a date clears it
   (unknown), and so does a rotation under Administration → Credentials without `expires_at`.

3. **Warn.** Alarms `api_token_expiring_warning` (≤ 30 days), `api_token_expiring_critical` (≤ 7 days) and
   `api_token_expired`, platform admins only, disabled connections skipped. The alert mailer sends them
   like every other alarm. Zabbix: `GET /zabbix/api-tokens` with three items and triggers (template
   revision 0.3-7). The connection check turns a 401 after the stored date into
   "token_expired: the API token expired on …".

4. **Renew.** "Renew token" is credentials mode with a dated token name (`resurgam-YYYYMMDD`) and
   `delete_replaced_token`: after the new token is created and granted its role, RESURGAM deletes the
   token it replaces, only if that belongs to the same user and has another name; a failed delete is
   recorded in the audit entry, not an error. Under `disallow-expiry-extension` a new token is the way PVE
   allows; RESURGAM never extends an existing token.

5. **Auto-extend (opt-in per PVE cluster, decided by the user 2026-12-03 over reminders only).** PVE 9.3
   lets a token change its own `expire` -- as long as it stays privilege-separated and does not regenerate
   its secret -- when it has `User.Modify` on a group its user belongs to (`update_token_info`:
   `['userid-group', ['User.Modify']]`; regenerating or `privsep=0` additionally need `Permissions.Modify`
   on `/`). The same right lets it read its own entry, so RESURGAM then knows the real expiry.
   - Setup, shown with the exact `pveum` commands: RESURGAM's service user in a group of its own
     (`resurgam`, `--append 1` keeps its other groups), a role `RESURGAM-TokenSelf` with only
     `User.Modify`, granted on `/access/groups/resurgam` to the user and the token. `User.Modify` on the
     group lets the token change every user in it, so `root@pam` is refused and the group must hold only
     the service user.
   - `POST /pve-clusters/{id}/token-auto-extend/check` reads the token's entry and the policy and says
     what is missing; `PUT .../token-auto-extend` switches it on only when ready (else
     `token_auto_extend_not_ready` with the commands) and runs a first check at once.
   - The heartbeat checks at most every 12 hours and extends once less than a third of the target
     lifetime is left: the policy's `max-lifetime` minus the clock margin, else 365 days. Only `expire` is
     sent. Every extension is audited (`pve_cluster_token_extended`). A failure -- above all
     `disallow-expiry-extension`, which exists to stop exactly this -- is stored on the cluster and
     raises `api_token_auto_extend_failed`; the expiry alarms and "Renew token" remain.
   - Not done: regenerating the secret or creating tokens automatically (both need admin rights on PVE),
     and storing an admin password. PBS has no token policy; no auto-extend there.

## Consequences

- Onboarding works on PVE 9.3 clusters with a token policy, without asking the operator to relax it.
- The expiry of a hand-made token is only as good as what the operator enters; the list shows "Never
  (or not known)" otherwise.
- Renewal needs an account that may create tokens (the same as the first setup); RESURGAM never stores
  that password.
- Live-verified 2026-12-03 on PVE 9.3.1 with a temporary `max-lifetime=2592000` policy (removed afterwards,
  `datacenter.cfg` byte-identical to before): PVE refuses `expire=0`, 31 days and `privsep=0` with the
  texts above and accepts 30 days minus one hour; a privilege-separated token without any ACL reads the
  policy; the same token gets 403 on its own token entry; a token created with a 45-second lifetime
  passes the connection check before and is reported as `token_expired` after. The complete
  credentials-mode flow with a password login was not run live; its PVE side is covered by the checks
  above, the code by unit tests.
- Auto-extend (§5) live-verified 2026-12-03 on PVE 9.3.1 with a throwaway service user in its own group, a
  role with only `User.Modify` on that group and a privilege-separated token with one day left, under
  `max-lifetime=2592000`: the check read the token's real expiry and reported ready; the extension moved it
  to 30 days minus one hour (PVE showed the same date); a second run changed nothing. With
  `disallow-expiry-extension` the check reported it and did nothing; a direct attempt confirmed PVE's
  refusal ("does not allow extending the expiration date of an existing token"). Without the group ACL the
  token got 403 on its own entry and the check pointed to the setup commands. All test objects and the
  policy were removed afterwards (`datacenter.cfg` byte-identical).
