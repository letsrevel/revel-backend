# Outbound Webhooks

The `webhooks` app sends platform events to external destinations: Discord, Pushover, Slack and generic signed webhooks (an HTTPS endpoint of the organization).
It is separate from `notifications`, which sends messages to users. The operator scope (the platform pings
and the operator summary, managed in Django admin) is live. The organization destinations API is live
(#1682, see [Organization scope](#organization-scope)). The organization events, the organization summary and
the attendee-name opt-in (#1683) are behind the flag `WEBHOOKS_ORG_ENABLED`, which is off by default.

## Models

| Model | Purpose |
|---|---|
| `Destination` | A Discord webhook, a Slack incoming webhook, a Pushover user or a generic signed HTTPS endpoint. `scope` is `operator` (no organization) or `organization` (an organization is required). A check constraint enforces this pair. The credentials are in an encrypted field (`credentials`, a JSON string). `target_hint` holds the host and the last 4 characters for display. The history table does not store the credentials. |
| `OutboundEvent` | The outbox. One row per event. `dedup_key` is unique. `fanned_out_at` is set when the deliveries exist. |
| `Delivery` | One event for one destination (unique pair). It holds the status, the attempt count, `next_attempt_at`, the last HTTP status, the error class and the duration. |

## Flow

1. A service calls `webhooks.service.emit.emit(type, organization, payload, dedup_key)`. The row is written in the caller's transaction. A duplicate `dedup_key` does nothing and does not break the transaction. Inside `events.suppression.suppress_outbound_events()` nothing is written.
2. After the commit, `webhooks.fan_out` creates one delivery for each enabled destination that subscribes to the type and is in scope. A destination created after the fan-out does not get the event. A worker that does not know the type (an old worker during a rolling deploy) leaves the event for the relay, and the relay picks up only the types its own release knows. A drain that does not know the type gives the delivery back without counting an attempt and tries again a minute later. A delivery of a known type that cannot render fails alone; the rest of its batch is still sent.
3. `webhooks.drain` sends the due deliveries of one destination.
4. `webhooks.relay` runs every minute. It fans out events that were not fanned out after 120 s (a lost post-commit dispatch). It starts a drain for each enabled, unpaused destination with due deliveries. The relay is the only retry scheduler: no Celery countdowns are used (`ACKS_LATE` with Redis would run a long countdown twice).
5. `webhooks.retention` runs at 03:30 (Europe/Vienna). It deletes events older than `WEBHOOK_DELIVERY_RETENTION_DAYS` (at least 8 days), and their deliveries.

Tasks take IDs only and return counts only, because `CELERY_RESULT_EXTENDED` stores the arguments and the results.

## Drain

- **Lock.** A cache lock per destination, with a random token, lets one drain run at a time. Its TTL (310 s) is longer than the Celery hard time limit (300 s). The release deletes the lock only if the token is still ours.
- **Claim.** Each batch is claimed in a short transaction with `select_for_update(skip_locked=True)`. The claim sets `status=sending`, adds one attempt and sets `next_attempt_at` to the end of a 360 s lease. The HTTP requests run after the commit, outside any transaction. A row whose lease ran out is claimed again. A row whose lease ran out after its last allowed attempt is failed (`lease_expired`).
- **Re-check before each request.** Just before a request goes out, the drain reads its claimed rows again (one query, no lock). It sends only if every row is still `sending` and the destination is still enabled. If none is left, the drain stops, and a claimed row of a disabled destination is marked `skipped`. If only some are left, they go back to `pending` without a counted attempt, and the next claim builds a new request. A disable that commits after this read can still race one request (#1746).
- **At-least-once.** A crash between a 2xx and the result write sends the message again after the lease, unless that was the last allowed attempt: then the row is failed (`lease_expired`). A rare duplicate chat message is accepted.
- **Bounds.** A drain runs at most 5 batches or 60 s. If due rows remain, it starts a new drain.
- **Coalescing.** Discord sends up to 10 embeds per request and at most 6000 characters; an embed that does not fit with the others starts a new request (only an embed too large on its own is shortened). Pushover sends one message for the whole batch, except a `standalone` item (`operator.summary`): it always goes in a message of its own, so the summary text is kept.
- **Rate limits.** At most 30 requests per minute and 1000 per day per destination. When a limit is reached, the destination gets `paused_until`. The relay skips a paused destination.

## Outcomes

| Response | Result |
|---|---|
| 2xx | Succeeded. The failure counters of the destination are reset. |
| Timeout, network error, host that does not resolve, 5xx | Retried after 30 s, 2 min, 10 min, 1 h and 6 h, then failed. A generic destination has its own schedule (see [Generic signed webhooks](#generic-signed-webhooks)). |
| 429 | The destination is paused for `retry_after` (Pushover: `Retry-After`, else `X-Limit-App-Reset`). The pause is 1 s to 6 h. Without a value, the pause starts at 60 s and doubles for each 429 in a row, up to 6 h. A success resets it. The attempt is not counted, and it is not a failure. A delivery that is 24 hours old or older fails on a 429 instead (#1717). |
| Other 4xx, refused target, redirect | Failed. A batch that gets a 400 or 413 is sent again one delivery at a time. |
| Gone (Discord 401/404, Slack 403/404/410, Pushover invalid token or user) | The destination is disabled at once. Its open deliveries are skipped. |

A destination is also disabled after 15 consecutive failed requests that span more than 24 hours.

## Providers

All requests go through `common.safe_http.safe_request` with a fixed set of headers.

- **Discord:** the host must be `discord.com` or `discordapp.com` (or their `ptb.` and `canary.` variants). The path must be `/api[/vN]/webhooks/<id>/<token>`. Mentions are disabled. A thread id is optional.
- **Slack:** the URL must be `https://hooks.slack.com/services/<id>/<id>/<token>`, with no port, user information, query or fragment. One request is sent for each event. The body has Block Kit blocks (header, sections, an optional "Open" link) and a plain-text `text` fallback. `&`, `<` and `>` are escaped, so `<!channel>` and `<@U123>` do nothing. Sections set `verbatim`, so a bare `@here` or `@channel` is not turned into a mention. A 429 answer uses `Retry-After`. The target hint is `hooks.slack.com …<last 4 of the token>`.
- **Generic:** a signed JSON POST to an HTTPS URL of the organization. See [Generic signed webhooks](#generic-signed-webhooks).
- **Pushover:** the destination brings its own app token and user or group key. The priority is -2 to 1. `validate_pushover_credentials()` checks them with Pushover.

`WEBHOOKS_ALLOW_PRIVATE_TARGETS` lets operator destinations reach private addresses (local development). It never applies to organization destinations or to the generic provider.

User-supplied text (organization, event, tier and attendee names) is escaped for each chat format before it goes into a message. Discord gets a backslash before each Markdown character. Slack gets a zero-width space after `*`, `_`, `~` and `` ` `` (mrkdwn has no escape), and the provider escapes `&`, `<` and `>`. Pushover messages are plain text and are not changed.

## Secrets

Credentials never go into task arguments, logs, history rows or error fields. The `httpx` and `httpcore` loggers are set to `WARNING`, because their INFO request lines contain the full URL.

## Operator scope

The platform operator manages operator destinations in Django admin (**Webhook Destinations**). Access needs the
Django model permissions on `webhooks.Destination`; `is_staff` alone is not enough.

### Events

| Type | Sent when | PII fields | Pushover | Discord |
|---|---|---|---|---|
| `user.registered` | A registered user is created, or a guest becomes a registered user | `email`, `referrer_email` | "New User": email, referrer, user count | User count only |
| `user.guest_created` | A guest user is created (guest RSVP or checkout) | `email`, `referrer_email` | "New Guest User": email, referrer, user count | No email |
| `organization.created` | An organization is created | `owner_email` | "New Organization": name, owner, count | Name, owner email (when kept), count |
| `referral.application_submitted` | Someone applies to the referral program | `email`, `note` | Email, code, note (500 characters) | Code only |
| `organization.first_event_published` | An organization's first event moves to open (published), once per organization | none | "First event published": organization, event | The same text |
| `organization.stripe_connected` | An organization's Stripe account becomes able to take payments | none | "Stripe connected": organization, first time or again | The same text |
| `organization.stripe_disconnected` | An organization's Stripe account stops being able to take payments | none | "Stripe disconnected": organization | The same text |
| `platform.fee_collected` | A checkout session or a membership invoice is paid with a platform fee above zero | none | "Fee collected": the sum per currency, organization, source | The same text |
| `operator.summary` | By cadence (see below), not by subscription | none | The recap text | The recap as an embed |

The events are emitted where the old pings were dispatched: `RevelUser` `post_save`, the `guest_converted`
signal, `Organization` `post_save`, and `referral_application_service`. The dedup key is `<type>:<id>`.
The counts are taken when the event is emitted.

The #1681 events:

- `organization.first_event_published`: `Event` `pre_save`/`post_save`, also under `suppress_event_notifications`.
  It is sent only when the `OrganizationMilestone` row (`first_event_published`) is new. Migration `events` 0163
  gave this milestone to every organization that already had an event that is not a draft.
- `organization.stripe_connected` / `stripe_disconnected`: every write of the Stripe status goes through
  `common.service.stripe_connect_service.apply_stripe_status`. For an organization it locks the row, compares the
  old and new `is_stripe_connected` under the lock, and calls the listener that `events` registers in
  `AppConfig.ready`. `first` is true when the `stripe_connected` milestone is new (migration 0163 gave it to the
  organizations that were connected at upgrade time, except one bound to the platform account, and the post-deploy task `backfill-organization-milestones-1681`
  covers the rolling deploy). `account.updated` fetches the account from Stripe and does not use the payload flags,
  so a replayed or late delivery gives the right result. Two fetches that overlap in time can still apply in the
  wrong order (see the `ponytail:` note in `sync_account_status`); the next sync corrects the state. The admin
  actions that bind and unbind the platform account, and a sync of an organization bound to it, are silent; **Clear stale Stripe Connect account** sends
  `stripe_disconnected`, except for an organization bound to the platform account. User accounts
  (referral payouts) send nothing. Dedup key: `<type>:<organization id>:<Stripe event id or a random value>`.
- `platform.fee_collected`: `handle_checkout_session_completed` (one event per session, the sum of `platform_fee`
  per currency of the payments that the call marked as paid, late payments included because a fee is never
  refunded; dedup key `fee:session:<id>`) and `record_stripe_payment_from_invoice` (one event per paid invoice;
  `fee:invoice:<id>`). A checkout session on the platform's own Stripe account (the Stripe event has no
  `account`) sends no event: it carries no application fee. The session's account decides, not the organization's
  binding at webhook time. A failed fee notification is logged (`platform_fee_collected_emit_failed`) and
  does not roll back the payment: the emit runs in its own savepoint. Migration `webhooks` 0004 subscribes the existing operator destinations to it.

`include_pii` removes the PII fields from the payload before rendering. The Discord renderers of `user.*` and
`referral.*` never show an email, even when the destination keeps PII. On account deletion,
`webhooks.service.erasure.redact_user_payloads` removes the PII fields of every event that names the user
(by `user_id`, `referrer_id` or `owner_id`, or by an email field that equals one of the user's current or
earlier emails, or the email of one of the user's referral applications, linked, or unlinked with a mailbox that the user proved). Deliveries store no rendered text.

### Summaries

`webhooks.dispatch_due_summaries` runs at minute 1 of every hour. For each enabled operator destination with
`summary_cadence` `daily` or `weekly`, it finds the latest scheduled time: `summary_hour` in the destination's
`timezone`, every day or every Monday. The period is the previous local day, or the previous Monday-to-Monday
week. The report is `events.service.admin_recap_service` (counts of users, organizations, events, tickets,
RSVPs, payments and platform fees). The ticket and membership payments follow the revenue report, also for the
[sales of deleted accounts](billing-and-vat.md#sales-of-deleted-accounts).

- **Once per period.** The event's dedup key is `summary:<destination id>:<cadence>:<period start>`. A second run, or a
  task that runs twice, finds the key and sends nothing.
- **No backfill.** A period whose scheduled time is before the destination was created is not sent. A late
  run (for example after downtime) still sends the latest period.
- **Empty periods.** An empty report is skipped unless `send_empty_summary` is on.
- Organization summaries: see [Organization summary](#organization-summary).

### Admin

- Credentials are write-only. The form never shows them. Leave a credential field empty to keep the stored value.
  A new or changed value is validated (Pushover: also online, with `users/validate.json`).
- **Send test** sends `test.ping` at once and shows success or the error class. It creates no delivery and does
  not count as a failure.
- **Disable** marks the open deliveries of the destination `skipped`; they are not sent after a later enable.
  **Enable** resets `consecutive_failures`, `first_failure_at` and `paused_until`. Changing `enabled` in the form
  does the same. An edit saves only the changed fields, so it does not revert counters or credentials that the
  engine or another request wrote meanwhile.
- Organization destinations are visible to superusers only. Every field is read-only. A superuser
  can disable them, and the organization cannot enable them again. The superuser can enable only
  the ones a superuser disabled, and cannot send a test to them. If the organization changed owner while
  the admin lock was on, lifting the lock does not enable the destination: it waits for the new owner's
  review (`owner_review_required`), and the owner gets a notice (#1747). The enable toggle of the change form
  (operator destinations) uses the same locked service as the actions (#1734).

### Upgrade import (`webhooks/0003`)

The migration reads the old environment values and `SiteSettings` flags once, at migrate time. The settings
were removed in #1685, so the migration reads `DISCORD_ADMIN_WEBHOOK_URL`, `PUSHOVER_APP_TOKEN` and
`PUSHOVER_USER_KEY` from the environment when no setting exists. Migration `common/0028` removes the flags
from the model after `webhooks/0003` has read them. It keeps the columns, with a database default, so a rollback
still works. Migration `common/0029` (phase 2, #1705) drops the columns from `common_sitesettings` and
`common_historicalsitesettings`. Rollback to 3.7.x is image-only. Rollback to 3.6.x needs a database restore.

| Old setting | Destination |
|---|---|
| `DISCORD_ADMIN_WEBHOOK_URL` | "Admin Discord (imported)": `user.registered` if `notify_user_joined`, `organization.created` if `notify_organization_created` |
| `PUSHOVER_APP_TOKEN` + `PUSHOVER_USER_KEY` | "Admin Pushover (imported)": the same plus `user.guest_created` if `notify_guest_user_joined`, and `referral.application_submitted` (it had no flag) |

Both get a daily summary at 09:00 Europe/Vienna with `send_empty_summary` and `include_pii` on, so the
messages stay the same. A provider is skipped when an operator destination of that provider already exists, so
the migration can run twice. A value that fails validation is skipped; the migration output names the provider,
never the value. Check the admin after the upgrade. The migration also replaces the `events/0143` recap beat row
with `webhooks.dispatch_due_summaries`.

The old Celery task names of the admin pings and the recap were removed in #1685. A message that a
3.6.x release queued for one of these names is dropped.

### Delivery admin

**Webhook Deliveries** in the admin sidebar lists every delivery of the webhooks engine. It is read-only: nobody
can add, change or delete a delivery there. It shows the event type, destination, status, attempts and the last
HTTP status. It never shows credentials or payloads. The old `integrations` delivery list is still available at
its URL.

## Organization scope

An organization manages its own destinations through `/api/organization-admin/{slug}/webhooks/...`
(`events/controllers/organization_admin/webhooks.py`).

- **Permission.** The `manage_webhooks` staff permission (default off, owners have it). The read endpoints need the permission too. The controller is session-only: OAuth apps cannot call it. The write endpoints also refuse an impersonated session.
- **Endpoints.**
  - `GET /event-types`: the types an organization can subscribe to (see [Organization events](#organization-events)).
  - `GET /attendee-names-terms`: `version` (the terms version to echo) and `available` (false until the attendee notice is live).
  - `GET`, `POST /destinations`; `GET`, `PATCH`, `DELETE /destinations/{id}`.
  - `POST /destinations/{id}/enable` and `/disable`. Enable clears the failure counters and the pause. An enable of a disabled destination also skips any open delivery left from before. Disable skips the open deliveries and sets the reason "disabled by the organization". A destination a Revel admin disabled cannot be enabled here: enable answers `400` with the code `disabled_by_operator`, and disable keeps the admin reason. PATCH answers `400` `disabled_by_operator` too. After an ownership transfer, only the current owner can enable a destination the transfer marked (`owner_review_required`): anyone else gets `403` `owner_review_required`. The admin lock is checked first: a marked destination that a Revel admin also locked answers `400` `disabled_by_operator` to everyone, the owner too, until the admin lifts the lock. Until the owner enables it, anyone else gets the same `403` for a test, a PATCH or a secret rotation; a disable keeps the reason, and a delete is allowed. After that enable, the usual staff rules apply again. The lock is per row: the organization can still delete the destination and create a new one with the same target. The operator's tool against a determined abuser is an organization-level suspension, not this lock.
  - `POST /destinations/{id}/test`: sends `test.ping` now with a total budget of 5 s. It returns `ok`, `error_class` and `status`. It writes no delivery and changes no counter. Limit: 10 per hour for each user (`WebhookTestSendThrottle`). A destination a Revel admin disabled gets no test (400 `disabled_by_operator`). After an ownership transfer only the owner can test it (403 `owner_review_required`).
  - `POST /destinations/{id}/rotate-secret`: generic destinations only (another provider gets `400 provider_mismatch`). Returns the new signing secret once (see [Generic signed webhooks](#generic-signed-webhooks)). Limit: 5 per hour for each user (`WebhookSecretRotateThrottle`). After an ownership transfer only the owner can rotate (403 `owner_review_required`). The owner gets a `webhook_destination_changed` notice with `action=secret_rotated`.
  - `GET /destinations/{id}/deliveries`: newest first, 20 for each page, filter `?status=`.
- **Credentials.** Write-only. No response has a credentials field; `DestinationSchema` shows `target_hint`. The create body has `credentials.provider` (`discord`, `slack`, `pushover` or `generic`) and the fields of that provider. A PATCH merges the fields you send over the stored ones. A PATCH with another provider is `provider_mismatch`. Pushover credentials are also checked online. In a PATCH, `null` or an absent field keeps the stored value, and an empty string `""` for the Discord `thread_id` removes it.
- **Limit.** At most `WEBHOOKS_MAX_DESTINATIONS_PER_ORG` destinations for each organization (`destination_limit_reached`).
- **Delivery log fields.** `id`, `event_type`, `status`, `attempts`, `last_status`, `error_class`, `duration_ms`, `created_at`, `next_attempt_at`. It holds no response body and no remote error text.
- **Summary fields.** The create and PATCH bodies accept `summary_cadence` (`off`, `daily`, `weekly`), `summary_hour` (0-23), `timezone` (an IANA name) and `send_empty_summary`. A new destination without `timezone` gets the timezone of the organization's city, else `TIME_ZONE`. In a PATCH, `"timezone": ""` resets it to that default; `null` or an absent field keeps it.
- **Errors.** A `400` body is `{"detail": ..., "code": ...}`. The codes: `invalid_credentials`, `invalid_event_types`, `destination_limit_reached`, `provider_mismatch`, `attendee_names_unavailable`, `attendee_names_terms_required`. `credentials_check_unavailable` is a `503` (the Pushover check could not reach Pushover). `disabled_by_operator` is a `400` too (enable, PATCH or test of a destination a Revel admin disabled). `owner_review_required` is a `403` (enable after an ownership transfer, by someone who is not the owner). `destination_changed` is a `409`: another update saved new credentials while this PATCH ran, so nothing is saved and the client reloads. The handlers are in `webhooks/exception_handlers.py`. While `WEBHOOKS_GENERIC_ENABLED` is off, every route for a generic destination answers `404`, and the services refuse it too (update, rotate, enable, test).
- **Owner notifications.** `webhook_destination_changed` goes to the organization owner when a destination is created (`action=created`), when its target changes (`action=target_changed`), or when the signing secret of a generic destination is replaced (`action=secret_rotated`). `webhook_destination_disabled` goes to the owner when the engine disables a destination of an organization (reason code `gone` or `failing`). A disable by a Revel admin (the admin action) also notifies the owner, once, with the reason code `other`. A disable by the organization sends nothing. An ownership change disables every enabled destination of the organization (reason code `ownership_transfer`) and tells the new owner, once for each destination, to review and enable it again. A destination that was already disabled keeps its reason (an admin lock, `gone`, `failing`) and gets no notice. Every destination of the organization gets `owner_review_required = true` (in the API response); only the owner can enable these destinations, and the enable clears the marker. A Revel admin who disables a destination under review sends no notice; see [Ownership transfer](ownership-transfer.md). A hidden generic destination is disabled without a notice. The notifications carry `target_hint` and never the credentials. Both types are transactional and the owner can opt out of them. The dispatch runs after commit. A failed dispatch is logged and does not fail the change. See [Notifications](notifications.md).
- **Admin.** A superuser sees organization destinations read-only in Django admin and can disable them.
- **Deploy.** The `webhooks.*` tasks run on `WEBHOOKS_QUEUE`. In production, the `celery_webhooks` worker must run before organizations create destinations.

### Feature flag (`WEBHOOKS_ORG_ENABLED`)

The flag is off by default. While it is off:

- Every route of the organization webhooks controller answers `404` with the code `org_webhooks_disabled`
  (`webhooks.permissions.OrgWebhooksEnabled`). An anonymous caller still gets `401`.
- `GET /api/version` returns `features.org_webhooks: false`, so the frontend hides the page.
- The `org_events.emit_*` helpers return before any query. No outbound event is written.
- The fan-out skips organization destinations, also for an event that is already in the outbox.
- `dispatch_due_summaries` selects operator destinations only.
- Existing organization destinations stay as they are and send nothing. When the flag goes on, they send again.

The operator scope does not use the flag.

### Generic signed webhooks

The `generic` provider sends each event as a signed JSON `POST` to an HTTPS URL of the organization. The signing follows
the [Standard Webhooks](https://www.standardwebhooks.com/) specification, so its libraries can verify the requests.

**Feature flag.** `WEBHOOKS_GENERIC_ENABLED` is off by default. While it is off, a create with the provider `generic`
answers `404`, and every per-destination route answers `404` for a generic destination (the list hides them). The fan-out
skips generic destinations, the drain sends nothing to them, and a test send is refused (`ProviderDisabled`).

**URL rules.** `https` only, port 443, no user information, no fragment, no whitespace, at most 2048 characters. A query
string is allowed. The host must resolve to public addresses only. The rules are checked when the URL is saved and again
before each request. `WEBHOOKS_ALLOW_PRIVATE_TARGETS` never applies. There are no custom headers. The target hint is the host.

**Secret.** Revel makes the secret: `whsec_` and the standard base64 (with padding) of 32 random bytes. The HMAC key is
the decoded bytes after the prefix. The secret is in the encrypted credentials and never in a log, a task argument,
a history row, Django admin or an error. The API returns it twice only: in the create response (`secret`) and in the
`rotate-secret` response. Both responses have `Cache-Control: no-store`. The secret cannot be set or read in any other way.

**Request.** One event for each request. The body is the [envelope](#events) as compact JSON. The headers:

| Header | Value |
|---|---|
| `Content-Type` | `application/json` |
| `User-Agent` | `Revel-Webhooks/1` |
| `webhook-id` | `msg_<delivery id>`. One for each event and destination. It stays the same in every retry. |
| `webhook-timestamp` | The time of this attempt, in Unix seconds. The event time is `created_at` in the envelope. |
| `webhook-signature` | `v1,<base64 HMAC-SHA256>`, or two signatures separated by a space during a rotation. |

The signature is the HMAC-SHA256 of `{webhook-id}.{webhook-timestamp}.{body}` with the key, encoded with standard base64.
The body is the exact bytes that Revel sends.

**Verify a request** (Python):

```python
import base64
import hashlib
import hmac
import time


def verify(secret: str, headers: dict[str, str], body: bytes, tolerance: int = 300) -> bool:
    msg_id = headers["webhook-id"]
    timestamp = headers["webhook-timestamp"]
    if abs(time.time() - int(timestamp)) > tolerance:
        return False
    key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    signed = f"{msg_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    for candidate in headers["webhook-signature"].split(" "):
        version, _, signature = candidate.partition(",")
        if version == "v1" and hmac.compare_digest(signature, expected):
            return True
    return False
```

Use the raw request body, not a parsed and serialised copy.

- **Replay.** Refuse a timestamp more than 5 minutes away from your clock.
- **Duplicates.** Delivery is at-least-once. The retry schedule spans about 22 hours of failed attempts, but a `429`
  pause does not use an attempt, so a delivery can arrive later than that. A delivery that is 24 hours old or older
  fails on its next `429`, but a pause that started before can still end later. Keep each `webhook-id` that you handled for
  the delivery retention period (at least 8 days; `WEBHOOK_DELIVERY_RETENTION_DAYS`, default 30), and ignore a request with a known
  id. The 5-minute tolerance alone does not stop duplicates, because each retry has a new timestamp.

**Rotation.** `POST /destinations/{id}/rotate-secret` makes a new secret and returns it once. The new secret signs at once.
The previous secret stays valid for 24 hours: during that time each request has two signatures (new first). A second
rotation inside the 24 hours drops the oldest secret at once. The 24 hours cover only what Revel sends. If a secret
leaked, rotate and stop accepting the old secret on your side at once.

**Retries.** Up to 8 attempts: retries after 30 s, 2 min, 10 min, 1 h, 3 h, 6 h and 12 h (about 22 hours), then the
delivery fails. The 22 hours count only failed attempts. `429` pauses the destination (`Retry-After`, as for the other
providers), and the pause does not use an attempt. A delivery 24 hours old or older fails on a `429`. `410` disables the destination.
Every other status and every network error is retried. The auto-disable rule is the same as for the other providers.

**Delivery log.** Status code, duration and error class only. Revel never stores or shows the response body.

### Organization events

Each event is emitted by the service that makes the change, through `webhooks.service.org_events`. Each helper
builds the payload and calls `emit` in its own savepoint and logs an error (`org_event_emit_failed`). A failed
emit never rolls back the ticket, payment or RSVP write. Best-effort: a failed emit is logged and the event is lost; nothing re-emits it.

| Type | Sent when | Dedup key |
|---|---|---|
| `ticket.sold` | Tickets become active: free checkout, paid online checkout (`checkout.session.completed`), offline confirmation (`source` `offline`, or `at_the_door` for an at-the-door tier), a check-in that confirms a pending offline ticket, at-the-door checkout, box office (`source` `comp` or `box_office`). One event per event in the cart, with one line per tier. A group ticket counts as 1 in `quantity` and `lines[].quantity`. `places` is the number of people admitted (a group counts as its size, a single ticket as 1) (#1770). A pending offline or at-the-door reservation sends nothing. | `ticket.sold:<lowest ticket id of the cart>` |
| `ticket.cancelled` | A user cancels a ticket, or an organizer cancels one. `source` is `user` or `organizer`. A group ticket is cancelled once, from its lead. `group_size` is the number of people it admitted (#1770), and is null for a single ticket. Cancelling a pending reservation that was never paid sends nothing, because no `ticket.sold` was sent for it. The event-cancellation sweep sends nothing (the summary counts these tickets in `event_cancellations`). | `ticket.cancelled:<ticket id>` |
| `ticket.refunded` | A Stripe `Refund` row becomes succeeded (partial refunds too), or an organizer marks an offline payment as refunded. The event-cancellation sweep (refund rows with `source` `event_cancellation`) sends nothing. The summary counts these refunds. | `ticket.refunded:<refund id>`, `ticket.refunded:offline:<ticket id>` |
| `payment.disputed` | A Stripe dispute is opened, escalated from an inquiry to a full dispute (`phase` `escalated`), or closed. It never has a name, and `event` is `null`. | `payment.disputed:<Stripe dispute id>:<opened, escalated or closed>` |
| `series_pass.sold` | A series pass becomes active (free, online or offline). It never has a name. | `series_pass.sold:<held pass id>` |
| `rsvp.updated` | The status of an RSVP changes (by the attendee or by staff), or staff deletes an RSVP. A note-only change sends nothing. | `rsvp.updated:<rsvp id>:<status>:<updated_at in µs>`, `rsvp.updated:<rsvp id>:deleted` |
| `membership.request_created` | Someone asks to join the organization. It never has a name. | `membership.request_created:<request id>` |
| `contact_message.received` | A contact message arrives. The sender, the subject and the body are never sent: the message links to the organization admin. | `contact_message.received:<message id>` |

Series-pass tickets send no `ticket.*` event: the pass has its own event. Each key names one real change, so a
Stripe retry or a second call for the same change does nothing.

No payload holds an email address, a phone number, questionnaire answers, dietary data, a note, a subject or a
body. The payloads hold the event (`id`, `name`, `slug`), the tier or pass, the quantities, the amounts as
decimal strings with the currency, and `dashboard_url` (the organization admin page, on the platform origin).

### Attendee names

`attendee_name` is the only PII field of the organization types. Two more fields, `user_id` and `registered_at`,
are `internal_fields`: `build_envelope` removes them for every destination. They exist so that the name gate can
compare the registration time, and so that erasure can find the events of a user.

`series_pass.sold`, `membership.request_created` and `contact_message.received` carry none of the three fields. The
person never saw the attendee notice (it shows only on the event page). A destination that subscribes only to these
types does not make the notice show.

The API calls the destination's `include_pii` column `include_attendee_names`. A name goes to a destination only
when `webhooks.attendee_names.may_share_attendee_name` returns true. All of these must hold:

1. `WEBHOOKS_ORG_ENABLED` is on and `WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE` is set.
2. The destination has `include_attendee_names` and `attendee_names_enabled_at`, and its
   `attendee_names_terms_version` equals the current `WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION`.
3. The registration time is at or after the later of `attendee_names_enabled_at` and the notice date. Names of
   earlier registrations are never sent (no back-fill).
   When you turn `WEBHOOKS_ORG_ENABLED` back on, set `WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE` to the switch-on time.
   While the flag is off no organization shows the notice, and the code does not track that window.
4. The attendee has no `AttendeeNameObjection`.

The check runs when the message is rendered, so an objection or a switch-off also covers queued events.
A name that contains `@` is dropped when the event is emitted: an account name can be an email address.
The `guest_name` of a ticket is never sent: the buyer types it for a third party who never saw the notice and
cannot object. Only the name of the account holder is sent.

- **Opt-in.** To turn names on, the create or PATCH body sends `include_attendee_names: true` and
  `accept_attendee_names_terms_version` equal to `WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION`. Without the notice
  date the answer is `400` `attendee_names_unavailable`. With a wrong or missing version it is `400`
  `attendee_names_terms_required`. The opt-in stores `attendee_names_enabled_at`, `attendee_names_enabled_by` and
  `attendee_names_terms_version`. Turning names off clears `attendee_names_enabled_at`. The history table keeps
  the record.
- **Terms bump.** When an operator changes `WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION`, names stop for every
  organization at once (also for events already queued). They resume only after the organization sends a PATCH
  with `accept_attendee_names_terms_version` set to the new version. That PATCH stamps `attendee_names_enabled_at`
  and `attendee_names_enabled_by` again, so names of registrations made before it are not sent. A PATCH with an old
  version is `400` `attendee_names_terms_required`. The destination response has `attendee_names_terms_current`:
  when `include_attendee_names` is true and it is false, names are paused. The attendee notice
  (`attendee_names_shared`) is hidden while terms are not current.
- **Objection.** `GET` and `PUT /api/me/attendee-name-sharing` (`{"shared": bool}`, session only) read and set the
  user's objection (GDPR Art. 21). `shared: false` creates an `AttendeeNameObjection`. This endpoint does not
  depend on the flag.
- **Notice.** `EventDetailSchema.attendee_names_shared` is true when the flag is on, the notice date is set, and
  an enabled destination of the organization has names on (with the current terms version) and subscribes to a type that can carry a name. The
  frontend then shows the attendee notice.
- **Erasure.** `redact_user_payloads` removes the PII and the internal fields of the user's events.

### Organization summary

`organization.summary` is sent by cadence, like `operator.summary` (same schedule, same dedup key, same
empty-period rule). An organization cannot subscribe to it. It is a standalone item on Pushover.
`webhooks.service.org_summary.build_org_summary` counts, for the organization and the local period:
tickets sold in the period that are still valid when the summary is sent (`tickets_sold`; a group ticket counts once), the gross per
currency (succeeded ticket payments, also refunded ones), tickets cancelled with the event (`event_cancellations`, counted
separately), refunds and the refunded amount per currency, RSVPs by status, membership requests, questionnaire evaluations that wait for a review (at send
time), and the events of the next 7 days with their attendance and capacity. It holds counts and amounts
only: no name, no email, no user id. The money fields (`gross`, `refunded`) hold online ticket payments only; offline
amounts are not included. They follow the revenue report (`events.service.collected_money`): a payment counts while the
tier of its ticket is `ONLINE`, and the [sales of deleted accounts](billing-and-vat.md#sales-of-deleted-accounts) count
too. `tickets_sold` does not count the tickets of deleted accounts. A period with no ticket, gross, event-cancellation,
refund, RSVP or membership request activity is empty.

## Settings

| Variable | Default | Purpose |
|---|---|---|
| `WEBHOOKS_QUEUE` | `celery` | The Celery queue of every `webhooks.*` task. |
| `WEBHOOK_DELIVERY_RETENTION_DAYS` | `30` | The age at which events and deliveries are deleted. The minimum is 8 days, so a weekly summary is not sent twice. |
| `WEBHOOKS_MAX_DESTINATIONS_PER_ORG` | `10` | The destination limit for an organization (used by the organization API). |
| `WEBHOOKS_GENERIC_ENABLED` | `false` | Turns on the generic signed webhook provider for organizations. Keep `SILK_PROFILER` off wherever this is on: Silk stores request and response bodies, and the create and rotate responses carry the secret. |
| `WEBHOOKS_ALLOW_PRIVATE_TARGETS` | `false` | Lets operator destinations reach private addresses. |
| `WEBHOOKS_ORG_ENABLED` | `false` | Turns on the organization webhooks API, the organization events and the organization summaries. |
| `WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE` | empty | The ISO-8601 time (with a UTC offset) when the attendee notice went live. Empty: attendee names cannot be turned on and are never sent. |
| `WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION` | `2026-12` | The organizer terms version that the opt-in must echo. |

`reboot_check` counts the tasks on `WEBHOOKS_QUEUE` as well as on the default queue.
