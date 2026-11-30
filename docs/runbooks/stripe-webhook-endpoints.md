# Stripe webhook endpoints

Steady-state reference for Revel's Stripe webhook setup. For the one-time
migration that established it, see
[stripe-hardening-rollout.md](stripe-hardening-rollout.md).

## Topology

Two Stripe webhook endpoints, both pointing at the same URL
(`https://<host>/api/stripe/webhook`), distinguished by Stripe's `connect`
flag. Stripe delivers an event to every endpoint subscribed to it; the two
endpoints never overlap because platform-account events and connected-account
events are disjoint by construction.

| Endpoint | `connect` | Subscribed events | Delivers |
|---|---|---|---|
| Platform ("Your account") | `false` | `PLATFORM_EVENTS` (below) | Events on `STRIPE_ACCOUNT` itself — i.e. the host-bound organization's sales and subscriptions |
| Connect ("Connected accounts") | `true` | `CONNECT_EVENTS` = `PLATFORM_EVENTS` + `account.updated` | Events on organizations' connected accounts (`event.account` is set) |

`PLATFORM_EVENTS` in `provision_stripe_webhooks.py` currently holds:

| Group | Event types |
|---|---|
| Checkout and payments | `checkout.session.completed`, `checkout.session.async_payment_succeeded` and `checkout.session.async_payment_failed` (delayed payment methods such as SEPA debit: a success confirms the purchase, a failure only logs, #1661), `checkout.session.expired` (abandoned membership checkouts free the pending row's cap slot), `payment_intent.canceled` |
| Refunds and disputes | `charge.refunded`, `charge.dispute.created`, `charge.dispute.updated`, `charge.dispute.closed`, `refund.failed` and `refund.updated` (they settle ticket and membership refunds: pending to succeeded, failed or canceled, #1507; and they alert for the automatic refund of a session with no payment rows that fails or is canceled later, #1489) |
| Membership subscriptions | `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`, `invoice.paid`, `invoice.payment_failed`, `invoice.payment_action_required` (renewals blocked on SCA/3DS), `subscription_schedule.released` |

Subscriptions live on connected accounts (direct charges), but a host-bound organization routes
the same events through the platform endpoint, so both endpoints subscribe to them. The command
is the source of truth: if this table and the tuple differ, the tuple wins.

Both endpoints are pinned to `STRIPE_API_VERSION` — webhook payload shapes
follow the **endpoint's** pinned version, while outbound call/response shapes
follow the `stripe.api_version` set in code. Keep them the same version; a
future bump is a deliberate two-step (outbound pin first, then re-provision
endpoints) with a compat audit in between.

The subscribed event lists live in
`events/management/commands/provision_stripe_webhooks.py` and **must stay in
sync** with the dispatch map in
`events/service/stripe_webhooks.py::StripeEventHandler.handle` — Stripe only
delivers events you subscribe to, and unmapped deliveries land as `unhandled`
rows in the event log.

## Secrets

- `STRIPE_WEBHOOK_SECRETS` (CSV, no spaces) holds one `whsec_*` per endpoint;
  `verify_webhook` tries each in order, first HMAC match wins. Order them
  most-traffic-first (Connect endpoint first in practice).
- Secrets are shown by Stripe **exactly once**, at endpoint creation (the
  provisioning command prints them). If one is lost: delete that endpoint in
  the dashboard and re-provision.
- The legacy single `STRIPE_WEBHOOK_SECRET` is only a fallback when the CSV is
  unset; steady state does not use it.

## Provisioning / rotation

```bash
# Preview
docker compose exec web python manage.py provision_stripe_webhooks \
  --url https://<host>/api/stripe/webhook --dry-run

# Create the pair (--force if endpoints already target the URL, e.g. rotation)
docker compose exec web python manage.py provision_stripe_webhooks \
  --url https://<host>/api/stripe/webhook --force
```

Rotation = provision a new pair with `--force`, add the new secrets to the CSV
*alongside* the old ones, restart, verify deliveries, then disable the old
endpoints in the dashboard and drop their secrets. The event-log dedup
(`StripeWebhookEvent.event_id` unique) makes the overlap window harmless.

For an already-provisioned pair, use `--sync` instead (see
[Adding event types to existing endpoints](#adding-event-types-to-existing-endpoints)); it is
mutually exclusive with `--force`.

!!! tip "Machine-readable output (1.64.0+)"

    Pass `--format json` to print **only** a JSON object
    (`{"platform": {"id", "secret"}, "connect": {"id", "secret"}}`) instead of the
    human-readable secrets block — for scripted self-hosted setup (e.g. `setup.sh`).
    It cannot be combined with plain `--dry-run`. With `--sync`, `--format json` prints the
    diff (`{"platform": {...}, "connect": {...}, "dry_run": bool}`, each with `id`, `basis`,
    `added`, `removed`), and `--dry-run` is allowed.

## Host-as-org binding

Exactly one organization may use the platform's own Stripe account:
Django admin → Organizations → select one → **"Bind to platform Stripe
account (superuser only)"**. Its checkout/refund events arrive via the
*platform* endpoint (`event.account` empty, stored as `""` in the event log).
No application fee is charged (Stripe forbids fees on own-account charges).
**"Unbind platform Stripe account"** reverses it and refuses to touch real
Connect bindings. The unique constraint on `stripe_account_id` prevents
double-binding.

## Observability

- Event log: `/admin/events/stripewebhookevent/` — every verified delivery,
  with outcome (`handled`/`unhandled`), `account`, full payload; pruned after
  `STRIPE_WEBHOOK_EVENT_RETENTION_DAYS` (default 90 — keep ≥ 30, the manual
  resend window).
- Logs: `scripts/loki_logs.py web -g stripe_webhook --since 1h` — key events:
  `stripe_webhook_duplicate` (dedup hit; expected during rotation overlap),
  `stripe_webhook_signature_failed` (no secret matched → 403; investigate if
  persistent), `stripe_webhook_unhandled_event` (subscribed-but-unmapped type).
- Stripe side: Workbench → Webhooks shows per-endpoint delivery success rates.

## Adding event types to existing endpoints

When a release adds event types to `PLATFORM_EVENTS` / `CONNECT_EVENTS` (for
example `charge.dispute.created`, `charge.dispute.updated` and
`charge.dispute.closed`, which feed the organizer dispute records), the
already-provisioned endpoints keep their old subscription list until they are synced.

The sync now runs automatically. A post-deploy task has an id derived from a hash of both
lists (`events/post_deploy.py::webhook_sync_task_id`), so each edit to the lists runs the sync
once when the runner next runs. The runner is `manage.py run_post_deploy`. The infra deploy runs it
after letsrevel/infra#92 ships; until then, run it by hand. Self-hosted instances have the flag on by
default (`FEATURE_POST_DEPLOY_TASKS=True`). Check the result with
`manage.py post_deploy_status`. If a release restores an earlier version of the lists, the sync does not
run again for that version. Run the manual command below in that case. The manual command stays as a fallback. Run the command with `--sync`, which updates **both** the platform and the
Connect endpoint at the URL (it requires exactly one of each):

```bash
python manage.py provision_stripe_webhooks --url https://api.letsrevel.io/api/stripe/webhook --sync --dry-run
python manage.py provision_stripe_webhooks --url https://api.letsrevel.io/api/stripe/webhook --sync
```

The dry run lists the endpoints and prints the added and removed event types per
endpoint without modifying anything; the second run applies them. Signing
secrets do not change, and the API version is not touched (it is set only when
an endpoint is created). The command refuses endpoints that subscribe to `*`.

- **Removals:** the lists in the command are the source of truth, so event types
  not in them are **removed** from the endpoint. The preview prints a
  `WARNING: will remove` block; always read the dry run first.
- **Which endpoint is which:** Stripe's endpoint object has no `connect` field,
  so the command classifies by the description set at creation ("Revel platform
  events" / "Revel Connect events"), falling back to whether `account.updated`
  is subscribed; the output states the basis per endpoint. If that is ambiguous
  (or you have duplicates), pin them with `--platform-id we_...` and
  `--connect-id we_...`.
- **Disabled endpoints** at the URL are ignored (and listed). If the only
  candidate for a slot is disabled, the command stops with an error.
- **Partial failure:** endpoints are modified one at a time; if one fails the
  error names which ids were applied and which failed. Re-run the dry run to see
  what remains.

**Fallback (Dashboard):** Workbench -> Webhooks -> select the endpoint ->
**Update details** (or "Edit destination") -> add the new event types -> save.
Via the API, `stripe.WebhookEndpoint.modify("we_...", enabled_events=[...])`
replaces the list, it does not append.

Until an endpoint is updated, its new events simply never arrive, so nothing is
recorded and no error is raised. Verify with a Dashboard test event or the
event log at `/admin/events/stripewebhookevent/`.
