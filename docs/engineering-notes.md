# Engineering Notes (deep gotchas)

Production-only failure modes that **cannot be reproduced in tests** (no pooler, transactions
roll back). Read these before touching Celery dispatch, long-running sweeps, or anything that
iterates a large queryset. Referenced from `CLAUDE.md` → Operating Principles & Project Rules.

## Celery Dispatch & Transactions (`transaction.on_commit`)

`settings.base` sets `DATABASES["default"]["ATOMIC_REQUESTS"] = True`, so **every HTTP
request runs inside one DB transaction** that commits only when the view returns
successfully. `.delay()` pushes the task to the broker **immediately**, regardless of
that transaction. If a worker picks the task up before the request commits, any
`Model.objects.get(pk=…)` for a row created in the same request raises `DoesNotExist`
(intermittent, load-dependent, hard to reproduce).

- **Default rule**: when dispatching a Celery task from anything reachable by an HTTP
  request (a controller, a service called by a controller, or a `post_save`/`post_delete`
  signal handler firing during a request), defer the dispatch:
  ```python
  from django.db import transaction

  transaction.on_commit(lambda: my_task.delay(arg))
  ```
  If the transaction rolls back, the dispatch is correctly skipped.
- **Don't wrap task-to-task chains**: code that only runs *inside* a Celery worker (a
  `@shared_task` calling another task) is not under `ATOMIC_REQUESTS`; bare `.delay()` is
  fine there unless the task opens its own `@transaction.atomic` block first.
- **Loop variables**: never `transaction.on_commit(lambda: task.delay(x))` inside a `for x
  in …` loop — the callback runs after the loop ends and captures the *last* `x`. Build
  the values first and dispatch them in a single `on_commit` closure, or bind eagerly with
  `functools.partial(task.delay, x)`.
- **Dispatch-then-`raise` (anti-enumeration) paths are the exception**: if a handler
  intentionally dispatches a task and then raises (rolling the request back) — and the task
  targets a row that *already existed* before this request — use a bare `.delay()`. An
  `on_commit` callback registered inside an atomic block that then rolls back is discarded,
  so the task would never run. See `accounts/service/account.register_user` /
  `send_verification_email_for_user(..., defer=False)`.
- **Tests**: pytest-django's default `django_db` rolls the wrapping transaction back, so
  `on_commit` callbacks never fire (and with `CELERY_TASK_ALWAYS_EAGER` the eager task
  never runs). A test asserting the dispatch/side effect must either wrap the trigger in
  the `django_capture_on_commit_callbacks(execute=True)` fixture or be marked
  `@pytest.mark.django_db(transaction=True)` with a docstring explaining why. The tests in
  `src/mcp_server/tests` share one world in an open transaction, so that package refuses
  `transaction=True` and Django `TestCase` classes: use the capture fixture there.

### Error responses and the request transaction (#1627, #1644)

Ninja handles a view exception inside the view, so the `ATOMIC_REQUESTS` block sees a normal return and commits,
unless an inner `@transaction.atomic` around the raise rolled its own savepoint back.

- **An unhandled exception (the general 500) saves nothing.** `handle_general_exception` marks the request
  transaction for rollback, so the earlier writes are undone and the request's `on_commit` callbacks do not run.
  The deadlock 409 (`handle_operational_error`) does the same, and so does the 500 of another database error.
- **A mapped handler commits.** An exception that an app maps to a status (`make_simple_handler`,
  `make_static_handler`, a custom handler) is a decided answer, and the writes before it are kept. Some flows depend
  on this: the refund audit writes a FAILED `Refund` row and then raises `StripeRefundFailed` (502), and the VIES
  503 keeps the `vat_id`. When a mapped error must save nothing, raise it inside a `@transaction.atomic` block
  (the Stripe webhook does this) or call `transaction.set_rollback(True)` in its handler.
- **A locked re-read of a row the request loaded uses `get_object_or_404`.** A delete that commits between the load
  and `select_for_update().get(...)` would otherwise raise `DoesNotExist`, which is an unhandled 500. Use
  `get_object_or_404(Model.objects.select_for_update(), pk=...)`; the static `Http404` handler answers "Not found.".
  There is deliberately no global `ObjectDoesNotExist` → 404 map: it would turn real bugs (a missing one-to-one row,
  a bad internal lookup) into 404s that the 500 alerts do not see. A code path that only Celery runs keeps
  `DoesNotExist`. A function that a task shares with the API
  converts at the re-read when the task holds the lock first (`send_announcement`) or catches neither exception
  (`generate_series_events`, `duplicate_event`). Otherwise the API-facing wrapper converts (`claim_invite` maps the
  `DoesNotExist` of `link_record` to its "not found" result).

## Celery Task Names (always pin `name=`)

A bare `@shared_task` registers under Celery's **default name**, derived from the task's
import path: `<module>.<func>` (e.g. a task defined in `events/tasks.py` becomes
`events.tasks.<func>`). That couples the registered name to the *file location*, which bites
in two production-only ways:

- **`django_celery_beat` schedules break silently.** `PeriodicTask` rows (seeded by
  migrations or created in the admin) reference tasks by **name string**. Move or rename the
  module and the default name changes, but the DB row still points at the old string — the
  beat scheduler emits it, no worker is registered under that name, and the job just stops
  firing. No error at deploy time; it surfaces as "why didn't the nightly job run?"
- **In-flight messages die across a rolling deploy.** A task enqueued under the old name
  before deploy is picked up by a new worker that only knows the new name → `NotRegistered`.

**Rule:** every task pins an explicit `name=` (`@shared_task(name="events.cleanup_expired_payments")`),
so the registered name is independent of where the function lives and modules stay free to move
or split. When relocating an existing task, **keep its current name verbatim** (pin it to the
old default if it was bare) so beat rows and queued messages keep resolving.

Two guards enforce this:

- **`make task-names`** (`scripts/check_task_names.py`, in `make check` **and** CI) — a static
  AST check that fails if any `@shared_task`/`@app.task` lacks `name=`. No imports, no DB.
- **`python manage.py check_orphaned_beat_tasks`** — a runtime check that fails if any
  `PeriodicTask` row references a name no task is registered under. Catches manually-created
  rows the static check can't see; suitable as a deploy/health gate.

This is exactly why `events/tasks.py` and `accounts/tasks.py` could be split into packages, and
the stray `events/tasks_stripe.py` etc. folded in, without breaking a single beat schedule.

## Server-Side Cursors & Connection Pooling (`.iterator()`)

Production runs **PgBouncer in transaction-pooling mode**, so `DATABASES["default"]`
sets `DISABLE_SERVER_SIDE_CURSORS = True` whenever `USE_PGBOUNCER` is on (Django's
documented requirement for that mode). Keep this in mind when iterating querysets:

- **Never combine `QuerySet.iterator()` with a per-row `transaction.atomic()` commit
  inside the loop.** `.iterator()` opens a PostgreSQL **server-side cursor**; transaction
  pooling recycles the backend connection at every `COMMIT`, orphaning that cursor, so the
  next `fetchmany()`/`close()` raises `psycopg.errors.InvalidCursorName`. This is
  load-/data-dependent (only fires when the loop body runs ≥1 commit) and **cannot be
  reproduced in tests** (plain Postgres, no pooler, and psycopg3's `WITH HOLD` cursor
  survives commits on a single backend). It bit `expire_subscriptions_past_grace` and
  `close_polls_due` — see #458 and `docs/postmortems/0002-server-side-cursor-pgbouncer.md`.
- **Correct pattern for "snapshot a candidate set, then process each under its own lock":**
  materialize the IDs with `list(...)`, then loop and re-fetch each row with
  `select_for_update()` in its own `transaction.atomic()`:
  ```python
  ids = list(Model.objects.filter(...).values_list("id", flat=True))
  for pk in ids:
      with transaction.atomic():
          obj = Model.objects.select_for_update().get(pk=pk)
          ...  # re-check preconditions inside the lock, then save
  ```
  IDs are tiny, so `.iterator()` buys no real memory savings here anyway.
- **`.iterator()` is still fine** for read-only streaming with no mid-loop DB commits
  (e.g. dispatching Celery tasks per row). Note that with `DISABLE_SERVER_SIDE_CURSORS`
  it degrades to a client-side fetch-all — for genuinely large streams, batch explicitly.

## Calendar Dates: `timezone.localdate()`, not `timezone.now().date()`

`settings.TIME_ZONE = "Europe/Vienna"` with `USE_TZ = True`, so **the DB stores UTC but
Django's date lookups render in `TIME_ZONE`**. A `__date` lookup (`start__date`,
`current_period_end__date`, and the `__date__gte`/`__date__gt`/`__date__range` variants)
compiles to `(<col> AT TIME ZONE 'Europe/Vienna')::date` — a *local* calendar date. Pairing
it with `timezone.now().date()`, which is the *UTC* calendar date, makes the two sides speak
different calendars; they disagree for the 2 hours (1 in winter) before UTC midnight.

- **Default to `timezone.localdate()`** whenever you need "today" as a calendar date. It is
  what nearly every caller means: the date a human in the deployment's timezone would name.
  `timezone.now().date()` is only correct if you genuinely want the UTC calendar day, and
  nothing in this codebase does.
- **The bug is invisible in CI and in prod for most of the day.** It only fires inside the
  pre-UTC-midnight window, so a green test run at 10:00 is no evidence the logic is right.
  `send_subscription_renewal_reminders` shipped with `now().date()` against
  `current_period_end__date` and was correct only because its beat entry fires at 05:00 UTC
  (mid-morning in Vienna); moving the schedule would have silently shifted the whole reminder
  cohort by a day. If you must verify a date-window fix, run the test with the clock inside
  the window (or temporarily flip `TIME_ZONE` between `UTC` and `Europe/Vienna` — identical
  code should pass under both).
- **Monthly period arithmetic has the same requirement.** `generate_monthly_invoices` and
  `calculate_referral_payouts` derive "previous month" from today and then build the period
  bounds with `timezone.make_aware(datetime.combine(day, time.min))` — i.e. **local**
  midnights. The month must therefore be picked off the *local* calendar too, or a
  day-1 run can bill a local month that has not finished elapsing.
- **A caller-supplied date is fine as-is.** `events/filters.py`'s `filter_date` does
  `Q(start__date=date.date())` on an `AwareDatetime` from the request: the date comes from the
  caller's own offset, which is the intended contract, not from server "now".

## Online Checkout: Reserve/Session Split (`ATOMIC_REQUESTS` vs. `select_for_update`)

Online checkout (`BatchTicketService.create_batch`, series-pass purchase) locks the
`TicketTier`/`SeriesPass` row with `select_for_update()` to serialize capacity checks
against concurrent buyers. Under `ATOMIC_REQUESTS = True` (see above), that lock is held
for the *entire* request — it releases only when the wrapping transaction commits, i.e.
when the view returns. A single-request flow that also calls `stripe.checkout.Session.create`
(~2.5s round-trip, network-dependent) would therefore hold the row lock for the full
Stripe latency, serializing every buyer of a tier behind one Stripe call at a time —
unacceptable for popular tiers during a release rush. There is no way to drop the lock
mid-request without dropping the whole transaction, so the fix is structural: split the
single "buy" endpoint into **two requests**. The first (`reserve`) takes the lock, checks
capacity, creates `PENDING` `Ticket`/`HeldSeriesPass` rows and `Payment` rows (with
`stripe_session_id=""`), and returns — releasing the lock on commit. The second
(`/checkout-session`) runs lock-free and only talks to Stripe, then stamps the
Payment rows with the returned session id.

**`reservation_id`** (`Payment.reservation_id`, nullable UUID) is the grouping key that ties
a reserve step to its later session step: all Payment rows created by one reserve call share
the same `reservation_id`, minted by the reserve step and echoed back in the response
(`BatchCheckoutResponse`/`GuestCheckoutResponseSchema`/`SeriesPassCheckoutResponseSchema`).
The session step (`create_batch_session`/`create_series_pass_session` in
`events/service/stripe_service.py`) looks rows up by `reservation_id`, calls Stripe with
`idempotency_key=str(reservation_id)` (so a client retry after a network blip can't create a
second Stripe session for the same reservation), and `UPDATE`s those rows in place — it never
creates new Payment rows. Interactive reclaim paths (`cancel_pending_checkout`,
`_cleanup_expired_batch` in `events/service/pending_checkout.py`) group sibling payments the
same way: by `reservation_id` when present, falling back to `stripe_session_id` only for
legacy rows that predate the split.

**Two abandonment windows, two guarantees:**
- **Window B — client dies between reserve and session-stamp.** Structurally closed: a
  `Payment` row (status `PENDING`, `stripe_session_id=""`) always exists *before* Stripe is
  ever called, so "a paid Stripe session with zero matching Payment rows" is unreachable —
  the webhook can always reconcile, and a retried `/checkout-session` call is idempotent
  (same `reservation_id` → same Stripe idempotency key → safe to re-stamp). See the
  `test_payment_rows_exist_before_stripe_and_retry_recovers_after_stamp_failure` test for the
  real call-site injection proving this. Two guards keep the claim true against *concurrent
  reclaim during the (lock-free) Stripe call itself*: before calling Stripe, the session step
  atomically extends the reservation hold (a conditional `UPDATE` on `expires_at`, so the
  expiry sweep can't reclaim rows mid-call), and the post-call stamp checks its rowcount — if
  it matched zero rows (e.g. the buyer cancelled from a second tab while `Session.create` was
  in flight), the just-created session is best-effort expired and a 404 is raised instead of
  releasing the URL. An unreleased session is unpayable, so the invariant holds even if the
  expire call fails. Symmetrically, `cancel_pending_checkout` best-effort expires the batch's
  Stripe session after commit when it reclaims already-sessioned rows, closing the
  cancel-then-pay-the-open-tab variant.
- **Window A — client never returns to call `/checkout-session` at all** (abandons after
  reserve). These are reclaimed on expiry by `cleanup_expired_payments` (the periodic beat
  task in `events/tasks/payments.py`), which deletes the expired `PENDING` Payment/Ticket rows
  and decrements `TicketTier.quantity_sold` back to baseline. For series passes, the reserve
  step also creates a `PENDING` `HeldSeriesPass` with no Stripe session yet
  (`stripe_session_id=""`), which the session-id-based expiry (`expire_stranded_held_passes`)
  can't target — those are reclaimed instead via `expire_held_passes_for_tickets`, which walks
  the *expiring tickets* back to their `held_pass` and cancels it (decrementing
  `SeriesPass.quantity_sold`), used in the same three pre-session reclaim routes (beat task,
  `cancel_pending_checkout`, `_cleanup_expired_batch`); the webhook's `payment_intent.canceled`
  handler keeps the session-id-based expiry since by then a session always exists.

See issue #632 for the full design (Option F) and the task-by-task implementation log.

**Membership subscriptions deliberately do NOT use the reserve/session split.** Every
online subscription mutation (subscribe, cancel, pause/resume, change-plan, revive) takes
`select_for_update` on the *subscription* row and — under `ATOMIC_REQUESTS` — holds it
across its Stripe round-trips: the inner `transaction.atomic()` exit releases only a
savepoint, never the lock (code comments in `subscription.lifecycle` /
`subscription.stripe.plan_change` state this explicitly). This is acceptable where the
tier-row lock was not because the contended row is **per-member**: the blast radius is one
member's own requests, not every buyer of a hot tier. It is also currently *load-bearing*:
the held lock is what serializes Stripe echo-webhooks against the local mutation (the
webhook's own `select_for_update` blocks until the request commits, then its dispatch gates
see the updated flags and suppress duplicate notifications). Don't "fix" the lock without
replacing that serialization. Two webhook-side network calls exist, and only one follows the
resolve-before-lock discipline above: `invoice_payment_details`'s `Invoice.retrieve`
fallback (`events/service/subscription/stripe/payloads.py`) resolves *before* the row lock, but `_backfill_initial_invoice`'s `Invoice.retrieve`
(on `checkout.session.completed`, self-healing a dropped `invoice.paid`) runs **while holding
the member's row lock** — the same accepted single-member-blast-radius trade as the request-side
mutations, and it is guarded: it is skipped entirely when the invoice id is already recorded, and
a Stripe failure propagates so the whole delivery rolls back and Stripe redelivers. The plan-row lock taken by
`ensure_plan_sales_capacity` (sale caps) is scoped the same way as the tier lock — the
lock itself only guards a count+insert, **but under `ATOMIC_REQUESTS` it survives until
request commit**, so in `start_online_subscription` (capped plans only) it is in fact held
across the Checkout-Session Stripe call that follows `create_subscription`. That serializes
concurrent subscribers to a *capped* plan behind one Stripe round-trip at a time — accepted
for now (capped-plan checkout traffic is a fraction of a hot tier's on-sale rush; the
subscribe-path docstring carries the same NOTE). The reserve/session split is the upgrade
path if a capped plan ever sees rush-level traffic.

## Lock order

One global order, everywhere a transaction locks more than one of these:

**`RevelUser` (the account row of the buyer or of the deleted account, `FOR NO KEY UPDATE`) → `Payment` (pk order)
→ `HeldSeriesPass` → `SeriesPass` → `TicketTier` (pk order) → `Organization` → `SkippedFiscalDocument` → `EventSeries` → `Event` → `VenueSector` (pk order)
→ `VenueSeat` (pk order) → `Ticket` (pk order)
→ `DiscountCode` (pk order) → `MembershipRecord` → `TicketNumberSequence` (org-id order)**

`TicketDayMember` (#2072) comes after its `Ticket`: lock the ticket, then the row. The check-in takes `Payment`, tier,
`Ticket`, `TicketDayMember`, `Event`, `MembershipRecord`. Its `Event` lock after the ticket is the same as in the
day-membership grant on a ticket save. The delete link, the cancellation of an event and the clean-up take `Ticket`, then the
row. The clean-up skips a locked ticket (`SKIP LOCKED`). `day_member_email.queue_for_tickets` locks only rows, in pk
order. See [member-register](architecture/member-register.md#day-memberships-for-other-people).

The skipped-fiscal-document digest (`notify_skipped_documents`, #1913) locks the `Organization` row (`FOR NO KEY UPDATE`), then the organization's unnotified `SkippedFiscalDocument` rows (`FOR UPDATE SKIP LOCKED`). An organization delete takes the same order. The digest's `Notification` inserts take `FOR KEY SHARE` on the recipient `RevelUser` rows at commit; that mode does not conflict with the account lock (`FOR NO KEY UPDATE`).

The digest of one user (`send_due_digest`, #2105) locks the `NotificationPreference` row, then the user's pending `Notification` rows in pk order, as "mark all as read" does (both `FOR NO KEY UPDATE`). It publishes the email inside the transaction, so a broker that does not answer holds these locks until the connection fails or the task reaches its soft time limit (240 s). Only writes to the rows of that user wait: preference saves, "mark as read" (one or all), dispatches and the deletion of the account.

The register transfer lock (#1950) is a transaction-scoped advisory lock on (organization, account). It comes after the `RevelUser` row and before the subscription, member and record rows. See `member_register_subscriptions.lock_register_transfer` and [member-register](architecture/member-register.md#subscriptions-on-entries-without-an-account).

The account deletion also takes the account's `MembershipPayment` rows, then its `MembershipSubscription` rows, each in pk order (`platform_fee_record_service`). The refund webhook and the delete cascade use this order. Before that, the register hand-back locks the subscriptions that have a register entry; they leave the account, so their payments are not in this set. The invoice webhook inserts a renewal while it holds the subscription, so the service reads the payments again after both locks, and locks a renewal that arrived in between. This takes a payment after its subscription, as the cascade does later in the same transaction: a full refund of that renewal can deadlock with the deletion, and Postgres stops one of the two. The invoiced fee stays the same. The staff payment edit (`payment_edits._lock`) and the invoice webhook, when it updates an existing payment, take the subscription first: if one overlaps a deletion, Postgres stops one of the two on the deadlock. A stopped deletion rolls back and runs again (`DATABASE_ERROR_RETRIES`).

A sale record (`PlatformFeeRecord`, #2099) comes after `Payment` and after `MembershipPayment`. A refund webhook locks the live rows of the Stripe payment first, then its records. A refund that waited for a deletion then finds the record that the deletion wrote. The other order loses that refund. `SaleRecordRefund` rows have no lock of their own: lock the record. A delete of tiers, events, series or organizations locks all the records that it writes in one pass, in pk order (`lock_for_cascade_delete`, `lock_for_bulk_delete`).

A group ticket (#1770) takes the `Payment` rows of all its members, then the tier, then all its `Ticket` rows (`ticket_group.lock_group`).

Sector and venue deletes lock their tiers (and, for a venue, events) before the seats, as checkout does. These locks are `FOR NO KEY UPDATE` and do not block a tier, event or ticket that is linked to the sector or venue during the delete. So the delete checks the deferred foreign keys right after the `DELETE` and answers 409 when one fails (`late_reference.delete_or_refuse_late_reference`). The API writers that link a tier or an event to a venue or sector (tier and event create and update) take `venue_service.lock_venue_link` before their write: the sector, then the venue, `FOR NO KEY UPDATE`, after their tier and event locks (#1814). The event copy (`duplicate_event`, also used by recurring series generation) takes `venue_service.lock_venue_links` after its template lock and before it writes: all the sectors, then all the venues of the copy, in pk order. It answers 409 when one is gone: the delete has set the template's link to NULL, so a retry copies the template without that link. A seated tier that lost its sector stays invalid, and its copy answers 400 until the organizer fixes the tier (#1858). So they wait for a delete and then answer 404 (409 for the copy), or the delete waits for them and sets the new link to NULL (the foreign keys are `SET_NULL`). Not covered: a tier or event linked after the delete read its pre-lock set can still deadlock with the delete; Postgres stops it. Seat creation locks its sector in the same mode as the deletes, so no seat can appear after `delete_sector` has checked the seats. The `Venue` row comes after `VenueSeat`: every seat write ends with the chart bump, an UPDATE of the venue row. `delete_venue` locks the venue after the seat check, then checks the seats again, so a sector created during the first check is seen.

**Links to rows that another request deletes (#1867, #1830).** Django's foreign keys are deferred. A write that links a row deleted meanwhile fails only at commit, as a 500. A writer that must answer 4xx locks the rows it links before its first write, with `coverage_lock.lock_rows_key_share(model, pks)`: `FOR KEY SHARE`, in pk order. It returns the pks that exist; a missing pk is the 4xx.

- `KEY SHARE` is enough: the commit-time foreign-key check takes the same lock, so the writer only takes it earlier. It conflicts with a delete and with `FOR UPDATE`. It does not conflict with a plain `UPDATE` or `FOR NO KEY UPDATE`, so the bulk writers that save these rows in another order cannot deadlock with it.
- It does not wait for a delete that holds the row only `FOR NO KEY UPDATE`. Then take the mode of that delete (series, venues, sectors).
- The event copy (`duplicate_event`) locks: `Event` (the template) → `VenueSector` → `Venue` → `OrganizationQuestionnaire` → `MembershipTier` → `AdditionalResource`, the last three `KEY SHARE`. The questionnaire comes before the membership tier because `update_membership_tier` locks them in that order. A missing row raises `EventCopyConflictError` (409). `events.generate_single_series_events` retries it.
- The other side: an API delete of a questionnaire or a resource that starts while a copy holds the row waits, and then finds the new link. It answers 409 through `delete_or_refuse_late_reference`. It takes no lock of its own: a questionnaire lock before the `SET_NULL` update of the `Organization` row would make a cycle with the series generation.
- `Organization` comes before `OrganizationQuestionnaire`, in mode `FOR NO KEY UPDATE`. The series generation of an auto-publishing series holds the organization when its copy locks the questionnaires. `create_membership_tier` and `update_organization` (with a default membership questionnaire) take the same order, and `check_org_lowering` uses the same mode. `NO KEY` is necessary: a manual copy holds the questionnaire and takes `KEY SHARE` on the organization at its commit, so a `FOR UPDATE` there would make a cycle. `update_organization` raises its lock to `FOR UPDATE` in `update_db_instance`, after it has the questionnaire: no copy holds that questionnaire then.
- Accepted limit: `update_membership_tier` with a questionnaire locks the questionnaire, then the tier. A delete of that questionnaire updates the tier (`SET_NULL`) before it removes the questionnaire. The two can deadlock; Postgres stops one, and the API answers 409.

**Account row first (#1476).** The deletion task (`accounts.tasks.delete_user_account`) locks the account row
before it locks or reads any holding of the account. Every checkout that writes a `Ticket`, `Payment` or
`HeldSeriesPass` for a buyer takes the same lock with `account_erasure.lock_account_for_checkout(user)` before its
first row lock: `BatchTicketService.create_batch` (after the VIES call, before the tier lock),
`SeriesPassPurchaseService.purchase` (before the pass row lock), `box_office.sell` (before the tier lock) and
`guest_links.claim_invitation_link` (a guest checkout or RSVP with an invitation link: before the claim, which locks the
token and the guest's `EventInvitation`; the deletion cascade deletes that invitation while it holds the account row). The
helper reads `erased_at` and `deletion_requested_at` under the lock and refuses with 403 when one is set or the row
is gone. So the two never overlap: the checkout commits first and the deletion sees its rows (it releases a PENDING
checkout and keeps an issued ticket with its holder snapshot), or the deletion commits first and the checkout writes
nothing. The data-export task takes the same lock for the whole export.

- The mode is `FOR NO KEY UPDATE` on both sides, not `FOR UPDATE` plus `FOR KEY SHARE`. Django's foreign keys are
  deferred, so every transaction that inserts a row for the account takes `FOR KEY SHARE` on the account row at its
  commit, while it still holds its other locks. `FOR NO KEY UPDATE` does not conflict with that, so the deletion
  cannot deadlock against such a transaction. `FOR UPDATE` would.
- A new path that holds one of the locks above must not lock or update a `RevelUser` row afterwards. Take the
  account lock first.
- Blacklist linking at registration runs inside the `RevelUser` insert. The link then locks `Organization` rows
  with `lock_organization_for_staff_changes`, in pk order. No other transaction can reference the new row yet.
  The link at email verification runs after commit (`transaction.on_commit`). The verification, password-reset
  and email-change paths lock the account row `FOR UPDATE`, and a blacklist add that holds an `Organization` lock
  needs `FOR KEY SHARE` on that row at commit. Linking inside their transaction could deadlock.
  Telegram connect locks the account row first (`FOR NO KEY UPDATE`), then saves the `TelegramUser` row, then locks
  the `Organization` rows through the blacklist link. A path that holds an `Organization` lock must not update a
  `RevelUser` row afterwards.
- The blacklist paths follow `RevelUser` → `Organization` → `Blacklist` rows (#1616). They are: the deletion
  retention (`detach_blacklist_entries_of_account`), `add_to_blacklist`, `update_blacklist_entry`,
  `remove_from_blacklist`, the admin save and delete of a `Blacklist` entry, and the blacklist link at Telegram
  connect (which locks the account row first, and skips the link when the account is erased or being deleted).
  Each takes `lock_organization_for_staff_changes` first. `update_blacklist_entry`, `remove_from_blacklist` and the
  admin save then re-read the entry `FOR UPDATE`, and an entry that is gone answers 404 (API) or a message and a
  redirect (admin save). The admin writes only `reason` of an existing entry. `add_to_blacklist` creates a row and
  locks the link candidates. The admin delete locks the organizations and deletes without a re-read. Telegram
  connect locks the organizations and the candidate rows through `_link_matching_entries`.
- A deletion locks the organizations of the entries that the account is linked to, or created, then locks both sets
  of entries `FOR UPDATE` in `created_at`, `pk` order (#1653). The deletion sets `created_by` to NULL, so it must
  hold the rows that it updates.
- A ban of a member (`update_member` with BANNED, and the Django admin) locks the `Organization` row first, with
  `lock_organization_for_staff_changes`, because it also removes the staff role. `add_staff` takes the same lock, and a claim of
  an organization link locks the organization row together with the token.
- A staff permission save locks the `Organization` row first (#2136). The API uses `locked_owner_id`. The change POST of
  the organization page and of the staff page in the Django admin uses `lock_organization_for_staff_changes`, then locks
  the staff rows in pk order, and only then loads the objects (`LockStaffRowsMixin`). Do not make a network call in
  these saves: use `transaction.on_commit`.
- An admin save of a member (#2144, #2151) locks in this order: the `Organization` row (for a ban; the organization page
  always holds it, then its staff rows), the live subscriptions of the edited members in pk order, the edited member
  rows in pk order. It locks the subscriptions of the stored and of the posted account, because staff can edit `user`.
  Then it compares the member rows with the values that the page showed (`OrganizationMemberForm`), and saves the
  status and the tier with `update_member`.
  - A pause of an ONLINE subscription calls Stripe. On the organization page it runs after the commit, in one
    transaction for each member, because the page holds the organization lock. It is skipped when the status, the
    user or the organization of the member changed after the commit. Only the status waits: the other edits of the row
    commit with the page, and they stay if the pause fails. On the member page the pause is the last write, as in the
    API, and a failure rolls back the whole save.
  - If the process stops between the commit and a pause, that member keeps the old status. Staff must pause again.
  - Accepted limit: the account deletion locks all subscriptions of the account and then the organizations of its
    blacklist entries. The organization page and a ban take the organization first. The deletion cancels the live
    subscriptions before, in separate transactions, and the page locks only live ones. So the two can deadlock only when
    a subscription is still live after that step, and the account has a blacklist entry in that organization.
    Postgres stops one side.
  - Accepted limit: the organization page raises its organization lock to `FOR UPDATE` when it saves the organization.
    A subscription that starts after the page locked the subscriptions is locked after that, and its commit needs
    `KEY SHARE` on the organization. The two can deadlock, and Postgres stops one side.
  - The admin refuses to change the `user` or the `organization` of a member with a live subscription (#2153). It reads
    the subscriptions in a new query after the member row lock, because one can commit before that lock.
  - Accepted limit: a subscribe that runs at the same time and is not committed yet is not visible to that check. A
    subscribe takes the advisory lock `lock_register_transfer`. The admin does not take it: an ONLINE checkout holds it
    during its Stripe calls, and the organization page would wait for it with the organization lock held.
- An admin delete of members (#2152: the delete page, the delete checkbox of the organization page, the bulk delete) uses
  `member_status.remove_members`. It locks the live subscriptions of all the members in one query (pk order), then the
  member rows (pk order), then calls `remove_member` for each, in the same order, which locks the `MembershipRecord`.
  The organization page also holds the organization lock. A member whose user or organization changed between the
  load and the lock is refused: its subscriptions are not locked, and a lock on them now would invert the order.
  - The organization page removes the ticked rows before it saves the edited ones, so an edited row can take the user of a
    removed one. It uses the stored user, because Django copies the posted user into the instance of a ticked row too.
    Errors of a ticked row go in the `clean()` of the formset: Django drops the errors of its form.
  - The Stripe cancels run after the commit, one by one, in the request. See
    [membership-subscriptions](architecture/membership-subscriptions.md#service-layer) for what retries them.
- A ban (`ban_existing_member`) and `remove_member` take the live subscriptions, then the member, then the
  `MembershipRecord` (#1653). This is the order of `record_payment`. The lock helper is `lock_live_subscriptions`.
  The waitlist cleanup of a ban locks `Event` rows, which come before `MembershipRecord`. So it runs after commit in
  its own transaction (`waitlist_service.clear_shut_out_from_waitlists_on_commit`).
- The step that ends the "yes" of a banned person (`ban_rsvps.end_yes_rsvps`) also runs after commit, in the task
  `events.end_yes_rsvps_of_banned`. It locks **all** upcoming RSVP events of the organization, not only those with a
  "yes": a "yes" that another transaction is saving is not visible yet, and `EventManager.rsvp` holds the event lock
  while it saves it. The mode is `FOR NO KEY UPDATE`, in pk order, in chunks of 50 with one transaction each. After
  the locks it reads the ban and the "yes" rows in new statements. `EventManager.rsvp` reads the ban again after its
  event lock when it claims a place. So either the RSVP commits first and the task changes it, or the RSVP is refused.
- The lock is on one account: two checkouts of the same buyer wait for each other, and so does the buyer's own
  token refresh. Checkouts of different buyers do not.
- Not serialized: tickets that a kept series pass gets later (`series_pass_holder_service.materialize_tickets` from a
  backfill or an extension). That path already holds pass and tier locks, so it cannot take the account lock, and
  an erased holder must still get these tickets. They take the holder snapshot from the pass. A materialization
  that overlaps the erasure itself can write a ticket without the snapshot; staff then see "Deleted user".
  The threaded tests are in `events/tests/test_account_erasure/test_serialization.py`.

**Organization ownership (#1669, #1668).** A user owns at most one organization, except a superuser. The service
enforces it, not the database: `organization_service.lock_user_and_check_can_own(user)` locks the user's row
`FOR NO KEY UPDATE` and then checks `owned_organizations`, so two concurrent creates cannot both pass.
`create_organization` calls it. The ownership transfer (#1668) locks the user rows first (two users in pk
order, `FOR NO KEY UPDATE`), then the `Organization` row, then the transfer row, and runs the same checks with
`ownership_transfer.check_recipient` under these locks. The user row comes before `Organization`, as in the chain
above. `confirm_account_deletion` takes the same user-row lock before its owner check, and then cancels
the open transfers of the account (`ownership_transfer_flow.cancel_for_deleted_account`). The helper also refuses
an account that is erased or waits for its deletion (403), so a create that waited for the lock cannot commit an
owner that the deletion task then cannot delete. The Django admin cannot edit `owner` of an existing organization;
a superuser uses the "Transfer ownership" view, which may give an owner a second organization. See
[Ownership transfer](architecture/ownership-transfer.md).

**Organization delete (#1797, #1799).** `organization_service.delete_organization` takes the chain locks of the
cascade with `lock_for_cascade_delete` (Organization, EventSeries and Event as parents), then reads the ticket
statuses under those locks and raises `EventHasTicketsError` while a ticket is not PENDING. The Django admin shows it as
a 403 (`PermissionDenied`) and lists such an organization as protected on the delete page. Then it locks the organization's
webhook `Destination` rows (`FOR NO KEY UPDATE`, pk order, `lock_organization_destinations`), and then it deletes.
A destination disable locks the destination row and then updates its deliveries. The cascade deletes the
deliveries first, so without the destination lock the two could deadlock. Destinations are not in the chain: take
them after the organization lock. A single delete takes no chain lock after them. The Django admin is the only
organization delete path. Its bulk delete takes the chain locks of the whole selection first (`lock_for_bulk_delete`).
Then each delete in the loop takes the Ticket, DiscountCode and Poll locks of its organization, also after the
destinations of an earlier organization. That is safe: no path holds such a row and then locks a destination.

**Membership tier delete (#1823, #1837, #1838, #1841).** `delete_membership_tier` must never open a row to every
member. A ticket tier restricted only to the deleted tier gets `sales_paused=True` and `paused_by_tier_delete=True`;
an event duplicate or a series occurrence keeps that pause on the copy (an organizer pause still resets; any save
that resumes the tier clears the marker, in `TicketTier.save`). A poll side (vote or results) that is MEMBERS_ONLY and limited only
to the deleted tier becomes STAFF_ONLY. `events` never imports `polls`: polls registers a participant
(`register_tier_delete_participant`, from `PollsConfig.ready`) with a `lock` and a `narrow` step.

Lock order, in one transaction:

1. The linked `TicketTier` rows (`FOR NO KEY UPDATE`, pk order).
2. The participants' rows: the linked `Poll` rows (`FOR NO KEY UPDATE`, pk order).
   Then the other rows the cascade writes, `NOWAIT`: the ticket tiers that grant the tier (`FOR NO KEY UPDATE`;
   a free checkout holds one and inserts a record at the tier) and the tier's tokens (`FOR UPDATE`; a claim holds one
   and inserts a member at the tier). A deadlock Postgres breaks (40P01) also gives the 409 retry.
3. The register reopen: the `OrganizationMember` rows at the tier, then every `MembershipRecord` at the tier (open
   or closed: the `SET_NULL` cascade updates them all), pk order.
4. The `MembershipTier` row (`FOR UPDATE`).
5. `NOWAIT` only: the granting ticket tiers and tokens again (one committed after their first lock cannot
   escape), the members and records again (#1841), then the tier's subscription plans. A tier deleted meanwhile
   gives the 409.

The tier row comes after 1 to 3 because a writer that links the tier holds a `TicketTier`, `Poll` or
`OrganizationMember` lock and takes `KEY SHARE` on the tier row at commit (deferred foreign keys). Event and
organization deletes take `Poll` after their ticket tiers and before members, and no path locks a `Poll` and then a
ticket tier, member or record. Once the tier row is locked, no new link to it can commit, so the second register
pass finds every member and record that reached the tier after the first one. From the tier lock on, the delete
never waits for a lock: a busy row (55P03) gives the 409 retry. A waiting second pass would deadlock, for example
with a member reactivation at the tier that holds the member row and needs the tier row at commit. The plans are
locked for the same reason: a checkout holds a plan row and needs the tier row at commit. After the tier lock the
delete reads the ticket tier and poll links again; a link that committed after the first read gives the 409 retry.
The copy paths must not pair an old state with an emptied tier set: `duplicate_event` reads each tier's pause
flags and its membership tier ids in one statement (`ArrayAgg`), and `duplicate_poll` reads the template poll under
its row lock (`FOR NO KEY UPDATE`), which the delete takes before it narrows the poll. It locks the poll's event
first, in the order of an event delete (Event, then its polls). An event copy that links a tier deleted meanwhile
answers 409 and writes nothing (#1867). A poll copy fails its foreign key at commit and writes nothing.
The cascade's `SET_NULL` is a predicate `UPDATE ... WHERE tier_id IN (...)`, so it does not overwrite a member that
a writer moved away meanwhile; keep it that way (never evaluate `tier.members` into the collector).

The admin bulk delete runs one delete per tier in one transaction, so each run holds the earlier tier rows. It
first locks, for the whole selection, steps 1 to 3 (`lock_membership_tiers_for_bulk_delete`), then runs each delete
with `nowait=True`: every lock after the first tier row is `NOWAIT`. The admin also lists a tier with applications
or subscriptions as protected (`refused_membership_tiers`, #1840), so Django refuses it before it logs the delete.
The bulk action is the admin's own `_delete_selected_tiers`: Django's `delete_selected` logs and counts the whole
selection before the deletes, so a tier refused later (NOWAIT, or a subscription made meanwhile) would still be
logged. `delete_tiers` writes each log entry in the savepoint of its delete and counts only the deleted tiers. The
single delete view does the same in `delete_model` (`log_deletions` is a no-op), and `response_delete` skips
Django's success message after a refusal.
Known gap: an organization delete at the same moment as a tier delete of the same organization can still deadlock
(Postgres detects it; superuser-only path).

**Series pass coverage (#1618).** A new tier link and a change that breaks the coverage rule take a lock on the
same row, `FOR NO KEY UPDATE`, so the second one waits and then reads the committed state of the first:

- `series_pass_admin_service.add_tier_links` calls `lock_for_tier_links`: the pass, then the tiers (pk order), then the
  events (pk order). It reads the pass rule again after the lock, and runs the coverage gate on the locked events.
- A change locks its own row when the change is found, before it reads the links (`events.utils.coverage_lock`):
  the event for `event_type`, `event_series` or `requires_ticket` (#1598, #1600), and the pass for a changed
  purchase rule (#1332) or currency. A stricter tier rule (#1341) locks the passes that cover the tier and then the
  tier, so it also serializes with a looser rule of such a pass. Outside an atomic block the helper does nothing.
- One exception to the order: a pass that a new link adds while a tier change waits for the tier lock. The tier
  change reads the links again after the tier lock and locks that pass then, after the tier. Postgres stops a
  deadlock with it; the rule check stays correct. The event admin change view has the same case. The API answers a
  deadlock (SQLSTATE `40P01`, any path) with a retryable 409 and the code `concurrent_change`
  (`api.exception_handlers.handle_operational_error`). Any other `OperationalError` stays a logged 500. That 500
  also rolls the request back (#1627). Ninja handles the error inside the view, so the `ATOMIC_REQUESTS` block would
  still commit. The handler calls `transaction.set_rollback(True)`. The earlier writes of the request and its
  `on_commit` callbacks are then dropped.
- The event admin change view locks only for a user with change permission on the event.
- The Django admin event change view (`EventAdmin.changeform_view`) locks the event's passes, its tiers and the
  event before it validates a submit, because the submit writes the event and then its tier inlines.
- The Django admin link forms (`SeriesPassAdmin` with its inline, and `SeriesPassTierLinkAdmin`) do the same
  (`TierLinkLockMixin` in `events/admin/series_pass.py`, #1625). The pass admin locks the pass first, then reads the
  stored links, and then locks the tier and the event of each new or changed inline row. Every writer that creates
  or repoints a link locks the pass, so no link of the pass moves meanwhile; a delete can still remove one, and the
  formset then reports it. An unchanged row needs no lock, so a name-only edit locks only the pass. The `DELETE`
  value is not trusted, because Django decides it. The link admin locks the posted and the stored pass, tier and
  event. Only UUID values count, and only with add or change permission. The lock wraps the whole `changeform_view`,
  so it holds to the commit also without `ATOMIC_REQUESTS`: the admin opens its own transaction inside
  `changeform_view`, after a lock taken before it. `SeriesPassTierLink.clean` runs the coverage gate for a new or
  changed link (#1617), so the admin forms apply it too.
- `update_event` saves the event (which locks the event row) before it creates the new links, so it calls
  `lock_for_tier_links` for the passes and tiers of `series_pass_links` before the save.
- The threaded tests are in `events/tests/test_series_pass/test_coverage_lock_race_1618.py`.

**`Organization` and `EventSeries` (image files and recurrence).** They sit immediately before `Event`:
`Organization` → `EventSeries` → `Event`. In the paths below, these row locks are `FOR NO KEY UPDATE`, so the
deferred foreign-key checks of other transactions (`FOR KEY SHARE` at commit) are not blocked. Some other paths
(the custom-domain, contact and membership services) still lock `Organization` with a plain `FOR UPDATE`.

- Recurrence (`recurrence_service.generate_series_events`, `cancel_occurrence`) locks the series, then the template
  (`duplicate_event`) or an occurrence. `cancel_occurrence` reads the status of the occurrence under that lock.
- Org visibility (#1882, `events/service/org_visibility.py`). A path that can make an event need a more visible
  organization takes `lock_organization` (`FOR NO KEY UPDATE`) first, then its series and event locks, then checks
  under the event lock. The request alone decides whether the lock is needed: `update_status` to OPEN or CLOSED
  (Organization → Event), `create_event` with a live status (tiers → Organization → venue), `update_event` with
  `visibility`, `start` or `end` in the body (tiers → Organization → EventSeries → Event → venue),
  `generate_series_events` for an auto-publishing series and `update_template` that propagates `visibility`
  (Organization → EventSeries → template → occurrences, locked `FOR NO KEY UPDATE` before the check → venues).
  An `update_template` that propagates `check_in_lead_minutes` or `waitlist_open` locks the occurrences in the same way, in pk order (#1996, #1803). When the waitlist closes, it then ends the pending offers under the event locks.
  The admin's bulk open and close actions lock the organization before their event row. The event admin change
  view locks it after the tiers and before the series and the event; the add form locks it in `clean()`. The form
  refuses instead of raising the organization.
  The org edit (`update_organization`, the admin form) locks the organization `FOR NO KEY UPDATE` and then counts the live
  events without a lock, so a publish and a lowering serialize on the org row. The attendee-count task
  (`build_attendee_visibility_flags`) locks only the event row (`of=("self",)`): it joins the organization, and
  locking that row after the event would invert this order. `EventSeries.Meta.ordering` joins the organization, so a
  series lock without `of=("self",)` also locks the organization row in the same scan; every series lock uses
  `of=("self",)`.
- Tickets and RSVPs that staff give out (`events/service/ways_in.py`) check the event under its row lock, so a cancel
  either commits first and is seen, or waits. `box_office.sell` takes the event `FOR NO KEY UPDATE` after the tier
  and before the seat, also for an event without a capacity. `rsvp_admin_service.upsert_rsvp` and `update_rsvp` take
  it first; `update_rsvp` then reads the RSVP again. The mode matters: `apply_overrides` holds seats and takes
  `FOR KEY SHARE` on the event at its commit. For an event with a capacity, `assert_event_capacity` still takes
  `FOR UPDATE` after that.
- A series delete (`EventSeries.delete`) locks the series, then its events, and only then updates the series' unique
  `template_event`/`recurrence_rule` columns (that `UPDATE` takes `FOR UPDATE`). An organization delete locks the
  organization, then its series, then its events.
- The cascade deletes (event, ticket tier, event series, and the admin organization delete) take their locks in
  the global order before the model `delete()`, with `pending_checkout.lock_for_cascade_delete` (#1538):
  `Payment` → `SeriesPass` (series and organization deletes) → every `TicketTier` in scope → `Organization`
  → `EventSeries` (`FOR NO KEY UPDATE`: an event duplicate inserts a copy that references them while it holds
  its template event) → `Event` (`FOR UPDATE`, because the row is deleted) → `SeriesPass` and `TicketTier`
  again → `Payment` again → `Ticket` → `DiscountCode`. A series pass extension or backfill locks the tier and
  then the event, so it and a delete of that event serialize on the tier: the delete sees the new ticket, or
  the extension sees the event gone and skips it. The three second locks (`SeriesPass`, `TicketTier`,
  `Payment`) are the exceptions to the global order, but only for a row that committed between the first
  lock of its model and the second one (see
  [Deletes that cascade pending checkouts](#deletes-that-cascade-pending-checkouts-1490)).
- Account deletion and erasure hold the account row: the erase-in-place path holds it already, and the `pre_delete`
  receiver of `user.delete()` locks it (`FOR NO KEY UPDATE`) first. Then they lock the `Organization` rows of the
  account's blacklist entries (pk order, `lock_organization_for_staff_changes`) to keep the entries as unlinked
  entries. The entry also keeps the email, phone number and Telegram username that the account has at that time, so the
  detach runs before the erase path anonymises the account. A bulk delete of several accounts takes these locks account by
  account.
- The image-path locks (`common/thumbnails`: upload, derived-path write, image delete, admin image change) take one
  row of one model and change only image columns. The malware quarantine (`files.detach_image_everywhere`) locks
  every row that names a flagged image, model by model in this order (`RevelUser`, `Organization`, `EventSeries`,
  `Event`, then the rest) and in pk order within a model. An admin change form keeps that lock until the form saves,
  including its inlines. The path-level advisory locks (`common.thumbnails.files.lock_image_paths`) come last: no
  row lock is taken after a path lock (the reference check after them only reads).

**Ticket-ownership lemma.** Every transaction that touches an existing ticket that has a `Payment`
locks that `Payment` first. So, once a transaction holds the `Payment`, no other path can cancel,
activate or release that ticket. A path may trust the ticket status only when it reads it in a
statement that starts **after** it holds the `Payment` lock, and never from the locking statement
itself (for example through `select_related("ticket")`).
Under READ COMMITTED, a statement that waited for a row lock is re-checked only if the locked row
changed. A cancel locks the `Payment` but updates only the `Ticket`, `TicketTier` and
`DiscountCode`, so the waiting statement would keep the old ticket state. Re-check `CHECKED_IN`
after the ticket lock.

Paths that follow the lemma: user cancel (`cancel_ticket_by_user`), organizer cancel
(`admin_cancel_ticket`), offline cancel (`cancel_offline_ticket`), offline refund
(`mark_offline_ticket_refunded`), offline payment confirm and unconfirm (`confirm_ticket_payment`,
`unconfirm_ticket_payment`), check-in (`check_in_ticket`), the event-cancel sweep
(`refund_one_cancelled_event_ticket`), series-pass cancel (`cancel_held_pass`), the
`checkout.session.completed`, `payment_intent.canceled` and `charge.refunded` webhooks, and the
reclaim routes (`cleanup_expired_payments`, `cancel_pending_checkout`, `release_uses_of_pending_tickets`).

Rules for new code:

- Lock `Payment` rows with `select_for_update(of=("self",))` and `.order_by("pk")`.
- Lock tiers and then tickets with `ticket_service.lock_tier_then_ticket(queryset)`. It uses
  `of=("self",)` and pk order, and it reads the tickets again under the lock.
- Do not use `select_for_update()` without `of=` on a query with `select_related`. Postgres then
  locks every joined row (`Ticket`, `Event`, `Organization`).
- Do not read a ticket from `select_related("ticket")` on an unlocked `Payment` query and then
  write it. Read it again under its lock.

`ticket_number_service.assign_ticket_numbers` locks the issued tickets and then the
organization's `TicketNumberSequence`, and the sequence lock is held until commit. So
any path that also locks tiers must lock them **before** it issues (numbers) tickets, and bulk
issuers call `day_membership_service.on_tickets_issued` **before** `assign_ticket_numbers`
(the `post_save` receivers run in that order too).
Checkout already does (`create_batch` locks tiers, then writes tickets). The two series-pass
activations (`confirm_held_pass_payment` and the Stripe `checkout.session.completed` handler) lock
the tiers and events of the backfill and of the pending tickets together, before the backfill (below).

A path that issues tickets **in several steps** first takes all its tier and event locks with
`ticket_number_service.lock_parents_before_issue` (#2072): the `TicketTier` rows (`FOR KEY SHARE`), then the `Event`
rows (`FOR NO KEY UPDATE`), both in pk order, before the `Ticket` locks and before the first number. The two paths are
the `checkout.session.completed` handler and `confirm_held_pass_payment`. Both call it through
`series_pass_holder_service.lock_before_activation`, before the backfill of a pass, because the backfill numbers
tickets. With a pass, that function first locks the `SeriesPass` row (then no link can be added), and it includes the
tiers and events of the links to backfill. If there are such links, all the tiers are locked `FOR UPDATE`, the mode
of the backfill, so no tier lock is raised later. There are two reasons for the early locks:

- The receivers keep the order for one ticket only. The second ticket would lock its event for the day membership
  after the first ticket took the sequence.
- An issued ticket is updated twice in one transaction (status, then number). At the second update Postgres queues
  the foreign-key checks of the row again, although no key changed, because this transaction wrote the old version.
  At the commit they take `KEY SHARE` on the tier and the event, while the sequence is still held. A checkout
  locks tier, event and sequence in that order `FOR UPDATE`, so the two could wait on each other.

For the same reason the day-membership grant locks the event `FOR NO KEY UPDATE`, which does not block `KEY SHARE`.

`DiscountCode` rows are locked **after the tiers**: `apply_discount` runs after the tier lock and
the ticket inserts in checkout, so every path that gives uses back
(`discount_code_service.release_discount_uses`: cancel/expiry of an unfinished checkout) must lock
the codes only after the tiers it touches, in pk order. Derive the ids only after the Payment rows
(batch routes) or the ticket row (single cancel) are locked, filtered to PENDING tickets. The
cascade-delete helper `release_uses_of_pending_tickets`
locks Payment, then TicketTier, then the candidate Ticket rows (pk order), re-queries which are
still PENDING, and only then releases. Call it once after the whole tier loop (as
`handle_payment_intent_canceled` does) rather than interleaved per ticket.

Don't do network I/O after numbering: the per-org sequence lock serializes ticket
issuance for that organization until the transaction commits.

## Group tickets: money is on the lead (#1770)

A group ticket is N `Ticket` rows with one `group_id` (the lead's id). See
[Group Tickets](architecture/group-tickets.md).

- The user sees the group as ONE ticket. A new controller, schema or notification that lists tickets for a person must use `Ticket.objects.user_facing()`. A counting path (capacity, `quantity_sold`, waitlist, `attendee_count`) must not.
- A new response schema takes `group_size` and `group_members` from `with_group_members()`. Never expose `group_id`.
- Check-in works on the lead: a companion id is redirected to the lead, and the lead's check-in writes every member under `lock_group`.

- Every money reader uses the lead: refund, revenue, invoice, credit note, discount use.
- A new money path must resolve `ticket_group.lead_of(ticket)` first. A companion has no money.
- A non-online companion is `0.00` and is stamped (`should_stamp_price_paid`), so a NULL never makes the tier price count once per person.
- Online checkout (`_online_checkout`) never stamps `price_paid` (the permanent online carve-out): every member keeps NULL, and its `Payment.amount` (`0.00` for a companion) is the money record.
  An online cart that the buyer's discount code or PWYC amount brings to zero goes to `_free_checkout` instead: every member is stamped `0.00` and no `Payment` is written.
- A new ticket-cancel path must cascade with `ticket_group.cancel_companions` under the group lock (`ticket_group.lock_group`), before the lead's save.
- The group lock follows the global order: `Payment` rows of all members, then `TicketTier`, then `Ticket` rows of all members, each in pk order.

## Checkboxes: the text comes from the server (#2071)

See [Checkboxes](architecture/checkboxes.md).

- A new path that sells a ticket or records a "yes" for the person themselves must call `checkbox_service.check_answers` on the locked rows and store the result with `record_acceptance`. Without answers a required box refuses: that is the safe default.
- Never build a stored answer from request text. The request has only ids and ticks.
- `Event.checkboxes`, `TicketTier.checkboxes` and `MembershipRecord.accepted_checkboxes` can be long. A query for a list must `defer` them, also through a join. Do not save an instance that was loaded without them: `clean()` reads the column.
- Insert `CheckboxText` rows in id order (`store_shown_texts`), so that two checkouts cannot deadlock on the unique index.
- A bulk writer of tickets sets `checkbox_acceptance` before `bulk_create`: `on_tickets_issued` copies the answers from it to the member register.

## The buyer's note and the guest's pronouns on a ticket (#2116, #2117)

- `Ticket.note` is the same on every ticket of a purchase. The switch is `Event.accept_rsvp_notes`, as for an RSVP:
  a request with a note gets 400 when it is off, and a guest confirmation drops the note.
- The limit is 200 characters (`TICKET_NOTE_MAX_LENGTH`). An RSVP note has 500.
- `Ticket.guest_pronouns` is on one ticket at most. No row marks the ticket of the buyer, so
  `service/guest_pronouns.py` picks it at the request: the first ticket that is not for another person, is not a
  companion in a group ticket, and has no name or the name that the guest typed. If all tickets
  name other people, no ticket gets the pronouns.
- A rename to a different name clears the pronouns on the ticket.
- Staff read both in the ticket list and in the attendee export. They are null on the single-ticket GET, which the
  door scanner reads, and for OAuth app tokens.
- The emailed link of a guest cart carries the note, and the token has a limit of 4096 characters. So
  `service/guest_tokens.py` writes non-ASCII text as UTF-8. The default JSON encoder escapes it, and then a note of
  200 emoji is too long for the link even with one ticket.

## Questionnaire answers of guests (#2118)

A guest can answer the admission questionnaires of an event without an account when `can_attend_without_login` and
`accept_guest_questionnaires` are on. The code is in `events/service/guest_questionnaires.py` (the flow),
`guest_answers_store.py` (Redis, locks, email limit) and `guest_answers_tokens.py` (the two links).

- **The request writes nothing to the database.** The answers wait 24 h in the cache under a random id of the request
  (`batch`), never under the address. A flush of the cache loses them, and the click then answers `guest_questionnaires_expired`.
- **The click makes everything in one transaction:** the guest account and all submissions, or nothing. It
  uses the token last. A refusal leaves the link and the waiting answers as they were. The switches, the file rule and the
  deadline are checked again, and the event must be visible to the guest as to an account: no draft, and no ban in the
  organization. A ban shows only here, never at the request.
- **The click reads the invitation link and does not claim it.** The RSVP or the ticket claims it, so a link with one use
  covers both. Its visibility and its waiver of the deadline count only while it is valid. The answer returns the token
  (`event_token`) to the page while the pending answers exist. Never log it.
- **The confirmation token** is a JWT of its own type with the event and the `batch`. It has no address and no user id.
- **The delete link** is signed and has no expiry. It uses the key list of the unsubscribe links, so it outlives a rotation
  of `SECRET_KEY`. `batch` is in
  `QuestionnaireSubmission.metadata["guest_batch"]`. While a submission of the request
  exists, the link covers every final submission of that person for that questionnaire, later ones too, in the scope of
  `per_event`. After that, later answers have only their own link. It also works after the event is deleted and after the
  guest becomes an account.
- **A rejected submission is not deleted.** Its answers, score, comments and evaluation data go, and
  `metadata["answers_deleted"]` is set. The row and the verdict stay, so `max_attempts` and `can_retake_after` still count
  (owner decision). The evaluator locks the submission before it writes and stops when the answers are gone. Staff
  cannot evaluate it either.
- **An anonymous RSVP or checkout does not depend on the stored answers.** `StoredAnswers` says what the eligibility check
  does with them: `DEFER` (the click checks them), `IGNORE` (the person counts as not answered) or `READ`. An online
  cart is `DEFER` when it confirms first (see below), else `IGNORE`: a paid cart then has no email click (a cart that the buyer brings to zero still has one). Every new anonymous caller of `EventManager` must choose one.
- **The result email of an approved guest carries the invitation link**, so a private event or tier opens. `EventQuestionnaireSubmission.guest_link` keeps the
  link of the request. The email adds it as `?et=` while it is valid, when the email is made (plain text, no foreign key: staff can delete the link at any moment). It is a secret: the stored link is in no
  API response, export, log or notification context, and the delete link removes it too. Only the answer of the confirmation
  has the token of the request (`event_token`), in a success and in some refusals.
- **A guest RSVP or checkout that gets the email only tries the claim of the link**, on every event, in an `atomic()` block that it rolls back
  (a manual savepoint would keep the queued notice). The
  emailed token carries the link and the click claims it. So a refused click costs no use, and a request
  that nobody confirms costs none either. The click checks again that the guest can see the event and the tiers. A click takes a use only when the link gives the person something new (`_merge_into_existing`), and the first such click gets the last use. A paid online cart that reserves in the request claims the link there. A token without a link (from before this rule) finds the invitation that its request stored.
- **An online cart that needs a questionnaire confirms first.** The request checks the cart and reserves nothing. The
  click reserves, and the page then calls the checkout-session route, only when `requires_payment` is true. For a zero
  total, the click issues the tickets and there is no reservation.
  - `guest.cart_needs_confirmation` makes the choice from the event and the link of the request, never from the
    typed address. A person whose own invitation waives the questionnaire thus confirms too.
  - `BatchTicketService(confirms_first=True)` goes with `DEFER`: `create_batch` then always signals, also when a tier
    becomes online before the lock. It does not count what the address holds and does not call VIES.
  - `guest_cart_store.py` keeps the cart and the billing data in the cache for one hour, and the token has only a key. So a
    cart of any size fits in the link.
  - The reservation id is a keyed hash of the `jti` of the token. A repeated click finds the live `Payment` rows and returns the same
    reservation. The order at the click is: VIES, the account row, a second look for the reservation, the link, the
    eligibility, `create_batch`, the use of the token.
  - A used link answers the same before and after its hour: the reservation while it can be paid, else a 401 when this
    link gave a ticket that is still valid. All other cases are `guest_cart_expired` (400): a retry cannot help. An expired
    link never reserves or issues anything.
  - `guest_cart_store.has_ticket` looks only at what this link gave: the `Payment` rows of its reservation, or, for a cart
    without a payment, the ticket ids that the click keeps in the cache for 30 days. Other tickets of the guest do not count. It does not
    use the blacklist, because `flush_expired_tokens` deletes the entry of an expired token each hour.
- **Locks.** Advisory locks of class `7314005`: the `batch`, then the address. Then the `RevelUser` row and the
  submission locks (class `7314003`) in the order of the questionnaire ids. The delete takes the
  `batch`, the submission locks in the same order, then the submission rows in pk order, and then the result notices in pk
  order. The result notice is stored under the submission row, and its dispatch locks only the notice.

## Row locks across Stripe calls (refund paths)

Unlike the reserve/session split above, the single-refund paths deliberately do **not**
split the request. `refund_service.issue_refund` — and every caller: the organizer refund
endpoint (`refund_ticket_payment` → `issue_refund_for_ticket`), cancel-with-refund
(`admin_cancel_ticket`), user self-cancel (`cancellation_service.cancel_ticket_by_user` →
`_refund_if_required`), the event-cancel sweep and series-pass cancel
(`series_pass_cancellation_service.cancel_held_pass`, looping per ticket) — calls `stripe.Refund.create`
inside a transaction (the `ATOMIC_REQUESTS` transaction for request paths). That is accepted
for one reason: the locked rows are small and belong to one payment.

**The rule.** Across a Stripe call, hold only:

- the `Payment` row (`select_for_update(of=("self",))`, pk order),
- its new `Refund` rows,
- the `HeldSeriesPass` row (series-pass cancel only).

Never hold a `TicketTier`, `SeriesPass`, `Event`, `Organization` or `Ticket` row across the call.
`issue_refund` locks with `of=("self",)`, so Postgres does not lock the joined `Ticket`, `Event` and
`Organization`. Each cancel path does its work in two steps:

1. Lock the `Payment` (and `HeldSeriesPass`). Read the ticket status. Call Stripe.
2. After Stripe returns, lock the `SeriesPass`, the tiers and the tickets
   (`ticket_service.lock_tier_then_ticket`). Check the state again. Change the status and
   release capacity (`quantity_sold__gt=0` and `F() - 1`).

**If step 2 finds the ticket changed** (for example a check-in during the Stripe call), two paths
handle it, in different ways. Do not try to undo the Stripe refund in either: the
`charge.refunded` webhook later records it as refunded-not-cancelled.

- `cancel_ticket_by_user`: step 2 runs in a savepoint. On a changed ticket the savepoint rolls
  back, the `Refund` row stays, and the path logs the structlog warning
  `cancel_rolled_back_after_refund`. On any other error in step 2 it logs the same warning and
  re-raises, so the whole transaction rolls back. A retry replays the same idempotency key.
- `cancel_held_pass`: no savepoint. A ticket that changed during the Stripe call is left as it
  is, the warning is logged, and the other tickets still cancel. Any other error rolls back the
  whole transaction, with no log.

`admin_cancel_ticket` holds the Payment lock throughout. The ticket cannot change under it after
the refund, because every writer that sets a ticket to CANCELLED takes the Payment lock first.
The event-cancel sweep refunds and cancels in separate transactions.

**Series-pass session expiry.** `cancel_held_pass` calls `stripe.checkout.Session.expire` right
after it locks the `HeldSeriesPass`, before the `SeriesPass`, tier and ticket locks. Only the
`Payment` and `HeldSeriesPass` rows are locked then, so the rule above allows the call. It runs
inside the transaction, not in `on_commit`: a failed earlier `on_commit` callback would skip it
and leave the session payable. `_expire_stripe_session` logs Stripe errors and does not raise.

**Why a refund in a transaction is acceptable.** The idempotency key
(`refund:{payment.pk}:{sequence}:{amount}`) is deterministic per attempt, so a retry after a
post-Stripe DB failure (rollback) replays the same key and gets back the same Stripe refund
object instead of double-refunding. The `charge.refunded` webhook self-heals a lost
response regardless of whether a retry ever happens — it moves a `Refund` row PENDING → SUCCEEDED
(or → FAILED) via the `refund_id` metadata, according to the Stripe refund status, and it never
re-cancels or re-decrements. The blast radius of
one slow Stripe call is one payment intent. The worst realistic collision is that intent's own
`charge.refunded` webhook delivery blocking for one round-trip behind the request that issued the
refund — and Stripe retries webhook deliveries, so a blocked delivery is not lost, only delayed.

**Refund status and the row lock (#1507).** The refund webhooks (`charge.refunded`, `refund.updated`,
`refund.failed`) lock the intent's `Payment` rows with `select_for_update(of=("self",))` and
`.order_by("pk")`, and nothing else. A `refund.*` event carries the refund object, so that handler makes
no outbound Stripe call at all. A `Refund` row moves only forward: PENDING → SUCCEEDED, and PENDING or
SUCCEEDED → FAILED. FAILED is final, so a stale or reordered event cannot undo a later one. A late
failure of a SUCCEEDED row sets the `Payment` back from REFUNDED to SUCCEEDED with a queryset
`update()`. Do not use `save()` for that move: the `Payment` signal would send the buyer a payment
confirmation. The forward move (to REFUNDED) uses `save()` on purpose, because it sends the buyer
the "refunded" email. The membership handler (`_handle_subscription_refund_object`) locks the `MembershipPayment`
first and lists the charge's refunds **under** that lock, like the `charge.refunded` membership path. A failure
that commits meanwhile waits for the lock, so the list is never older than the last committed failure. The cost
is one Stripe call while one `MembershipPayment` row is locked.

**Refund of a removed ticket.** An account deletion removes a cancelled ticket with its `Payment` and `Refund` rows,
and Stripe can settle the refund later. A refund that Revel creates for a ticket names that ticket in the metadata (`ticket_id`,
`refund_id`, `source`). When that ticket does not exist, the webhook applies the refund to the sale record
(`sale_record_refunds`, #2099) and matches it to no other `Payment` of the intent. Without a record (a deletion before
#2099), it changes no row. When the refund failed, it logs the ERROR `removed_ticket_refund_failed` (ids only) and
sends `REFUND_FAILED` to the owner and the staff with `manage_tickets`, without an event or a buyer. The Stripe
account of the event gives the organization. A refund made in the Stripe Dashboard, which includes every membership
refund, has no such metadata. A record finds it by its Stripe id, or as the refund of its payment intent, and the same
notice goes out when it fails. Without a record, its failure shows only in Stripe.

On the webhook side, `stripe_webhook_refunds`'s `_resolve_refunds` (the `Refund.list` fallback for
API versions where `charge.refunded` doesn't embed the refunds list) is called **before** any
`Payment.select_for_update()` — the call site's own comment states why: holding the lock
across that outbound call "would block concurrent user-initiated cancels
(`cancellation_service` locks the same Payment rows) for its duration." The advisory balance
preview (`build_event_refund_preview`, which calls `stripe.Balance.retrieve`) takes no row
locks at all — it is read-only and racy by design.

**Unpaid reservations of a cancelled event.** `events/service/reservation_release.py` cancels them. A cancel with
refunds does it in the refund sweep. Every other cancel queues `events.release_unpaid_reservations` after commit, which
starts one `events.release_unpaid_reservation` job for each `PENDING` ticket (offline ones too). A repeated cancel call
queues it again, so a lost run can be repeated. The job does nothing when the event is no longer `CANCELLED`.

- Lock order of a release: all `Payment` rows of the reservation (pk order), `HeldSeriesPass`, `SeriesPass` (only when
  the pass ends), `TicketTier`, `Ticket`, `DiscountCode`. All rows of the reservation are locked, so two jobs of one
  batch run one after the other and the second one sees what the first one released.
- The ticket becomes `CANCELLED` and its place and discount use go back. A `PENDING` payment becomes `FAILED`. The row
  stays, so a payment that still arrives is a late payment (below) and is refunded. The `CANCELLED` ticket stays too,
  so an event whose only tickets were unpaid cannot be deleted after a cancel, with or without refunds
  (`refuse_delete_with_sold_tickets`, 409).
- The expiry sweep and a buyer's cancel delete only `PENDING` rows. When only released (`FAILED`) rows are left and the
  session charged more than they record, the whole charge is refunded as for a session with no rows
  (`only_released_rows_are_left`). The incident log, the alert and the manual refund after a lost dispatch are the same
  too (#1489, below).
- A `PENDING` pass ends when all its tickets are `CANCELLED`. It ends after the ticket lock, because a check-in locks
  only the tier and the ticket.
- The Stripe session is expired after commit (best effort) when none of its rows can be paid any more. A session of a
  pass with other live events stays open; when it is paid in full, the share of the cancelled event is refunded.
- `checkout.session.completed` can arrive before the job. The handler reads the ticket and event statuses once, after
  the `Payment` lock. It releases a `PENDING` ticket of a `CANCELLED` event itself, in the same transaction that
  records the late payment. For this it locks, after `HeldSeriesPass`, the `SeriesPass` rows and then, in one pk-ordered
  pass, every tier that the release and the pass activation need. `add_tier_links` locks the `SeriesPass` first, so the
  set of tiers cannot change. A pass with no ticket left to confirm is cancelled and not activated.
- The offline confirmation of a pass can also run before the job. `release_cancelled_events_of_pass` releases the
  tickets of cancelled events first. It locks the `SeriesPass` and the tiers as above; an offline pass has no `Payment`
  rows. The activation backfill then locks the `Event` rows of later linked events, so here `Ticket` comes before
  `Event`. This is safe: the pass has no ticket for those events yet, and their tiers are already locked.

**The check before the payment link.** `create_batch_session` and `create_series_pass_session` lock the `Payment` rows
in pk order (`claim_reservation_hold`), then call `assert_reservation_payable`: 404 when an event of
the reservation is cancelled, or when the buyer is banned (`is_shut_out`). `resume_pending_checkout` does the same check.
A new blacklist entry or a member set to `BANNED` queues `events.expire_checkouts_of_banned_buyers`. That job locks the
pending `Payment` rows of these buyers without a filter on the session id, so it waits for a session step in flight. It
reads the session ids, commits, and then expires the sessions. The rows stay `PENDING` for the expiry sweep. A payment
that arrives anyway is confirmed, and staff get `staff_banned_buyer_paid`.

**Late payments (#1459).** A payment that completes after its ticket was cancelled keeps the ticket
`CANCELLED`. The `checkout.session.completed` handler marks the payment "refund due" (`SUCCEEDED`,
`refund_status` `PENDING`, no live `Refund` row) with a queryset update, so no payment confirmation is
sent, and logs `stripe_session_completed_cancelled_ticket_refund_due`. After commit it queues
`events.refund_late_payment`, which re-checks the marker and the cancelled ticket under the Payment
lock and refunds the full amount with `source=late_payment` (the platform fee is kept). The credit note
follows from the `charge.refunded` webhook, also for series passes. When the refund is processed
before the invoice exists, the invoice task credits it if the invoice (or the skipped-invoice record)
shows the payment (#1484). A late payment is refunded in full. The payment becomes `REFUNDED` only when the
`charge.refunded` webhook processes the refund. If that happens before the invoice task reads the
payments, the payment is not invoiced, and it gets no invoice and no credit note. Otherwise it is
invoiced, and the credit note follows. `cleanup_expired_payments`
re-queues a marker older than 10 minutes. A transient Stripe error (connection, rate limit, 5xx)
keeps the marker, so the sweep retries, for up to 6 hours. Any other Stripe failure, or a transient
one after 6 hours, leaves a `FAILED` `Refund` row, `refund_status` `FAILED` and the error log
`late_payment_refund_failed`, which needs an alert. A refund that the organizer issues by hand, also a
partial one, ends the automatic refund: the organizer took over the payment.

**Completed sessions with no Payment rows (#1489).** A `checkout.session.completed` for a charged
session with no `Payment` rows (deleted with the account or the event, or swept) still logs the ERROR
`stripe_session_paid_without_payments`, now with `organization_id` and `refund_eligible`. When the
session is a Revel ticket or series-pass checkout with a payment intent, the handler queues
`events.refund_orphaned_checkout_session` after commit, and the on-commit callback logs
`orphaned_checkout_refund_queued`. The task holds no lock and writes no row: it refunds the full payment
intent with the idempotency key `orphaned-checkout-refund:{session_id}` (the platform fee is kept) and
the refund metadata `revel_orphaned_checkout_session={session_id}`. A transient Stripe error is retried 6
times with backoff (about one hour). A terminal error, or the last transient one, logs the ERROR
`orphaned_checkout_refund_failed`. `charge_already_refunded` is a no-op. The status of the created refund
decides the log event, at ERROR so staff see every automatic refund: `succeeded` logs
`orphaned_checkout_refunded`, `failed` or `canceled` logs `orphaned_checkout_refund_failed`, and any other
status (`pending`, `requires_action`) logs `orphaned_checkout_refund_pending`. A pending refund can fail
later (for example, when the connected account has too small a balance). Then the `refund.failed` webhook
(or `refund.updated` with status `canceled`) of a refund with that metadata, with no `Payment` row for its
payment intent, on an account of an organization, logs the ERROR `orphaned_checkout_refund_failed` with
the ids and the `failure_reason`. A refund that is already `failed` when the task gets it can log this
event twice (task and webhook); there is no marker to stop that. Only `orphaned_checkout_refund_failed`
needs an alert. After a deploy
that adds these two event types, run `provision_stripe_webhooks --sync`.
The same path takes a session with only released rows left that charged more than they record (see *Unpaid
reservations of a cancelled event* above): same logs, same task.
There is no durable marker for either case: a lost dispatch increments
`revel_orphaned_checkout_refund_dispatch_failed` and logs the ERROR
`orphaned_checkout_refund_dispatch_failed`, and staff refund by hand. The task runs in Celery, so its
failure is not a Prometheus metric (Celery exports none); it alerts through the Loki rule on its log
event. The replay path never refunds: a duplicate delivery can arrive after the rows of a confirmed sale
were deleted with the account.

**Delayed payment methods (#1661).** Checkout does not set `payment_method_types`, so an organizer can
turn on a delayed method (for example SEPA debit) in the Stripe Dashboard. For such a method,
`checkout.session.completed` arrives with `payment_status=unpaid`: the handler logs
`stripe_session_unresolved_payment` and changes nothing. The money arrives later in
`checkout.session.async_payment_succeeded`, which goes to the same completion handler (same lock order,
same orphan refund, same replay). A membership subscription checkout skips the async success: its
completion already ran the subscription handler, and `invoice.paid` activates it. `checkout.session.async_payment_failed` only logs
`stripe_session_async_payment_failed`; the expiry sweep frees the places. A success that arrives after the
sweep deleted the rows is refunded in full as an orphan (#1489). Real SEPA debit settles in days, which is
longer than the payment hold, so today it is always refunded (#1662). Pix confirms within the hold and
arrives as a `paid` completion. After a deploy that adds these event types, run
`provision_stripe_webhooks --sync`.

Organizations use Standard Connect accounts, so the Connect webhook also gets sessions that other
software created on those accounts. A session counts as Revel's only when all of these are true:

- `mode=payment` and the full metadata shape that `stripe_service.py` sets, with UUID ids (also each
  entry of the comma-separated `ticket_ids`): a ticket
  checkout has `ticket_ids`, `event_id`, `user_id` and `batch_size`; a series-pass checkout has
  `held_pass_id`, `user_id` and `ticket_ids`.
- The Stripe account belongs to an organization (`stripe_account_id` is unique, also for the platform
  account, so the account identifies at most one organization).
- When the parent row still exists (the event, or the `HeldSeriesPass`), it belongs to that
  organization. When it is gone, the account alone identifies the organization.
- The `success_url` starts with `SiteSettings.frontend_base_url` (where Revel builds every checkout
  return URL, #1153) or an active custom-domain origin of the organization. A session that fails this
  check is not refunded and logs `orphaned_checkout_refund_skipped_foreign_return_url`.

**Mitigation:** `STRIPE_HTTP_TIMEOUT_SECONDS` (`revel/settings/stripe.py`, default 15,
configured on `stripe.default_http_client` by
`common/service/stripe_config.py::configure_stripe`, which every module making an outbound
stripe-python call invokes at import) bounds stripe-python's own HTTP timeout,
which otherwise defaults to ~80s. `ATOMIC_REQUESTS` (see above) keeps the request's DB
transaction — and with it the row lock and the PgBouncer connection it's pinned to for the
transaction's lifetime (see the transaction-pooling note above) — open for as long as the
slowest outbound call inside it takes; bounding that call to 15s bounds the whole window to
15s instead of stripe-python's ~80s default.


## Stripe status writes (`apply_stripe_status`, #1681)

Every write of `stripe_charges_enabled` / `stripe_details_submitted` (webhook `account.updated`, verify endpoints,
admin actions) goes through `common.service.stripe_connect_service.apply_stripe_status`. Seeders, bootstrap
helpers and account erasure (`accounts/service/account_erasure.py`, a `RevelUser`, which has no listener) write the
fields directly and are the only exceptions. Lock order:

1. `StripeWebhookEvent` insert (webhook path only, in a savepoint).
2. The Stripe API call (`sync_account_status`). No row lock is held.
3. `Organization` `select_for_update(no_key=True, of=("self",))`, in pk order when an admin action loops.
4. `OrganizationMilestone` insert, then `OutboundEvent` insert.

The comparison of the old and new status happens under the lock in step 3, so two concurrent writers emit one
event. `RevelUser` rows are never locked here: they emit nothing.

The webhook path holds the `StripeWebhookEvent` dedup row (step 1) open while it calls Stripe (step 2). The bound on
that call is the global Stripe client timeout, `STRIPE_HTTP_TIMEOUT_SECONDS` (15 s per attempt). stripe-python
retries a failed call up to `stripe.max_network_retries` times (default 2, not changed here), so the worst case is
about 3 x 15 s plus a short back-off. There is no dedicated client. This is enough: if Stripe times out its delivery
first, it retries it. If the first attempt then
commits late, the retry finds the dedup row and is a no-op, so it emits nothing twice. If the first attempt fails,
its dedup row rolls back and the retry does the work.

## Plan row lock: FK `KEY SHARE` does not serialize inserts (#1427)

`update_plan` (currency/cadence guard) locks the plan row `FOR UPDATE` and then looks for live
subscriptions. It cannot rely on the foreign key from a concurrent `MembershipSubscription`
insert to block it: Django creates FK constraints `DEFERRABLE INITIALLY DEFERRED` on PostgreSQL,
so the `FOR KEY SHARE` that conflicts with `FOR UPDATE` is only taken at commit, after
`update_plan` has already read "no subscribers" and changed the cadence. Subscription creation
must therefore lock the plan row itself in `ensure_plan_sales_capacity`: `FOR NO KEY UPDATE` when the
plan is capped (it counts slots; it serializes capped creators and conflicts with `update_plan`'s `FOR UPDATE`, but not with the uncapped `FOR KEY SHARE`, so a plan that gains a cap mid-checkout cannot deadlock), `FOR KEY SHARE` when it is not. `KEY SHARE` locks don't conflict
with each other, so uncapped checkouts don't queue behind one another across the Checkout-session
Stripe call (held under `ATOMIC_REQUESTS`), but they conflict with `update_plan`'s `FOR UPDATE`. After taking the lock the helper refreshes the
caller's plan instance in place, so the rest of the creation uses the committed currency, cadence,
price, Stripe price and cap (the local sales-pause and active checks are not repeated after the lock: a checkout that passed them before a pause or archive committed carries on, and an archived plan's Stripe Price may then reject the session). The model-level guard in `clean()` also reads the
persisted row `FOR UPDATE`; that serializes with in-flight creations only when the save runs inside
a transaction (Django admin, `update_plan`), so shell edits need an enclosing `transaction.atomic()` to hold the lock through the write.
The threaded regression test is `events/tests/test_plan_guard_1427.py`
(`transaction=True`, two real connections).

## Model validation on save (`TimeStampedModel`, #1563)

`TimeStampedModel.save()` validates the row before it writes it:

- A full save of a fully loaded instance runs `full_clean()`.
- A save with `update_fields` runs `clean_fields()` only on the fields that it writes. `clean()`, the
  unique checks and the constraints still run on the whole row.
- A full save of an instance loaded with `.only()` or `.defer()` (#1572) checks only the loaded fields.
  `clean()` still runs. The unique and constraint checks skip the fields that were not loaded; the
  database constraint still applies, so a violation is an `IntegrityError` (500), not a 400. Then the
  fields that a check read are deferred again, and Django writes only the loaded fields and the fields
  that a save step sets. `updated_at` is written only when it was loaded, and a change that `clean()`
  makes to a field that was not loaded is not written.

So an unrelated field cannot fail a counter or status update. A cross-field rule in `clean()` that an
earlier edit broke (for example a waitlist cutoff after the event start) still blocks every save of the
row, a status change too: fix the data first. The API answers 400 with the errors keyed by field, and the
admin status actions print the field name.

`validate_image_file` does not read a file that is already in storage (a committed `FieldFile`): it was
validated at its upload. Before, every save read the file again, and a file that was missing from storage
failed every save of its row with `FileNotFoundError` (for example the attendee-count rebuild). A new
upload is always validated: the upload service validates it before it assigns it, and the field is then
in `update_fields` with an uncommitted file. A code path that writes a file to storage with
`field.save(..., save=False)` before the model save skips this validator, so do not use that for image
fields. A storage path assigned as a string is also a committed file and is trusted: write images only
through `upload_service.safe_save_uploaded_file`, and never assign a path that a caller chose.

## Optimistic concurrency (ETag / If-Match, #1777)

Two editors of one object must not overwrite each other without a warning (lost update). Every object that
more than one staff member or app can edit uses ETag / If-Match. Events are first; other objects follow in
#1778. The helpers are in `src/common/concurrency.py`.

**Version.** The ETag is `updated_at` in integer microseconds, as a strong tag (`"1733700000123456"`). There
is no version column, so no migration. Django writes an `auto_now` field only when it is in `update_fields`,
and many writers leave it out (slug, status, waitlist settings, template propagation). So a model sets
`version_exempt_fields` (a `TimeStampedModel` class attribute). Then `TimeStampedModel.save()` adds
`updated_at` to every `update_fields` save, except a save that writes only exempt fields. Event exempts
`attendee_count` and the derived image paths that the thumbnail task writes: a ticket sale or a thumbnail
must not refuse an editor's save. A model without the attribute keeps the old behaviour.

**Compare under the row lock.** The update route reads the optional `If-Match` header and gives it to the
service. The service passes it to `update_db_instance(..., if_match=...)`. That function already re-reads the
row with `select_for_update`, and it compares the tag there, before it writes. So the compare follows the
lock order: `update_event` locks the pass and tier rows of `series_pass_links` first, then the event row.
A mismatch raises `PreconditionFailedError`. The `common` handler answers 412 with
`{"detail": ..., "code": "precondition_failed"}`.

**Header rules.**

- No `If-Match` header: no check. Old clients and API tokens keep working.
- `W/` is ignored. Cloudflare changes a strong ETag to a weak one when it compresses a response.
- One trailing `-gzip`, `-zstd`, `-br` or `-deflate` is ignored. Caddy `encode` and Cloudflare add it to the ETag
  of a compressed response, so the tag a client reads from a proxied response differs from the tag the backend made.
  Our tags are digits only, so the suffix is safe to drop.
- Quoted and unquoted values, comma lists and `*` are accepted.
- `ETag` is in `CORS_EXPOSE_HEADERS` and `if-match` is in `CORS_ALLOW_HEADERS`, so a cross-origin browser
  client can read the tag and send it back.
- Every route that returns or changes the object sends the new ETag, a 204 response too. The client then
  chains a second write without a false 412. On events these are the event-admin detail, update, slug,
  schedule, FAQ, status, image upload and delete, waitlist settings and duplicate routes, and the
  organization-admin create route. A new route that changes the event must send it too. The series
  template routes (`get_series_template_event`, `generate_series_events`) do not send it yet: series
  objects follow in #1778. The event update (`PUT`), slug, schedule, FAQ, and logo and cover art upload and delete
  routes check `If-Match`.
- Series and organizations (#1801): only the series detail GET, the organization-admin detail GET and the
  two FAQ routes send the ETag, and only the FAQ routes check `If-Match`. The other series and
  organization edit routes follow in #1778.
- The body and the tag must come from the same row. A route that saves an instance it loaded without a
  lock (a partial `update_fields` save) reads the row again before it computes the tag
  (`_with_etag(event, reload=True)`). Else another editor's change between the load and the save is
  missing from the body, and the new tag would vouch for that stale body.

**MCP.** A tool whose route sends an ETag returns `version` (the tag without quotes). The `If-Match`
header parameter of a route becomes the optional tool argument `version`, and the dispatcher sends it as
`If-Match`. The dispatcher never forwards the `If-Match` of the outer `/mcp` request.

**Limits.**

- `QuerySet.update()` and `bulk_update()` skip `save()`. When such a write changes a field that an editor
  sees, also write `updated_at`. On Event there is none outside the dev seed commands.
- A row of a related table (tiers, series pass links, tags) does not change the event's version.
- Two writes in the same microsecond give the same version. This is not a practical risk.
- A full `save()` of an instance loaded with `.only()`/`.defer()` without `updated_at` does not write
  `updated_at` (see "Model validation on save"). Load `updated_at` before you save such an instance.

## Backfills and rolling deploys

A data migration that backfills a column runs once, but during a rolling deploy the old pods keep inserting rows with the column default. Put the UPDATE in a plain idempotent function that the migration calls, and run it once after the rollout (for `Ticket.unconfirmed_guest`: `manage.py backfill_unconfirmed_guest --before <ISO time with offset>`, `--dry-run` first). Set the cutoff to the moment the last old web container stopped, not a loose "rollout finished" time: until then old containers still insert unflagged rows. Make the predicate match evidence that new rows rarely carry (here, a Payment row on an unflagged guest ticket), and still run it once: a later pass gains nothing and widens the blast radius of a predicate mistake. Know the residual: a guest who confirms by email after the tier became ONLINE gets a paid reservation with Payment rows, so such a ticket created before the cutoff is flagged too.

## Migrations: expand/contract (infra#105)

The previous release must keep running on the new schema. Rollback with `revelctl rollback` is image-only by default.
The old image then runs against the database that the new release migrated. Write each migration with this in mind.

- **Drop, rename or tighten one release late.** Dropping or renaming a column or table breaks the old code.
  Tightening has the same effect: `NOT NULL`, a narrower type, or a new unique constraint. Do the change only one release
  AFTER the code stops using the old shape. Release N stops using the column. Release N+1 drops it.
- **New NOT NULL columns need `db_default`.** The old code does not know the column. Its INSERTs omit it. Without a
  database-level default, they fail. A Python-level `default=` is not enough, because the old code does not run the new model.
- **Data migrations must stay readable.** After the migration, the previous release must still read the data. If it
  cannot, the release is restore-only. Add `- **Restore-only:** <reason>` under `### Deployment` in the release section of
  `CHANGELOG.md`. See "Restore-only releases" in [CONTRIBUTING.md](https://github.com/letsrevel/revel-backend/blob/main/CONTRIBUTING.md#restore-only-releases).
  `revelctl` refuses an image-only rollback for such a release.
- **Change Celery task signatures additively.** Add new keyword arguments with defaults. Do not remove or rename
  arguments, and do not change their meaning. Messages that were queued by the old code must still run on the new code.
  The same holds the other way during a rollback.
- **A release with migrations is a minor bump.** `scripts/check_release_bump.sh` enforces this in `release-check`. Do not
  duplicate that check.

See also "Backfills and rolling deploys" above.

## Migration Squashing (one per app per PR, never hand-edit schema migrations)

Branch policy: a PR introduces at most **one schema migration per app** — iterative work
that accumulated several (tables, then a default tweak, then an `on_delete` change) gets
squashed before merge. Data migrations are the exception and stay separate: backfills and
"special" data migrations (beat-task `PeriodicTask` rows, seeded data) are hand-written by
design and must not be folded into schema migrations (`make nuke-db` preserves them for the
same reason).

**Never hand-edit a schema migration to squash it** — don't append `AddField`s to an
existing generated file or merge choices lists by hand. Hand-edited "generated" files drift
from what `makemigrations` would produce (operation ordering, fields inline in `CreateModel`
vs. trailing `AddField`s) and forfeit the guarantee that the migration is exactly the
autodetector's view of the models. Manual authorship is for data migrations only. Squash by
deleting and regenerating:

1. **Delete** the branch's schema migrations for the app (all of them, including the base
   one being squashed into).
2. **Data migrations in between?** They reference the deleted schema migration **by
   filename string** in `dependencies` (e.g. `("events",
   "0101_memberships_subscriptions_integration")`). Temporarily move them out of the
   migrations dir, regenerate with the *original* name so the reference still resolves —
   `manage.py makemigrations <app> --name <original_name>` — then move them back. Editing
   their `dependencies` line instead is acceptable (it's a data migration), but keeping the
   filename is less churn.
3. **Regenerate**: `make migrations` (or the `--name` form above). Verify with
   `makemigrations --check --dry-run` (no changes detected) and `git diff` — expect the
   squashed fields inline in `CreateModel` for new models and canonically-ordered
   `AddField`s for existing ones.
4. **Local DB bookkeeping**: if the pre-squash migrations were already applied locally,
   there is no need to roll back (the schema is identical). Remove the stale
   `django_migrations` rows for the now-deleted files with
   `manage.py migrate <app> --prune`. Any other machine that had applied them does the
   same after pulling. **Only if it had applied the whole pre-squash chain**: a DB that ran
   the base migration but not the later ones sees the regenerated base as applied and never
   gets the missing columns, and pruning does not add them. Check the old head is applied
   (`showmigrations <app>`) *before* pruning; if not, finish the old chain on the previous
   code first (or roll the app back below the base and re-migrate after pulling).

## `oauth.0001` `run_before` (a documented hand edit)

`src/oauth/migrations/0001_initial.py` carries a line the autodetector did not write:

```python
# Documented exception to "never hand-edit schema migrations" (spec §6.4): DOT's
# 0001_initial has no dependency on the swapped Application model. Re-add after any
# regeneration (make nuke-db / make restart). Guarded by oauth/tests/test_migrations.py.
run_before = [("oauth2_provider", "0001_initial")]
```

`oauth.OAuthApplication` is the swapped `OAUTH2_PROVIDER_APPLICATION_MODEL`, and
django-oauth-toolkit's own `0001_initial` creates `AccessToken`, `RefreshToken`, `IDToken` and
`Grant` with FKs pointing at it — but it declares **no dependency** on the swapped app, because
DOT cannot know which app that will be. On a from-scratch `migrate` the planner is then free to
run DOT's initial first, and the FK columns come out typed from Django's fallback rather than
from our model's **UUID** primary key. `run_before` is what forces the order.

Two consequences:

- **Re-add it after any regeneration.** `make nuke-db` and `make restart` delete and regenerate
  migrations; the line is not reproduced. So does a squash (delete the files, then
  `makemigrations oauth --name initial` so `0002_add_oauth_periodic_tasks.py`'s
  `("oauth", "0001_initial")` dependency still resolves).
- **Two tests guard it**, and both must pass against a database migrated from scratch
  (`pytest --create-db`), never an incremental one:
  `oauth/tests/test_migrations.py::test_oauth_initial_runs_before_dot_initial` reads the
  forwards plan, and `test_dot_token_tables_take_the_uuid_application_key` asks
  `information_schema` whether `application_id` is `uuid` on all four DOT token tables — which is the property the ordering exists to produce.

## Two token worlds: `blacklist_user_tokens` also revokes DOT tokens

There are two independent credential systems: ninja-jwt session tokens
(`OutstandingToken`/`BlacklistedToken`) and django-oauth-toolkit app tokens (`AccessToken`,
`RefreshToken`). `accounts.jwt.blacklist_user_tokens` invalidates **both**, and the OAuth half
is deliberately *not* gated on `oauth.utils.oauth_provider_enabled()`: the credential-presence
feature flag (ADR-0008) governs whether app tokens can be *issued*, not whether a ban is
honoured. Gating it would leave stale rows alive across a disable → ban → re-enable window, and
would make `ScopedJWTAuth`'s `user.is_active` check the only guard instead of a backstop.

Two things follow that are easy to miss:

- **The import is lazy** (`from oauth.service import token_service` inside the function) because
  `oauth` imports `accounts` — a module-level import is a circular one. `oauth` is
  unconditionally in `INSTALLED_APPS`, so the import itself is always safe.
- **The blast radius is wider than "sessions".** `accounts.service.account` calls this on email
  rotation, so changing an email address disconnects every connected app. A *global ban* goes
  further still (`global_ban_service.deactivate_user_for_ban`, deliberately not here): it also
  deactivates the OAuth applications the banned user *owns* and revokes their tokens, which cuts
  off every other user of those apps. That placement matters — doing it in
  `blacklist_user_tokens` would disconnect an app's whole user base because its developer
  changed their email address.

The return value counts session JWTs only; OAuth revocations are logged separately
(`user_oauth_credentials_revoked`) because they are a different credential with a different
lifetime and callers reading the number mean sessions. "Session JWTs" includes the refresh tokens
issued by rotation, which `accounts.service.token_refresh` records as `OutstandingToken` rows, so
the count covers refreshed sessions too (see the next section).

## Refresh rotation, lineage logout and reuse grace

`POST /api/auth/refresh` and `POST /api/auth/logout` are served by `accounts/service/token_refresh.py`,
not by ninja-jwt's stock refresh. The invariants that are easy to break:

- **Every refresh token belongs to a lineage (one login).** The lineage id is the `sid` claim, or the
  `jti` of the login's first token (which has no `sid`). Rotation stamps `sid` on what it issues and
  records the new token as an `OutstandingToken`; without that row `blacklist_user_tokens` and logout
  could not find the session.
- **The user row is locked** (`select_for_update(no_key=True)`) by rotation, grace, logout and
  `blacklist_user_tokens`. That is what stops a logout or ban from missing a token minted at the same
  instant. `NO KEY UPDATE` self-excludes but does not block inserts of rows that reference the user.
- **Reuse grace** (`REFRESH_TOKEN_REUSE_GRACE_SECONDS`, default 30, `0` = strict) lets a just-rotated token
  be exchanged once more. It depends on the cache (`refresh_rotated:<jti>` marker, single-use
  `refresh_grace_used:<jti>` key) and fails strict when the cache is down. Only rotation writes the
  marker, and a lineage with no live token left never qualifies, so grace cannot revive a logged-out,
  reset or banned session.
- **Logout** revokes the presented token's lineage only; a stale, already-rotated token still logs its
  lineage out.
- **Raise outside the atomic block** when a tenant session is dead: the blacklist write must commit even
  though the request answers 401.

See [Authentication & Sessions](architecture/auth-sessions.md) for the model as a whole.

## `NotImpersonated`: route permissions replace the controller's

`permissions=[NotImpersonated]` on a route (`common/permissions.py`) replaces the permissions of the controller. It does not add to them. List the controller's own permissions on the route as well. The class reads `request.jwt_claims`, which `BaseJWTAuth.jwt_authenticate` sets. A request with no claims is refused (`403`), so a route that does not use `BaseJWTAuth` cannot use this class.

## User-facing error strings: `make i18n-literals`

`scripts/check_i18n_literals.py` (run by `make i18n-literals`, which is part of `make check` and CI)
rejects an untranslated message in `raise HttpError(<status>, msg)` and in `raise <AppError>(msg)` for any
exception mapped with `make_simple_handler`, subclasses included (dispatch is by MRO). Write
`str(_("..."))`; for interpolation translate first, then `.format(...)`. f-strings are rejected outright
because `xgettext` cannot extract them. See [Controllers](architecture/controllers.md#user-facing-error-strings).

## Negative security tests: prove the request was *accepted* first

A test that asserts "the admin could not change X" passes trivially whenever the attempt fails
for a reason that has nothing to do with the control under test. On this branch, one such test
passed against a **fully vulnerable** admin twice before anyone noticed:

1. First because the POST body left a `SplitDateTimeField` unsplit, so the ModelForm rejected it
   with "this field is required" — the row was never written, and "the value did not change"
   was true for the wrong reason.
2. Then because the forged row was re-read as a naive datetime in `TIME_ZONE`, which put it in
   the past, so the token was expired by the time it was used — refused by expiry, not by the
   readonly guard.

The implementer's own summary is the rule: *a body the form rejects makes "the admin could not
change X" pass for the wrong reason.*

So a negative test must first assert that the request was **accepted** and only then assert the
negative:

- For a Django admin change view, assert `302` (a `200` is the form re-rendered with errors) and
  only then re-read the row and assert the field is unchanged.
- For an API route, assert the status you expect from the control being tested — `403`, not
  "anything other than 200" — and never `!= 403`, which a `404` from a renamed path satisfies.
- Construct the attack payload against the *vulnerable* code first and watch the test go RED. A
  negative test that has never been red is a test of nothing.

## Admin responses that carry a person: `test_holder_profile_guard.py`

A new admin route that nests `MemberUserSchema`, `MinimalRevelUserSchema` or `BlacklistEntrySchema`
(directly or through any component that embeds them) fails `events/tests/test_controllers/test_holder_profile_guard.py`
until it is classified. Add it to `HOLDER_PROFILE_OPERATIONS` only when its subject acted toward
the organization (member, applicant, waitlist, pass holder...). When the row can be
staff-originated (box office, staff RSVP, invitation), return `StaffViewUserSchema` instead and
annotate the queryset with `annotate_holder_known` (one query for the list; see ADR-0020). A phone
number needs `manage_members` in every staff view (an app token also needs its scope). It is `null` by default: give the account through
`member_view_user` (`MemberUserSchema`), or pass `include_phone=viewer_sees_phone(...)` (`StaffViewUserSchema`). The
same predicate gates staff actions on an account (`require_known_holder`). A blacklist entry never
creates an `OrganizationMember` row for a non-member, so code that must exclude banned people checks
`get_hard_blacklisted_user_ids` / `check_user_hard_blacklisted` as well as `banned_memberships()`.

## Key rotation (`SECRET_KEY`, `SALT_KEY`)

Sign with `common.keys.signing_key()` and verify with `common.keys.decode_jwt(..., verification_keys())`;
never read `settings.SECRET_KEY` directly (a test enforces this). The `*_FALLBACKS` lists are plain
comma-separated (newest first, no quoting; `#`, quotes and backslashes are kept verbatim).
`SALT_KEY` itself is never comma-split.

Rotate in two phases, because during `docker rollout` old and new containers run side by side:

1. **Introduce.** Keep the old key primary and add the NEW key to `SECRET_KEY_FALLBACKS` /
   `SALT_KEY_FALLBACKS`. Roll out. Every container can now read both keys; nothing writes with the new one.
2. **Promote.** Make the new key primary and put the old key first in the fallbacks. Roll out.

Then run `manage.py rotate_encrypted_fields` (`--dry-run` first), then `--verify` (decrypts with the
primary key only; non-zero exit on any failure), and drop the fallbacks after the grace window
(refresh tokens: `REFRESH_TOKEN_LIFETIME_DAYS`).

Why two phases: `EncryptedFieldMixin` swallows `InvalidToken` and returns the raw ciphertext, so an old
container that cannot decrypt a row written under the new key reads garbage and saves it back,
corrupting it permanently. **Never remove a key that has ever been primary until the data is
re-encrypted.**

Unsubscribe links sit in mailboxes for years (up to `UNSUBSCRIBE_TOKEN_LIFETIME_DAYS`, 10 years), so give
them their own list before dropping `SECRET_KEY_FALLBACKS` (`manage.py check` warns with `common.W006`
until set). It is also rolled out in two stages, because during a rolling deploy new containers would
otherwise sign links that old containers reject:

1. **Introduce:** `UNSUBSCRIBE_SIGNING_KEYS=<current key>,<new key>`. Containers keep signing with the
   current key while every container learns the new one. When pinning for the first time, the current key
   is the current `SECRET_KEY`.
2. **Promote**, once every container has that list: `<new key>,<old key>,...older keys`. Keep every older
   key until its links have expired; never replace the list.

`SALT_KEY` is read verbatim but `SALT_KEY_FALLBACKS` is comma-separated: a primary salt containing a comma
triggers `common.W007` and must be re-encrypted under a comma-free salt before it is rotated out.

`EncryptedFieldMixin.keys`/`.f` are `cached_property` on the shared field instance: tests that
switch key settings must pop them from `field.__dict__`.

## After-commit dispatch that must not fail the request (`robust=True`)

An `on_commit` callback runs after the request transaction commits. If its `.delay()` raises (broker
down), the data is already stored but the request answers 500, and the task is never queued. When that
work must not fail the request, use a named callback that logs its own failure, register it with
`transaction.on_commit(callback, robust=True)`, and add a sweep that finds the work again from the
database. Examples: `account_deletion_dispatch` in `accounts/tasks/gdpr.py`, and `_scan_dispatch` in
`common/service/upload_service.py` with the `rescan_pending_uploads` sweep (#1446), and the series
pass holder materialization with the `reconcile_series_pass_tickets` sweep (#1536), and the attendee
rebuild after a bulk ticket create (`series_pass_holder_service.rebuild_attendee_visibility`) with the
`reconcile_attendee_counts` sweep (#1568), and the blacklist link after an email verification (`_dispatch` in
`events/signals/user.py`) with the `recover_blacklist_links` sweep (#1622). The `reconcile_attendee_counts` sweep
compares the stored `attendee_count` of each event
with a ticket or RSVP written in the last 24 hours (minus a 5-minute grace for a rebuild that is only
queued) with its live count: a lost rebuild usually leaves the count stale. It finds only a write that stamps
`updated_at`, so a `bulk_update` on that path lists `updated_at` by hand. Accepted limit (owner decision,
#1568 option B): it does not repair an event whose lost rebuilds cancel out in the count (for example, a
lost cancel and a lost bulk issue on the same event), because the stored and live counts then match. It
also does not find a rebuild that wrote the count and then failed in its flag phase: the count is written
first on purpose, so that capacity reads (`is_full`, the waitlist) stay current during a checkout rush, and
that failure is a task error in the logs. A stored "rebuild needed" mark that the rebuild clears would cover
both cases.

Never pass a `functools.partial` with `robust=True`: Django logs a failing robust callback by its
`__qualname__`, and a `partial` has none, so the error path itself raises `AttributeError`.
## Account erasure: keep the holdings, erase the person

`accounts.tasks.delete_user_account` is the one deletion path (self-service confirm, the unverified
sweep, the admin delete). After it locks the account's checkouts (`release_capacity_of_account`), it
reads `kept_holdings` under those locks:

- ACTIVE or CHECKED_IN tickets whose event `end` is at or after `now - 120 days` (full datetimes).
- Every ACTIVE held series pass, also one whose series has no event yet.
- The held pass of every kept ticket (`Ticket.held_pass` is `RESTRICT`).

No kept holdings: `user.delete()`, as before. Otherwise `account_erasure.erase_account_keeping_holdings`
runs in the same transaction:

1. Clear the buyer's `note` and `guest_pronouns` on the kept tickets.
   Copy the holder email onto the kept tickets (`holder_email`) and the holder name and email onto the kept
   passes (`holder_name`, `holder_email`). A ticket keeps a `guest_name` that is already set. A ticket with a
   blank `guest_name` gets the account name only when its organization knows the holder
   (`holder_visibility.is_known_holder_id`): staff saw that name before the erasure. For any other holder (an
   unconfirmed guest checkout without a ticket name) staff saw only the email, so the name stays blank and the
   staff view shows the kept email. Clear `raw_response` (the stored Stripe payload) of the kept
   payments; keep `buyer_billing_snapshot` for the retention period (a late invoice or credit note needs it).
   A later Stripe event (a refund, a late completion, a cancelled intent) stores `{}` for an erased buyer:
   every writer of `Payment.raw_response` goes through `erased_holder.stripe_payload_to_store`.
2. `blacklist_user_tokens`, before the cascade nulls `OutstandingToken.user`.
3. Keep the blacklist entries of the account as unlinked entries
   (`events.service.blacklist_retention.detach_blacklist_entries_of_account`). Each entry keeps its email, phone,
   Telegram username and reason. The names are cleared. An identifier that another unlinked entry of the
   organization holds stays on that entry. The entry is deleted only when no identifier is left.
   The entry also keeps the email, phone number and Telegram username that the account has at the time of deletion
   (this step runs before step 5, which anonymises them). An empty field of the entry is filled from the account
   first. A value that the entry does not hold then goes on one new unlinked entry of the organization, unless
   another unlinked entry already holds it. The email always comes from the account. The phone number and Telegram
   username come from the account only when it is a known holder of the organization of the entry.
   The `pre_delete` receiver on `RevelUser` does the same for `user.delete()`. `Blacklist.user` is `SET_NULL` as a
   safety net.
4. Walk every relation to `RevelUser` (`get_candidate_relations_to_delete`, so hidden M2M through rows
   too) and give each the outcome of `user.delete()`: CASCADE rows deleted, SET_NULL columns nulled,
   PROTECT rows refuse. The exceptions are the kept tickets, passes and their payments, the
   checkbox answers (`CheckboxAcceptance`) behind a kept ticket or pass, and `NotificationPreference` (kept and **not** silenced: the event-cancel audience skips silenced accounts,
   and the dispatcher already drops every type but the five cancellation and refund emails). Tickets go first because of the `RESTRICT`. If a kept row
   is gone afterwards, the task raises and the transaction rolls back.
5. Anonymise the row: placeholder `username`/`email` (`erased-<id>@erased.invalid`), names, phone, bio,
   pictures, Stripe Connect, TOTP and `last_login` cleared, unusable password, `is_active`/`is_staff`/
   `is_superuser`/`guest`/`email_verified` False, `credentials_changed_at` and `erased_at` set.

`gdpr.purge_user_history` then runs as for a full delete. On both paths the stored data-export ZIP of the account
is deleted after commit (`account_erasure.delete_data_export_file_after_commit`): the export row cascades, but a
row delete does not delete the file, and its emailed link stays valid for 7 days. A repeated export deletes the
ZIP of the earlier one after commit, and an export that fails after it wrote its ZIP deletes that ZIP at once
(`gdpr._stale_export_cleanup`), so the export row always names the only export file of the account.

An export file can still lose its row: the export task writes the ZIP inside the transaction that holds the
account lock, so a worker that is killed (the 300 s time limit, an OOM kill) after the write and before the commit
rolls the row back and leaves the file. The beat task `accounts.sweep_orphan_data_exports` runs once a day (03:40
UTC, seeded by migration `accounts.0041`). It lists the upload folder of `UserDataExport.file`
(`protected/user_data_exports/`) through the storage API and deletes each file that has the name of an export ZIP
(`revel_export_<account id>*.zip`; each export has its own name, `revel_export_<account id>_<16 hex>.zip`, so a
signed link to an earlier ZIP never opens a later one), that no row names, and that is older than the lifetime of a download link
(7 days, `ORPHAN_DATA_EXPORT_MIN_AGE`). The age limit keeps an export that is being made now. One sweep deletes at
most 500 files, and its log has counts only. It also removes the files that earlier versions left without a row in that folder.

Sign-in and a failed deletion:

- The self-service confirm runs one UPDATE on an **active** account: `is_active=False` and
  `deletion_requested_at=now`. An account that was already inactive (the unverified sweep, an admin) gets no mark.
- The run carries its mark: the confirm passes the timestamp to the task (`deletion_mark`, ISO 8601). A run for
  an account that got no mark carries `None`, and so do the admin runs and the unverified sweep.
- One run for each mark: a second confirmation of an account that already has the mark queues nothing. Two runs
  would share the mark, and a failure of one would give the access back while the other still deletes the account.
  An account without a mark (already inactive) queues a run for each confirmation; none of them can reactivate.
- The dispatch is a robust `on_commit` callback. If `.delay` raises (broker down), it logs
  `account_deletion_dispatch_failed` (ERROR, user id only). The account stays inactive with its mark, because the
  response already said that the deletion will run. The stale-mark sweep (below) queues the run again.
- A referral payout in flight, or an `OperationalError` of the database (for example, a deadlock), makes a queued run try
  again. The mark stays between the tries. The database error gets up to `DATABASE_ERROR_RETRIES` tries (4), with a growing wait.
- On the task's final failure (any other exception raised in the task on any path, also the soft time limit,
  or one of these two still there after the last retry), it logs `account_deletion_failed` (ERROR, user id only). Then one UPDATE sets `is_active=True` and
  clears the mark, but only for a row that still has exactly the mark of that run, has no `erased_at`, still has
  the email it was read with, and whose email is not globally banned
  (`account_erasure.restore_access_after_failed_deletion`). After that UPDATE has committed, the ban of the
  email is checked once more in a new statement (`global_ban_service.deactivate_restored_account_if_banned`):
  a banned account goes back to the state of a refused restore (inactive, with its mark, so the stale-mark
  sweep queues the deletion again), with no ban notification, and `account_restore_undone_for_ban`
  (WARNING, user id only) is logged. The check is a robust on-commit callback: its own error is logged (ERROR,
  by Django, with the callback name `check_ban_after_restore`) and does not replace the error of the deletion.
  Known limit: a check that fails before its UPDATE (a database error in that short window) leaves the account
  as restored, also when its email is banned. The UPDATE cannot see a domain ban that commits while it runs, and the
  task of a domain ban deactivates only accounts that are active when it reads them; with the second check, one
  of the two always sees the other. A run without a mark never restores, so it cannot
  clear the mark of a later confirmation.
- A run with a mark is fenced (`gdpr._mark_changed`): it works only while the account is inactive and still has
  exactly the mark of that run. The task reads the account again and checks this at three points: immediately
  before the subscription cancel, immediately before the referral cleanup, and under the account row lock,
  before it releases capacity and erases or deletes. When a check fails, the run logs
  `account_deletion_skipped_mark_changed` (INFO, user id only) and ends: no further step, no restore, no retry.
  The lock is held for the last phase only. The cancel and the cleanup run without it (statement PDF writes,
  the locks of the payout task, and the cancel must commit on its own), so a change that commits after the
  check of one of these two steps does not stop that step; every later step is skipped (by design, see
  `.claude/review/by-design.md`). So an old run cannot delete an account that got its access back, that an admin
  reactivated, or that has a newer run. The first try of a run without a mark has no fence. Its retry stops at the same three
  points when the account is active again, and logs `account_deletion_skipped_reactivated` (INFO, user id only).
  An admin or an SSO sign-in of a guest can make it active. Known limit: a reactivation that is undone before the
  next try is not seen.
- The admin delete, the "Force full delete" action, an admin who changes `is_active`, and a ban clear the
  mark. So an admin run never reactivates, also when a self-service run is pending. Because the fence then
  stops the run of the confirm, each of these decides what happens next:
  - The admin delete and "Force full delete" queue their own run without a mark.
  - A ban (`global_ban_service.deactivate_user_for_ban`, both branches) reads the mark under the row lock in
    the transaction that clears it. When a mark was set, it queues one run without a mark on commit
    (`gdpr.account_deletion_dispatch`, the helper of the admin delete). The banned account is still deleted or
    erased, and a failure of that run leaves it inactive. A domain ban deactivates active accounts only, so a
    pending account in that domain keeps its mark and its own run.
  - No code may write `is_active` or the mark from data that it read earlier without a lock. Save a `RevelUser`
    with `update_fields` that name only the fields that changed: a full `save()` of an instance that was read
    earlier would write the old `is_active` and mark back, and the fence would then stop the deletion for good.
  - An admin who changes `is_active` cancels the deletion: ticked, the account is active again; unticked (only
    possible with a form that was opened before the confirm), the account stays inactive and undeleted.
- An erasure clears the mark; a full delete removes the row.
- The stale-mark sweep: the beat task `accounts.requeue_stale_account_deletions` runs every 15 minutes (seeded by
  migration `accounts.0040`). It covers a run that never reports: a failed dispatch, a hard kill of the task (the
  300 s time limit, or an OOM kill of the child process; Celery acks the message: a time-limit kill acks by
  default, and `task_reject_on_worker_lost` is off for a lost child process, so there is no retry) and a message
  lost by the broker. A lost whole worker is redelivered (`acks_late`). The sweep selects inactive rows without
  `erased_at` whose mark is older than 24 hours (`STALE_ACCOUNT_DELETION_AFTER`). One run lives about 11 hours at
  most: 12 retries with a backoff capped at 1 hour, and the 300 s time limit for each attempt. For each row a
  compare-and-set UPDATE (`WHERE deletion_requested_at = <the value read>`) writes a new mark, and the new run
  carries the new mark. So two sweeps queue one run, and a late failure of the old run cannot give the access
  back. If the dispatch fails, the sweep puts the old mark back and raises, and the next sweep tries again. One
  sweep takes at most 100 rows, oldest mark first. Rows without a mark (admin, ban, the unverified sweep) are
  never selected. An operator can still reactivate a pending account in the admin (ticking `is_active` also
  clears the mark).
- Rolling deploy: the column is nullable, so old code keeps working. A task queued before the deploy comes
  from a confirm that did not deactivate the account and carries no mark, so its failure changes nothing. A new
  confirm whose task an old worker receives fails there (the old task does not accept `deletion_mark`) and
  deletes nothing; the account stays inactive with its mark, and the sweep queues the run again after 24 hours.

No `Notification` row is stored
for a type an erased account never receives, and the digest sweep skips erased accounts (it reads `erased_at` again
for each account before it sends). A queued data export is skipped for an erased account and while a deletion is
pending; the export holds the account row lock (also across its emails; each email is sent in its own savepoint, so a
database error in its `EmailLog` write does not roll back the FAILED or READY status of the export), so an erasure cannot commit in the
middle of it, and the account's checkouts, sign-in and token refresh wait for it. A second run on an erased account with
a ticket or pass of any status does nothing; the superuser admin action "Force full delete" passes `force_full_delete=True`.

On both paths, before the rows go:

- `account_erasure.delete_related_files_after_commit` collects the stored files of the rows that go with the account:
  questionnaire files (original, thumbnail, preview), the exports that the account requested, the PDF and Apple
  Wallet files of its tickets and series passes, and the logos of its OAuth apps. Kept tickets and passes keep their files. The delete runs after
  commit, and `accounts.retry_account_file_delete` retries a failed one. The logos use the reference-checked delete
  of the image files instead: a failed one is logged, and the daily sweep finds the file. A file that is still being made when its
  row goes is deleted by its writer (`complete_export`, `_persist_and_update`).
- `organization_service.contact.erase_contact_sender` replaces the sender address of the account's contact messages
  with a placeholder, and shows "Deleted user" in the staff notifications about them. The subject and the text stay.
  `dispatch_notification` reads the context again under the row lock, and the contact form step checks the message
  again after it made the notifications, so neither keeps the address. "Mark all as read" and the erasure lock
  the notifications in pk order.

**End of the 120 days (#2100).** The daily task `events.remove_due_kept_holdings` (`events.service.kept_holdings_cleanup`)
removes what an erased account kept. Migration `events.0193` adds the beat row **switched off**. First check the counts of
`python manage.py remove_due_kept_holdings` (it deletes only with `--apply`; `--user <id>` takes one account). Then switch
the task on in the admin.

- A ticket goes when its event ended more than 120 days ago, in any status. Each ticket has its own limit.
- A pass goes when its last covered event ended more than 120 days ago and its series has no upcoming event. Upcoming
  means: not ended, not cancelled, not the series template; a draft counts. A future event that was cancelled does not hold a pass, but a ticket for it does. A cancelled pass does not wait for upcoming events.
- The last covered event is read from `SeriesPassTierLink` and from the tickets of the pass. The tickets alone are not
  enough, because they go before the pass. `events.service.held_pass_dates` stores the event end in
  `HeldSeriesPass.last_covered_end` when a ticket or a link of a pass is removed (erasure, clean-up, delete of an event, a
  tier or, in the admin, a ticket). The latest of the live and the stored dates counts. An event that is over counts, cancelled or not.
  An event that is deleted before its end gives no date.
- For a cancelled pass, only its own tickets and its stored date count. The series pass can get new links for the other
  holders after the cancellation. The links count only when the cancelled pass has no ticket and no stored date.
  A cancelled ticket that the erasure removed before its event ended leaves no date.
- A pass that never covered an event stays. The log `kept_holdings_cleanup_done` counts them (`passes_without_event`).
- An open refund or dispute does not extend the time. A refund that settles later changes the sale record. Until #2143 is
  built, it makes no credit note.
- Payments, refunds and files go with the ticket, and the checkbox answers go with their last ticket or pass.
  `record_removed_sales` writes the sale records first, so the revenue stays the same.
- `attendee_count` of the past event goes down with each removed active or checked-in ticket, as on a full account deletion.
  `TicketTier.quantity_sold` stays: it says how many places were sold (#1639).
  `SeriesPass.quantity_sold` goes down for each removed active pass, because a pass can sell again when its series gets
  new events. A cancelled pass gave its place back before.
- One transaction for each account, with the locks of the account deletion. When no ticket and no pass is left, the task
  queues `delete_user_account` for the row. An erased row without holdings is found again on the next run.
  The run then logs `kept_holdings_cleanup_row_queued_again` with the account id. The same id on each day means that the
  deletion of that row always fails.

Rules for new code:

- A new relation to `RevelUser` whose model stores files also needs an entry in `delete_related_files_after_commit`:
  a cascade does not call the `delete()` of the model.
- An after-commit step of a `post_delete` receiver must not read `instance.user`: the account row can be gone.
- A new relation to `RevelUser` fails `events/tests/test_account_erasure/test_relations.py` until you
  record its outcome there. If the erasure must keep its rows, add it to `account_erasure._kept_rows`.
- Kept models must not be history-tracked: the history purge would drop their history.
- Code that shows or emails a ticket or pass holder reads the snapshot through
  `events/utils/erased_holder.py` (`holder_email`, `ticket_holder_name`, `pass_holder_name`).
  `RevelUser.get_display_name()` returns "Deleted user" for an erased account, so an unpatched path
  never shows the placeholder. Notification emails greet with `recipient_name`, not `user.display_name`.
- `holder_email` is a `CharField`, not an `EmailField`: it is a stored snapshot, and `full_clean` on a
  later save (check-in, cancel) must never reject it (the same rule as `MembershipRecord.email`).
- Links mailed before the erasure (password reset, email verification) find no account: their lookups
  exclude `erased_at` rows and rows with `deletion_requested_at`, as if the row were gone. So a link never
  reactivates an account whose deletion is pending, and the answer does not tell that it is pending. The
  senders (resend verification, password reset request, the admin verification action, a repeat signup) skip such accounts. An
  OIDC login does not convert or reactivate a pending guest (`convert_guest(reactivate=True)`).
- Never send mail to `user.email` of an erased account: the email backend guard drops it (see
  [Email Sending](architecture/email-sending.md#the-erased-recipient-guard)).

## Deletes that cascade pending checkouts (#1490)

Deleting an event, a ticket tier or an event series cascade-deletes its tickets and their `Payment`
rows. A PENDING payment is an unfinished checkout, so each delete service ends it first, inside
the same transaction and before the delete:

`pending_checkout.lock_for_cascade_delete(tickets, tiers=..., parents=...)` does these steps:

1. It locks all `Payment` rows of the tickets in one statement (`of=("self",)`, pk order). It reads
   the session ids of the PENDING rows, and of the FAILED rows whose session has not expired yet.
   (The release of a cancelled event marks a pending checkout FAILED. Its session can stay open.)
2. A series or an organization delete locks the series passes that it removes (`FOR UPDATE`, pk
   order). They come before the tiers, because a pass purchase locks its pass and then the tiers.
3. It locks every tier that the delete removes (`FOR UPDATE`, pk order). Then it locks the parent rows
   that the delete removes, in pk order: the organization and the series (`FOR NO KEY UPDATE`), then the
   events (`FOR UPDATE`). A transaction that inserts a child row of a tier or an event meanwhile waits at
   its commit-time foreign-key check and then fails. Without this lock, the delete failed on that row
   instead. The organization and the series take `NO KEY`, because an event duplicate holds its template
   event and inserts a copy that references them: with `FOR UPDATE`, the two waited for each other.
   Accepted limit: `NO KEY` does not block a child insert, so a pass, an event or a series that someone
   creates for the organization or the series during the delete can commit, and the delete then fails
   on its foreign key, as before #1538. Every way to block it with `FOR UPDATE` can deadlock with a path
   that holds a row of the delete and inserts such a child. With parent rows, it locks the
   passes and the tiers again, for a row that committed between the first lock of its model and the
   parent locks. After the event locks, no new tier can commit. A reservation locks its tier before
   it inserts, so after this step no new `Payment` row can appear for these tiers.
4. It locks and reads the `Payment` rows again (#1532). This catches the rows that a reservation
   committed between steps 1 and 3. Their sessions go into the same expire set. Then it locks the sale
   records of the tiers, the events and the organization in one pass, in pk order (#2099).
5. `discount_code_service.release_uses_of_pending_tickets(tickets)` gives back the discount code
   uses. It locks Payment, then TicketTier, then Ticket, then DiscountCode.
   With `lock_tickets=True` (the tier, event and series deletes and the admin ticket delete), every ticket is
   locked first, in pk order, so all tickets are locked in one pass before the DiscountCode rows. The tier,
   event and series deletes then read the ticket statuses under that lock (#1776, #1784). It also settles the
   sale records of these tickets (`settle_records_of_removed_tickets`, #2099): a delete of tickets that passes
   `False` must do that itself.

After commit, a named closure expires each session at Stripe, per Stripe account (best effort,
`robust=True`). A rollback discards it.

Step 4 is out of the global lock order, but only for the rows that committed after step 1. If a
cancel, an expiry or a webhook holds such a row and waits for a tier of step 3, Postgres detects the
deadlock and stops one of the two transactions. The second pass and tier locks of step 3 have the same
limit for a pass or a tier that committed between the first lock of its model and the second one: a
pass purchase or a checkout on such a new row can deadlock with the delete. A session that is then
paid with no `Payment` row is refunded in full (`refund_orphaned_checkout_session`, #1489).

A loop that runs a delete service once per row in one transaction (the admin bulk deletes of events,
tiers, series and organizations) first calls `pending_checkout.lock_for_bulk_delete` for the whole selection. It takes
steps 1 to 4 for all the rows at once: the payments, the series passes, the tiers, then the parent rows,
the passes and tiers again, and the payments again, each in pk order.
Each service locks only the rows of its own delete, so the loop alone would not lock them in pk order.
One checkout can span tiers and events, and a series pass locks the tiers of several events in pk
order, so such a loop could deadlock with them. The bulk lock ends no checkout: each service in the
loop still expires the sessions of its own rows, so a series delete that fails in its own savepoint
expires nothing.

The services are `event_update_service.delete_event`, `ticket_tier_deletion_service.delete_ticket_tier`,
`ticket_service.delete_tickets` and `event_series_service.delete_event_series`. Call them, never `.delete()` on these models directly.
A tier delete is refused (`TicketTierHasTicketsError`, 409) when the tier has a ticket that is not PENDING, because
its payments are financial records. The check runs after the locks (#1776). An event or series delete is refused
the same way (`EventHasTicketsError`, 409) when one of its events has such a ticket: the organizer cancels the event
instead. The check is `sold_ticket_guard.refuse_delete_with_sold_tickets`, after the locks (#1784). An organization
delete (`organization_service.delete_organization`) raises the same `EventHasTicketsError` when one of its events has
such a ticket (#1797); the Django admin, its only caller, shows it as a 403. See "Organization delete" in the lock
order section.

After that check, three more steps run in the same transaction, in this order (#1817, #1812, #1816):

1. `sold_ticket_guard.refuse_delete_with_rsvps` locks every `EventRSVP` row of the events that have not ended
   (`FOR UPDATE`, pk order), then refuses (`EventHasRSVPsError`, 409) when one is YES or MAYBE. It locks the NO rows
   too, because a NO row can turn YES between the check and the delete. A new RSVP waits on the `Event` lock and
   then fails its foreign-key check.
2. `discount_code_service.deactivate_codes_orphaned_by_delete` deactivates each active code linked to the deleted
   events, series or tiers that has no other target left. A code with no target and `scope_required` False is
   valid for the whole organization; with `scope_required` True it is valid nowhere. The delete sets the flag and
   deactivates such a code, so the organizer sees it as inactive. The tier delete calls it too. It takes no lock: it only
   updates the codes that `lock_for_cascade_delete` locked (below).
3. `Event.delete()`. The `pre_delete` receiver in `polls/signals.py` locks the event's `Poll` rows (pk order) and
   deletes their questionnaires, with the questions and the votes, under `suppress_question_lock()`. A move of a poll
   (`update_poll` with `event_id`) locks the current and the new event `KEY SHARE` before the poll (#1830). So a poll
   cannot leave the event between the collector's read and the receiver, which would leave its questionnaire behind.
   When the poll has another event under its own lock than the one read before, the move answers 409. The Django admin
   edit of a poll takes no such lock. In a series
   delete it runs once per event, inside the collector. The collector then deletes the poll rows that are already
   gone, which affects no row.

The delete passes the codes linked to its targets, active or not (`discount_code_service.codes_scoped_to`), to
`lock_for_cascade_delete(codes=...)`. It reads them after its tier and parent locks and locks them in its one
pk-ordered `DiscountCode` pass, with the codes whose uses it gives back, also when no use goes back. It returns
their pks, and step 2 checks those. Two separate passes could deadlock two concurrent deletes. Step 2 also sets
`scope_required` on those codes. A code with `scope_required` and no link is valid nowhere, never org-wide
(`_check_scope_applicability`).

The API create and edit of a code lock the targets that they link before the code (`_lock_scope_targets`, #1830), in
the order of the deletes: `TicketTier` (`KEY SHARE`) → `EventSeries` (`FOR NO KEY UPDATE`, the mode of the deletes) →
`Event` (`KEY SHARE`) → `DiscountCode` (`FOR UPDATE`). A target that a delete removed meanwhile answers 409, and a
code that is gone answers 404. The change of the links is computed under the code lock, so the second of two scope edits
replaces the lists it sends and never merges with the first. A code lock before the target locks would let Postgres
stop a valid delete as the deadlock victim.

The Django admin takes no such lock. A link that it commits during the delete (a series takes only
`FOR NO KEY UPDATE`) cannot widen its code. There are two outcomes. The cascade removes the link, and the code is valid nowhere. Or the
link commits after the delete removed the through rows and before it removed the series row: the delete then fails
its deferred foreign-key check and rolls back, and nothing is deleted. This holds for writers of this
release. While pods of the previous release still run (one rolling deploy), a link that they write, or a delete
that they run, can still leave a code org-wide. Only an explicit edit that clears existing links can set the flag back to False: the API update
(`scope_required_after_edit`, read before the M2M write, under the code lock) and the admin save when a scope
field changed. The value comes from the edit, never from a re-read of the links, which a concurrent cascade can
empty. An edit that sends empty lists to a code with no links keeps the flag. The admin bulk delete takes one pass per row, so two
concurrent bulk deletes that share codes can deadlock too. So the delete order continues after the global order above: `DiscountCode` (one
pass, pk order) → `EventRSVP` (pk order) → `Poll` (pk order) → `Questionnaire` and its rows. The Django admin
calls the same services, so it follows the same rules. Its delete page lists an event or series with a blocking RSVP
as protected. An event edit that puts the event in a series (the API `update_event` and the admin
change form) locks that series `FOR NO KEY UPDATE` after the pass and tier locks and before the event
(`event_series_service.lock_series_for_event_move`). Without it, the foreign-key check of the move does not wait for
the delete's series lock, and the cascade removes the moved event and its tickets after the check.

The Django admin follows the same rule (#1499). Deleting an event, a tier or a series calls these
services. Their `get_deleted_objects` lists a tier, event, series or organization with such a ticket as protected, so the
delete page and the bulk "delete selected" action refuse the whole selection, for superusers too (#1776, #1784). Deleting a ticket calls `ticket_service.delete_tickets`: it takes the locks, gives back one place for
each ticket that is not CANCELLED (with a floor at zero), and queues the waitlist after commit. Deleting an
organization calls `organization_service.delete_organization`, which takes the locks, the sold-ticket guard and the
webhook destination locks (#1797, #1799). The organization "delete
selected" action takes `lock_for_bulk_delete` for the whole selection, then runs `delete_model` once per
row, so each organization delete also removes its image files (#1549). The tier and series inlines have `can_delete = False`, because an
inline delete would call `.delete()` and skip the service. The admin also refuses to delete a
PENDING `Payment`, because its pending ticket would never be reclaimed. It also refuses a FAILED `Payment`
whose Checkout session has not expired, because a late payment would have no row to reconcile. The guard is in
`PaymentAdmin.get_deleted_objects`, not in `has_delete_permission`: Django checks that permission for
every cascaded object, so it would also block deleting an event, tier or ticket that has a pending checkout.

## Independent commit callbacks: `on_commit_independent` (#1488)

Django runs the commit callbacks in sequence. A callback that raises stops the callbacks
after it, unless it is registered with `robust=True`. A failure after commit cannot roll
back data, so a dispatch that other dispatches follow must not stop them.

- Use `common.utils.on_commit_independent(callback, "<failure_event>", **ids)`. It logs a
  failure at ERROR with the ids, does not raise, and registers with `robust=True`.
- Outside an atomic block, the callback runs at once, and a failure is logged in the same way.
- Do not pass a `functools.partial` or a lambda directly to `on_commit(..., robust=True)`.
  Django logs `__qualname__`, which a `partial` does not have. The helper wraps the callback
  in a named function, so a `partial` is safe as its argument.
- For a loop, register one callback for each item, so one failed item does not stop the others.
- The Ticket `post_save`/`post_delete` receivers, the RSVP `post_delete` receivers, the membership-removed
  notice, the potluck item save notice, the bulk-create side effects of
  `BatchTicketService`, `enqueue_waitlist_processing`, the offer notifications and the offer
  expiry loop use this pattern. Most other `on_commit` sites do not use it yet.
- Test it: make the first dispatch raise inside
  `django_capture_on_commit_callbacks(execute=True)`, and assert that the second still runs.

## Image files: reference-checked deletes and the daily sweep

Rows can share an image file: a duplicated or recurring event keeps the template's logo, cover art and their
derived images. So a file is deleted only when no row of a model with thumbnails names it, and only after the
commit that removed the reference (`common/thumbnails/files.py`, `delete_unreferenced_files`).

Some files escape that delete: a delete that failed, a queryset delete or a cascade that skips `delete()`, and
files from before the delete existed. The daily beat task `common.sweep_unreferenced_image_files`
(`common/thumbnails/sweep.py`, #1548) finds them:

- It lists `logos/`, `cover-art/` and `oauth-logos/` without recursion (the seed and demo subfolders stay out),
  and each `protected/profile-pictures/<user id>/` folder.
- It also lists each `protected/questionnaire_files/<user id>/` folder (files of any type). This group has its own
  counts (task result keys with the prefix `questionnaire_`), its own log line
  (`unreferenced_questionnaire_files_swept`) and its own switch, the kwarg `questionnaire_dry_run`.
- It reads no other folder. The files of tickets, series passes and requested exports (`FileExport`) have no sweep for
  unreferenced files. The account data exports have their own: `accounts.sweep_orphan_data_exports`.
- A file is a candidate when it is older than 7 days and no row names it. The age is the file's modification time
  (its upload): it keeps an upload in progress safe, but it does not protect a backup restore that names a file
  again (the delete after commit does not either). A delete runs under the path locks of the delete after commit,
  and checks the references again under them.
- Only the file fields in `THUMBNAIL_CONFIGS` count as references (`QuestionnaireFile.file` holds files of any type). A URL of the file in Markdown, in a stored notification context or in an
  email that was already sent does not keep the file, as for the delete after commit.
- One run deletes at most 500 files of each group. The log has counts only, because a path can hold a user id.
- The beat row "Sweep unreferenced image files" starts with the kwarg `{"dry_run": true}`: it only counts.
  Without the kwarg `questionnaire_dry_run`, the questionnaire files are only counted, whatever `dry_run` says.

To turn deletes on:

1. Read the `unreferenced_image_files_swept` log lines of a few runs in Loki.
2. Check `named_paths_missing`: the paths in the swept folders that rows name but storage lacks. A large number means
   that the path matching does not work, and deletes must stay off. A number near 0 does not prove the opposite: it
   cannot show a file field that the sweep does not read. So also check that every model field that stores a file in
   these folders is in `THUMBNAIL_CONFIGS`, as `test_files_that_users_events_and_apps_name_are_kept` does for the
   current models.
3. In the Django admin, set the kwargs of the beat row to `{"dry_run": false}`. No deploy is necessary.
4. For the questionnaire files, do the same checks on their own log line, then add `"questionnaire_dry_run": false`.

## Organization webhook events: emit in a savepoint, guard with the flag (#1683)

The organization events (`webhooks.service.org_events`) are emitted inside services that write money, tickets
and RSVPs. Two rules keep that safe:

1. **A savepoint per emit.** Each helper builds the payload and calls `emit` inside `transaction.atomic()` and
   logs an error (`org_event_emit_failed`). A payload bug or a database error in the outbox insert rolls back
   only that savepoint. The caller's write stays. Best-effort: a failed emit is logged and the event is lost; nothing re-emits it. The same pattern is in `operator_events.emit_fee_collected`.
2. **No query while the flag is off.** Each public helper has the `_when_enabled` decorator. It returns before the
   payload is built, so a call site that runs on every checkout costs nothing while `WEBHOOKS_ORG_ENABLED` is off.
   A call site that needs an extra query only for the event (for example the previous RSVP status, or the
   refund row) does that query only when the flag is on.

A new emit site uses a dedup key that names one real change (an id, plus a status or a phase when one row
changes more than once), so a Stripe retry or a second call is a no-op. Keep each call site to 1-3 lines:
`ticket_service.py`, `stripe_webhooks.py` and `stripe_webhook_refunds.py` are near the 1000-line limit.
