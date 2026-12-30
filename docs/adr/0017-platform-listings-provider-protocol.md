# ADR-0017: Platform listings via a provider protocol

## Status

Accepted

## Context

Organizers wanted the same event listed on Revel and on other ticketing platforms without doing
it by hand. Eventbrite is the first platform; the design needed to generalize to a second one
without a rewrite, while keeping Revel's own capacity accounting, permissions, and attendee data
untouched by whatever a third-party API does or returns.

Options considered were a bespoke Eventbrite integration versus a generic abstraction from day
one. A half-day spike against a throwaway Eventbrite account (2026-09-04) closed the open
questions — auth flow, rate limits, webhook shape, hidden-ticket-class semantics — before any
phase landed.

## Decision

A new `integrations` app owns a `t.Protocol`-based `ListingProvider` plus neutral pydantic shapes
(`RemoteEvent`, `RemoteTicketClass`, `TokenSet`, …); provider-specific JSON, HTTP quirks, and
translation logic are confined to `providers/<name>/` (`providers/eventbrite/`), so a second
platform adds a client and a translator and nothing else. `integrations` imports from `events`;
`events` never imports from `integrations` (auto-sync hooks in through signals, the pattern the
`telegram` app already uses).

Policy decisions baked into the protocol and the sync/reconcile services:

- **Revel is the source of truth after linking.** Manual push by default; a push always sends
  the full mapped state, and there is no pull-back of remote edits.
- **Counts only cross platforms.** Revel reads sold quantity per remote ticket class and nothing
  else — no attendee data ever enters or leaves Revel through an integration.
- **First push creates a draft; publish is a separate, explicit action** — in Revel, or the
  organizer publishing on the platform directly, after which pushes mirror Revel's status.
- **Auto-sync is opt-in and only maintains already-pushed listings** — enabled per connection or
  overridden per event, it never pushes a new event on its own.
- **Reconciliation never touches remote-only ticket classes.** Unmappable tiers get no
  `TierLink`; a remote class Revel didn't create is left alone.
- **`TierLink.remote_paused` is written only by the pause/resume flow** — it is what Revel last
  set, and the mapper reads it on every push so a paused tier doesn't un-hide itself.
- **Webhooks are unsigned pointers**, resolved by rebuilding the resource URL from the
  provider's own base host plus the parsed path (never the payload URL as-is) and fetched with
  the organization's own token; numeric-only ids in that path close off percent-encoding tricks.
- **The app-key rate budget is shared instance-wide**, not per organization; the 15-minute
  reconcile processes links oldest-`counts_updated_at` first and stops once the remaining budget
  drops below a configurable reserve (`INTEGRATIONS_RATE_RESERVE`), so organizer-initiated push
  and pause calls never starve behind the sweep. Webhook dispatch and the trailing counts refresh honour
  the same reserve: below it, a delivery stays `RECEIVED` and is re-enqueued every 15 minutes (not counted
  against the webhook retry limit) until it is 24 hours old, then marked `FAILED`. Only one delivery per
  connection waits like this; the connection's other deferred order deliveries are marked `PROCESSED`, because
  the waiting one refreshes its link and the reconcile sweep restores the others. Intake is free of the
  shared per-IP throttle, but each connection has its own limit (`INTEGRATIONS_WEBHOOK_INTAKE_LIMIT_PER_HOUR`,
  default 2000): above it a delivery is logged and answered 200 without a row or a task, so a status change in it is lost.
- **`listed` follows Revel's own visibility** — a private event is never mirrored regardless of
  connection or auto-sync state.
- **The `provider` column is unconstrained** (no `choices=`); the registry is the single point
  that validates a provider key, both for real providers and the in-memory fake used by every
  non-translator test.

## Consequences

- A second platform is a client + translator behind the same protocol. Signals, controllers and
  the error-code contract are untouched; the sync service and mapper are *mostly* untouched, but
  they do encode assumptions Eventbrite happens to impose — one currency per event, an end time
  and a capacity always required, unpublish refused once orders exist. A platform that differs
  will need those rules made conditional. We deliberately do not carry a capability-flag table
  for a second provider that does not exist yet: the flags a real one needs are not knowable in
  advance, and an unread table is worse than none (it reads as enforcement that is not there).
- One schema migration per app per PR, squashed before merge into `main`
  (`integrations/migrations/0001_initial.py` + `0002_beat_tasks.py`, the latter a data migration
  seeding the beat rows).
- Eventbrite-specific gotchas the generic design has to route around, all confirmed in the spike:
  - A venue cannot be detached from an event. Both `venue_id: ""` and `venue_id: null` are
    accepted and ignored; only `online_event: true` drops it, which `is_virtual` already carries.
    A physical event that loses its address keeps showing the old venue remotely — the state has
    no Eventbrite representation, and clearing it would mean recreating the listing, losing its
    URL and orders.
  - Eventbrite's CloudFront WAF returns 403 on `/oauth/authorize` whenever `redirect_uri` points
    at a loopback host (`localhost`, `127.0.0.1`, any scheme) — local OAuth testing needs a
    non-loopback alias for the API.
  - The listing summary is capped at exactly 140 characters, distinct from the full description.
  - Structured content (the description) and the plain-text summary can conflict, so the mapper
    derives a summary from the description's first text-bearing block rather than trusting a
    single field.
  - Venues are reused by id rather than recreated on every push.
  - The rate limit is 2000 calls/hour **per token and per app key simultaneously**; every
    organization's OAuth token shares the same app-key bucket, which is why the budget is
    instance-wide rather than per connection.
- The create path has a narrow orphan window: a worker dying between `create_event` and the
  immediate `link.save` that records the returned `remote_id` leaves one orphaned draft on the
  platform (harmless — a draft is not public), and the retry creates a second listing it then
  keeps updating; every attempt after that takes the update path.
- Attendee import, two-way sync, shared-capacity arithmetic, and any provider beyond Eventbrite
  remain explicitly out of scope for this phase.

## Amendments

!!! note "Amended 2026-12-29"
    **A required checkbox keeps a sale inside Revel** (#2071). A sale on the platform asks no checkbox. An event with a required checkbox does not fit an outside platform (`EVENT_REQUIRED_CHECKBOX`), with the same effects as an admission questionnaire. A tier with one is not synced. For a tier that is already listed, this counts from the next push. The reason `TIER_REQUIRED_CHECKBOX` comes after `TIER_GRANTS_MEMBERSHIP` and before `TIER_PURCHASE_RESTRICTED` in the order below.

!!! note "Amended 2026-11"
    - **Only public tiers are listed externally** (#1332). A tier whose `purchasable_by` is not `public` (members, invitees, invited-and-members, non-members) is no longer synced, because the external platform cannot enforce those rules. The mapper reports such a tier as not listed (`TIER_PURCHASE_RESTRICTED`).
    - **Tiers that grant a day membership are not synced.** A sale on the platform creates no Revel ticket, so it could never grant the membership (`TIER_GRANTS_MEMBERSHIP`).
    - **Precedence of the reported reason** (first match wins, `integrations/service/mapper.py`): variable price, then a membership-tier restriction (`TIER_MEMBERS_ONLY`), then a granted day membership (`TIER_GRANTS_MEMBERSHIP`), then a non-public `purchasable_by` (`TIER_PURCHASE_RESTRICTED`), then seated, offline and capacity reasons. So a non-public tier that grants a day membership reports `TIER_GRANTS_MEMBERSHIP`.

!!! note "Amended 2026-12-28"
    **Only an event that is open to everybody can be on sale outside** (`integrations/service/mapper.py`, `outside_sale.py`).

    - The event must have `event_type` public, visibility public or unlisted, a status that is not closed or cancelled, and no published admission questionnaire (its own or from its series). The older rules (an end time, tickets) still apply to a push.
    - Publish and resume answer 400 with the reason. A push request answers 400 for an event it refuses. Pause still works.
    - A live listing that no longer fits has its sale stopped, with auto-sync on or off. Revel hides each ticket class that it manages. `TierLink.remote_paused` does not change. Ticket classes that the organizer made on the platform stay as they are. Tickets that are sold stay.
    - The stop starts when the event is saved, when a questionnaire is linked, unlinked, changed or published, and when the platform reports the listing as published. A push, publish or resume also checks the event after the platform calls. For publish and resume, the stop task does this after the request commits, so the result is in the report a moment later and not in the response.
    - The 15-minute reconcile stops a listing that still shows a managed class. It covers live listings of events that have not ended, and it checks `INTEGRATIONS_RATE_RESERVE` once before each stop. The stop then hides every managed class, also when that uses a few calls of the reserve. It also repeats a stop that the platform refused, and corrects a report that still says "on sale" when no managed class is visible.
    - The link's sync report shows the reason, then "sales are stopped" (`sale_stopped`) or "tickets are still on sale" (`sale_stop_failed`, with the platform's message), and the classes that exist only on the platform. `sync_state` is `failed`.
    - **A draft in Revel does not stop the sale.** An imported event starts as a draft while its outside sale runs. The import takes the visibility from the platform: public for a listed event, unlisted for one that is not listed. So to publish it does not stop the outside sale, unless the organizer chose another visibility before. For the same reason, publish and resume accept any draft. Push accepts a draft of any visibility, with or without a questionnaire, but the event type must be public.
    - **A draft in Revel does not start the sale either.** The push of a draft with a live listing leaves a hidden ticket class hidden, whatever hid it (a stop, a pause, a tier that was paused before). A new class, or one that was deleted on the platform and is made again, is visible only if another class that Revel manages is visible. When none is visible, the report shows `sale_stopped`. The sale comes back when the organizer resumes the listing, or with the next push after the event is open and fits.
    - **An import never stops a sale.** Without Stripe, or below the online minimum, an imported paid tier starts paused in Revel. `TierLink.paused_by_import` marks this pause, and a push, publish or resume does not hide the class because of it. The mark ends when the tier is resumed, so a later pause by the organizer hides the class. To stop such a class before that, the organizer pauses the listing. The pause that the delete of a membership tier sets always hides the class.
    - **A class of a tier with an unknown capacity stays.** A tier that is skipped only for `tier_no_capacity` keeps its existing class: a push does not create, change or delete it. The push only shows or hides it, by the same rules as every other class. This applies to imported and other tiers. Such a tier also counts when Revel chooses the one currency of the listing. The report still asks for a quantity. A tier with another skip reason, or one that is deleted in Revel, still loses its class (deleted when unsold, hidden when sold).
    - **A class without a fixed price is not imported.** A class that is not free and has no price gets no tier and no `TierLink`, and the report says so (`tier_variable_price`). Revel does not manage it: a push does not change it, and a stop does not hide it. Both report it as `remote_only_tier`.
    - **An update sends a currency only when it means something.** At least one tier can be listed, or is skipped only for `tier_no_capacity` and has its class on the platform. Otherwise the update sends none, for example when an imported event has only the default tier. A new listing always gets a currency: the instance default when the event has no tier.
    - A cancelled event with auto-sync on has its listing cancelled by the push, which hides the ticket classes first. If the platform refuses, or if the event cannot be pushed, the sale is stopped. With auto-sync off, its sale is stopped.
    - When the event fits again (for example, after its questionnaire is deleted), the next push puts the classes back (with auto-sync on, after the next change that schedules a push). With auto-sync off, the organizer pushes or resumes. A class that the organizer paused stays hidden.

