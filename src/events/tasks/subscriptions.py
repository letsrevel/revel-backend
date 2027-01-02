"""Celery tasks for membership-subscription lifecycle and renewal reminders."""

import datetime
import functools
import typing as t

import structlog
from celery import shared_task
from django.db import models, transaction
from django.db.models.functions import TruncDate
from django.utils import timezone
from kombu.exceptions import OperationalError

from events.models import MembershipPayment, MembershipSubscription, MembershipSubscriptionPlan
from events.utils.subscription_payment import (
    APPLICATION_PAYMENT_WINDOW_DAYS,
    annotate_last_payment_updated_at,
    payment_anchor_expression,
)

if t.TYPE_CHECKING:
    from events.service.subscription.plans import MigrationResult
    from events.service.subscription.stripe.fees import FeeResyncCounters

logger = structlog.get_logger(__name__)

# Stripe statuses that mean the subscription can never bill again.
_STRIPE_CLOSED_STATUSES = frozenset({"canceled", "incomplete_expired"})


class SubscriptionExpiryCounters(t.TypedDict):
    """Telemetry counters returned by ``expire_subscriptions_past_grace``."""

    cancelled_at_period_end: int
    past_due: int
    expired_after_grace: int


def _expire_row(sub: MembershipSubscription, now: "datetime.datetime", stripe_cancel_ids: list[t.Any]) -> None:
    """Terminalize one lapsed row as EXPIRED: save, queue Stripe cancel, notify.

    Used for genuine, involuntary lapses (a PAST_DUE subscription past its grace
    window). Local expiry is authoritative for both payment methods: the terminal
    sync guard ignores Stripe's later ``deleted`` event, so nobody else notifies
    the member. ONLINE rows are queued for a best-effort Stripe cancel after the
    row locks are released (C1 in the 2026-06-10 reassessment). ``expired_at`` is
    stamped so the row is eligible for the revival flow.
    """
    sub.status = MembershipSubscription.SubscriptionStatus.EXPIRED
    sub.cancelled_at = sub.cancelled_at or now
    sub.expired_at = sub.expired_at or now
    sub.save(update_fields=["status", "cancelled_at", "expired_at", "updated_at"])
    if sub.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.ONLINE.value:
        stripe_cancel_ids.append(sub.pk)
    from events.service.subscription import notifications as subscription_notifications

    subscription_notifications._dispatch_subscription_expired(sub)


def _terminalize_cancelled_row(
    sub: MembershipSubscription, now: "datetime.datetime", stripe_cancel_ids: list[t.Any]
) -> None:
    """Terminalize a lapsed row the member CHOSE to cancel (cancel_at_period_end).

    Reached from both lapse paths — an ACTIVE row at its period boundary, and a
    PAST_DUE row whose grace window ran out (``cancel_subscription`` accepts
    PAST_DUE, so a member can schedule a cancel while a renewal is failing).

    Status → CANCELLED, not EXPIRED: the member opted out at the period
    boundary, so this is not an involuntary lapse to offer a "revive" CTA for.
    We stamp ``cancelled_at`` but deliberately leave ``expired_at`` unset —
    :func:`subscription.lifecycle.revive_subscription` only accepts EXPIRED rows,
    so a CANCELLED row is naturally out of the revival window (correct for a
    chosen cancel). No notification is dispatched: CANCELLATION_CONFIRMED
    already fired when the member scheduled the cancel. This closes the race
    where the beat task beats Stripe's ``customer.subscription.deleted`` webhook
    and would otherwise send "your subscription expired — revive?" on top of the
    cancellation-confirmed the member already received. ONLINE rows are queued
    for a best-effort Stripe cancel so Smart Retries stop dunning them.
    """
    sub.status = MembershipSubscription.SubscriptionStatus.CANCELLED
    sub.cancelled_at = sub.cancelled_at or now
    sub.save(update_fields=["status", "cancelled_at", "updated_at"])
    if sub.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.ONLINE.value:
        stripe_cancel_ids.append(sub.pk)


def _lapse_active_rows(
    now: "datetime.datetime",
    counters: SubscriptionExpiryCounters,
    stripe_cancel_ids: list[t.Any],
) -> set[t.Any]:
    """Steps 1+2: lapsed ACTIVE → CANCELLED (if cancel_at_period_end) else PAST_DUE.

    Returns the pks moved to PAST_DUE, so step 3 can leave them alone this run.
    """
    # list(), not .iterator(): a server-side cursor can't survive the per-row
    # commits below under PgBouncer transaction pooling (see #458).
    active_lapsed_ids = MembershipSubscription.objects.filter(
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
        current_period_end__lt=now,
    ).values_list("id", flat=True)
    newly_past_due: set[t.Any] = set()
    for sub_id in list(active_lapsed_ids):
        with transaction.atomic():
            sub = (
                MembershipSubscription.objects.select_for_update(of=("self",))
                .select_related("plan", "plan__tier", "organization")
                .get(pk=sub_id)
            )
            # Re-check inside the lock — a concurrent record_payment may have
            # renewed the period or cancelled the subscription since the
            # snapshot was taken.
            if (
                sub.status != MembershipSubscription.SubscriptionStatus.ACTIVE
                or sub.current_period_end is None
                or sub.current_period_end >= now
            ):
                continue
            if sub.cancel_at_period_end:
                _terminalize_cancelled_row(sub, now, stripe_cancel_ids)
                counters["cancelled_at_period_end"] += 1
                continue
            sub.status = MembershipSubscription.SubscriptionStatus.PAST_DUE
            sub.save(update_fields=["status", "updated_at"])
            counters["past_due"] += 1
            newly_past_due.add(sub.pk)
            if sub.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.OFFLINE.value:
                from events.service.subscription import notifications as subscription_notifications

                grace_period_end = sub.current_period_end + datetime.timedelta(
                    days=sub.organization.membership_grace_period_days
                )
                subscription_notifications._dispatch_payment_failed(
                    sub,
                    grace_period_end=grace_period_end,
                    is_online=False,
                )
    return newly_past_due


def _expire_past_due_rows(
    now: "datetime.datetime",
    counters: SubscriptionExpiryCounters,
    stripe_cancel_ids: list[t.Any],
    newly_past_due: set[t.Any],
) -> None:
    """Step 3: PAST_DUE past the org's grace window → EXPIRED (or CANCELLED)."""
    # list(), not .iterator() — see #458.
    past_due_ids = MembershipSubscription.objects.filter(
        status=MembershipSubscription.SubscriptionStatus.PAST_DUE,
        current_period_end__isnull=False,
    ).values_list("id", flat=True)
    for sub_id in list(past_due_ids):
        # Grace has to be worth at least one run. A row step 2 just moved to
        # PAST_DUE satisfies the cutoff below by construction when the org's
        # grace is 0 days (the schema allows it) — and equally whenever a
        # stalled beat catches up on a long-lapsed row — so without this skip a
        # single run would walk ACTIVE → PAST_DUE → EXPIRED, killing an ONLINE
        # member whose renewal charge is merely in flight and landing that
        # charge on a terminal row (paid_while_terminal, human-only remedy).
        if sub_id in newly_past_due:
            continue
        with transaction.atomic():
            sub = (
                MembershipSubscription.objects.select_for_update(of=("self",))
                .select_related("plan", "plan__tier", "organization")
                .get(pk=sub_id)
            )
            if sub.status != MembershipSubscription.SubscriptionStatus.PAST_DUE or sub.current_period_end is None:
                continue
            grace_days = sub.organization.membership_grace_period_days
            if sub.current_period_end + datetime.timedelta(days=grace_days) >= now:
                continue
            # Same fork as step 1: a member who scheduled a cancel while their
            # renewal was failing already got CANCELLATION_CONFIRMED, so they
            # must not now get "your subscription expired — revive?" on top of
            # it, nor land in a revival window chosen cancels stay out of.
            if sub.cancel_at_period_end:
                _terminalize_cancelled_row(sub, now, stripe_cancel_ids)
                counters["cancelled_at_period_end"] += 1
            else:
                _expire_row(sub, now, stripe_cancel_ids)
                counters["expired_after_grace"] += 1


@shared_task(name="events.expire_subscriptions_past_grace")
def expire_subscriptions_past_grace() -> SubscriptionExpiryCounters:
    """Advance membership subscriptions through their lifecycle.

    Runs daily via Celery beat (see migration 0070). Transitions:

    1. ``ACTIVE`` lapsed with ``cancel_at_period_end=True`` → ``CANCELLED``
       (member chose to cancel; no expiry/revival notification).
    2. ``ACTIVE`` lapsed otherwise → ``PAST_DUE``.
    3. ``PAST_DUE`` past the org's grace window → ``EXPIRED``, or ``CANCELLED``
       when that member had scheduled ``cancel_at_period_end`` too.

    Steps 2 and 3 never chain within one run: a row this run just moved to
    ``PAST_DUE`` is skipped by step 3 (see the comment there).

    Each row is locked with ``select_for_update`` and its preconditions
    are re-checked inside the lock so concurrent ``record_payment`` /
    cancellation calls cannot be clobbered. Rows are processed individually
    so the ``post_save`` signal fires and syncs ``OrganizationMember``.
    """
    now = timezone.now()
    counters: SubscriptionExpiryCounters = {"cancelled_at_period_end": 0, "past_due": 0, "expired_after_grace": 0}
    # ONLINE rows terminalized in this run: their Stripe subscription must be
    # cancelled too, or Smart Retries keep dunning a member who has already
    # lost access locally — and a later retry success would pay an EXPIRED
    # row (C1 in the 2026-06-10 reassessment). Stripe calls happen after the
    # row locks are released (never hold a row lock across a network call).
    stripe_cancel_ids: list[t.Any] = []

    newly_past_due = _lapse_active_rows(now, counters, stripe_cancel_ids)
    _expire_past_due_rows(now, counters, stripe_cancel_ids, newly_past_due)

    if stripe_cancel_ids:
        from events.service.subscription.stripe import (
            checkout as subscription_stripe_checkout,  # lazy: avoid import cycle
        )

        for sub in MembershipSubscription.objects.filter(pk__in=stripe_cancel_ids).select_related("organization"):
            subscription_stripe_checkout.cancel_stripe_subscription_best_effort(sub, reason="local_grace_expiry")

    logger.info(
        "expire_subscriptions_past_grace_done",
        stripe_cancelled=len(stripe_cancel_ids),
        **counters,
    )
    return counters


class SubscriptionReminderCounters(t.TypedDict):
    """Telemetry counters returned by ``send_subscription_renewal_reminders``."""

    sent: int


_STRANDED_REMINDER_MIN_AGE = datetime.timedelta(minutes=15)
_STRANDED_REMINDER_MAX_AGE = datetime.timedelta(hours=48)


def _redispatch_stranded_reminders() -> int:
    """Queue again the renewal reminders whose first enqueue failed.

    The notification and the period stamp commit together. If the ``on_commit`` enqueue then fails
    (broker error), the notification has no ``NotificationDelivery`` row and nothing retries it.
    ``dispatch_notification`` creates the delivery rows with ``get_or_create``, so queuing it again is safe.
    A reminder is queued again only while its recipient still holds an ACTIVE subscription in that organization
    with ``cancel_at_period_end=False``, in the period that was reminded.

    # ponytail: scoped to this notification type because other code may create notifications that are not
    # meant to be dispatched. A generic outbox is the upgrade path. A user with every channel off gets no
    # delivery row, so that user's reminder is queued once per run inside the 48 h window.

    Returns:
        The number of notifications queued again.
    """
    from notifications.enums import NotificationType
    from notifications.models import Notification
    from notifications.tasks import dispatch_notification

    now = timezone.now()
    stranded = list(
        Notification.objects.filter(
            notification_type=NotificationType.SUBSCRIPTION_RENEWAL_REMINDER,
            created_at__gte=now - _STRANDED_REMINDER_MAX_AGE,
            created_at__lte=now - _STRANDED_REMINDER_MIN_AGE,
            deliveries__isnull=True,
        ).values_list("id", "user_id", "context")
    )
    if not stranded:
        return 0
    # The same rule as the first send: the recipient still holds an ACTIVE subscription in that organization that
    # is not set to end, and it is still in the period that was reminded (renewal_reminded_for is stamped with
    # that period end date). A hand-back, a cancellation or a renewal since the first send drops the reminder.
    # ponytail: the check holds no row lock, so a cancel that commits between it and the enqueue still gets the
    # reminder. Rare (it needs a failed enqueue first) and harmless (one stale email); lock per row if it matters.
    # The stamp's date, written the way the first send writes context["period_end"], ties each reminder to its own
    # period: a later reminded period does not revive an older reminder.
    # ponytail: the key has no subscription id (the context has none), so a replacement subscription in the same
    # organization whose reminded period ends on the same date would still match. Store the id in the context
    # if that ever matters.
    eligible: set[tuple[t.Any, str, str]] = {
        (user_id, str(organization_id), reminded_for.date().isoformat())
        for user_id, organization_id, reminded_for in MembershipSubscription.objects.filter(
            user_id__in={user_id for _, user_id, _ in stranded},
            status=MembershipSubscription.SubscriptionStatus.ACTIVE,
            cancel_at_period_end=False,
            current_period_end__gt=now,
        )
        # Per period-end date, as the first send dedupes: a sync that nudges the end by seconds is the same period.
        .annotate(_reminded_on=TruncDate("renewal_reminded_for"), _ends_on=TruncDate("current_period_end"))
        .filter(_reminded_on=models.F("_ends_on"))
        .values_list("user_id", "organization_id", "renewal_reminded_for")
        if reminded_for is not None  # the date filter already drops NULL stamps; this narrows the type
    }
    ids = [
        notification_id
        for notification_id, user_id, context in stranded
        if (user_id, str((context or {}).get("organization_id")), str((context or {}).get("period_end"))) in eligible
    ]
    queued = failed = 0
    for notification_id in ids:
        # One broker error must not stop the other recoveries or the fresh reminders after them (same per-item
        # isolation as the first sends). The notification keeps no delivery row, so the next run tries it again.
        # ponytail: broad on purpose, like the first-send loop; a programming error is logged, not raised.
        try:
            dispatch_notification.delay(str(notification_id))
        except Exception:
            logger.exception("subscription_renewal_reminder_redispatch_failed", notification_id=str(notification_id))
            failed += 1
            continue
        queued += 1
    logger.info(
        "subscription_renewal_reminders_redispatched", count=queued, failed=failed, dropped=len(stranded) - len(ids)
    )
    return queued


@shared_task(name="events.send_subscription_renewal_reminders")
def send_subscription_renewal_reminders() -> SubscriptionReminderCounters:
    """Fire SUBSCRIPTION_RENEWAL_REMINDER for subscriptions renewing in REMINDER_DAYS.

    Runs daily via Celery beat (see migration 0102). Processes only ACTIVE
    subscriptions with ``cancel_at_period_end=False`` (no point reminding about a
    subscription already scheduled to end) whose ``current_period_end`` falls
    exactly REMINDER_DAYS from today, plus any active subscription (ONLINE or
    OFFLINE) whose period ends sooner but has not ended yet. That catch-up covers
    a calendar plan's first (stub) period, which can be shorter than the window,
    and also a run that was missed while the beat was down.

    Idempotency: ``renewal_reminded_for`` records the period end already reminded,
    so a period is not reminded again once it is recorded. Each row is checked, sent and
    stamped in one transaction that holds the row lock, so a row whose owner changed after
    the snapshot (a hand-back to its register entry, #1874) is skipped and its former owner
    gets no reminder. The send is queued when that transaction commits. An error for one row is
    logged and the run goes on: a database error rolls the row back (the next run retries it). A
    broker error on the enqueue comes after the commit. The reminder notification is then stored with no
    delivery record, and the start of the next run queues it again (see ``_redispatch_stranded_reminders``).
    After a missed day, the next run sends the reminder, as long as the period has not ended.

    Returns:
        Counters dict: {"sent": N}.
    """
    from events.service.subscription import notifications as subscription_notifications
    from events.service.subscription.notifications import last_paid_amounts
    from events.utils.subscription_periods import REMINDER_DAYS
    from notifications.enums import NotificationType
    from notifications.signals import notification_requested

    _redispatch_stranded_reminders()

    # localdate(), not now().date(): the ``__date`` lookup below renders as
    # ``current_period_end AT TIME ZONE <settings.TIME_ZONE>)::date``, so the
    # target must be a *local* calendar date too. Deriving it from the UTC date
    # shifts the whole cohort by a day whenever the run happens while the UTC
    # and local dates disagree — members would be reminded 2 (or 4) days out,
    # and a day's cohort can be skipped entirely if the skew flips between runs.
    today = timezone.localdate()
    target_date = today + datetime.timedelta(days=REMINDER_DAYS)
    # list(), not .iterator(): the signal handler INSERTs a Notification per row,
    # and a server-side cursor can't survive per-row commits under PgBouncer
    # transaction pooling (see #458).
    subs = list(
        MembershipSubscription.objects.filter(
            # The exact target date, or a period that ends sooner (a short calendar first period,
            # or a run missed while the beat was down) and hasn't been reminded yet.
            models.Q(current_period_end__date=target_date)
            | models.Q(current_period_end__date__lt=target_date, current_period_end__gt=timezone.now()),
            status=MembershipSubscription.SubscriptionStatus.ACTIVE,
            cancel_at_period_end=False,
            user__isnull=False,  # an account-less subscription (#1874) is neither notified nor stamped
        )
        # Dedupe per period-end *date*: a sync that nudges current_period_end by seconds
        # (invoice vs Subscription period) must not re-send the same reminder.
        .annotate(_reminded_on=TruncDate("renewal_reminded_for"), _ends_on=TruncDate("current_period_end"))
        .filter(models.Q(renewal_reminded_for__isnull=True) | ~models.Q(_reminded_on=models.F("_ends_on")))
        .select_related("plan__tier__organization", "organization", "user")
    )
    # No invoice exists yet, so the best estimate of the next charge is what the
    # member last actually paid: a price change mints a new Stripe Price and
    # leaves existing subscribers grandfathered on the old one, so ``plan.price``
    # would quote a figure they will not be billed.
    last_paid = last_paid_amounts(subs)
    sent = 0
    for sub in subs:
        plan = sub.plan
        ctx = subscription_notifications._common_subscription_context(sub)
        ctx.update(
            amount=subscription_notifications._format_money(last_paid.get(sub.id, plan.price), plan.currency),
            period_end=sub.current_period_end.date().isoformat() if sub.current_period_end else "",
            is_online=(plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.ONLINE.value),
        )
        if plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.OFFLINE.value:
            ctx["payment_instructions"] = plan.effective_payment_instructions or ""
        # A staff unlink since the snapshot hands the row back to its register entry, which gets no reminder.
        # Lock the row and ask the database again: a hand-back holds this lock, so the owner cannot change between
        # the check and the send. The handler's on_commit enqueue runs when this block exits.
        try:
            with transaction.atomic():
                still_eligible = (
                    MembershipSubscription.objects.select_for_update(of=("self",))
                    .filter(
                        pk=sub.pk,
                        user_id=sub.user_id,
                        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
                        cancel_at_period_end=False,
                        renewal_reminded_for=sub.renewal_reminded_for,
                    )
                    .first()
                )
                if still_eligible is None:
                    continue
                notification_requested.send(
                    sender=MembershipSubscription,
                    user=sub.user,
                    notification_type=NotificationType.SUBSCRIPTION_RENEWAL_REMINDER,
                    context=ctx,
                )
                MembershipSubscription.objects.filter(pk=sub.pk).update(renewal_reminded_for=sub.current_period_end)
        except Exception:
            # One row's error must not stop the run. A broker error from the on_commit enqueue is raised after the
            # commit (the row is stamped; the next run's recovery sweep queues that reminder again); a database
            # error has rolled the row back.
            logger.exception("subscription_renewal_reminder_failed", subscription_id=str(sub.pk))
            continue
        sent += 1
    logger.info("send_subscription_renewal_reminders_done", sent=sent)
    return SubscriptionReminderCounters(sent=sent)


@shared_task(name="events.migrate_plan_subscribers")
def migrate_plan_subscribers(plan_id: str, initiated_by_id: str) -> "MigrationResult":
    """Force-migrate a plan's non-terminal subscribers to its current price (async).

    Wraps :func:`events.service.subscription.plans.migrate_plan_subscribers`,
    which issues one Stripe retrieve+modify per ONLINE subscriber — too slow to
    run inside the admin request (a large plan blows the gunicorn timeout).
    Dispatched from the migrate-subscribers endpoint via ``transaction.on_commit``
    so the worker sees the plan's committed price.

    Completion signalling is via structured logs: the service logs the aggregate
    (``migrate_plan_subscribers_done``) and each per-sub failure; the aggregate
    result dict is also returned as the Celery result. No in-app notification is
    sent (there is no fitting notification type, and adding one — enum, templates,
    preferences — is out of proportion for a staff-triggered batch job).
    """
    from accounts.models import RevelUser
    from events.service.subscription import plans as subscription_plans

    empty: MigrationResult = {
        "migrated": 0,
        "skipped": 0,
        "skipped_schedule_managed": 0,
        "failed": 0,
        "errors": [],
    }
    plan = MembershipSubscriptionPlan.objects.select_related("tier__organization").filter(pk=plan_id).first()
    if plan is None:
        logger.warning("migrate_plan_subscribers_task_plan_missing", plan_id=plan_id)
        return empty
    initiated_by = RevelUser.objects.filter(pk=initiated_by_id).first()
    if initiated_by is None:
        logger.warning("migrate_plan_subscribers_task_user_missing", plan_id=plan_id, initiated_by_id=initiated_by_id)
        return empty
    return subscription_plans.migrate_plan_subscribers(plan, initiated_by=initiated_by)


class SubscriptionReconcileCounters(t.TypedDict):
    """Telemetry counters returned by ``reconcile_stripe_subscriptions``."""

    checked: int
    missing: int
    errors: int
    stale_pending_cleared: int
    ledger_backfilled: int


def _sweep_stale_pending_checkouts(now: "datetime.datetime") -> int:
    """Free the cap slots of ONLINE PENDING rows whose Checkout Session is dead.

    Rows untouched for a day are only *candidates*: the session is retrieved
    from Stripe first, because a ``complete`` one means money was captured and
    the row is the sole handle back to it (see
    :func:`~events.service.subscription.stripe.checkout.classify_stale_pending_checkout`).
    The retrieve happens BEFORE the row lock — never hold a row lock across a
    network call — so the row is re-read and re-checked inside the lock.

    Returns:
        How many rows were cleared.
    """
    from events.service import stripe_incidents
    from events.service.subscription.stripe.checkout import (
        classify_stale_pending_checkout,
        clear_stale_pending_checkout,
    )

    stale_pending_ids = list(
        MembershipSubscription.objects.filter(
            plan__payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            updated_at__lt=now - datetime.timedelta(days=1),
        )
        .filter(models.Q(stripe_subscription_id="") | models.Q(stripe_subscription_id__isnull=True))
        .values_list("id", flat=True)
    )
    cleared = 0
    for sub_id in stale_pending_ids:
        candidate = (
            MembershipSubscription.objects.select_related("organization")
            .filter(pk=sub_id, status=MembershipSubscription.SubscriptionStatus.PENDING)
            .first()
        )
        if candidate is None or candidate.stripe_subscription_id:
            continue
        verdict = classify_stale_pending_checkout(candidate)
        if verdict == "paid":
            # Money captured, link never landed. Keep the row: it is the only
            # handle back to the payment, and both the webhook and the reconcile
            # pass can still attach the Stripe Subscription to it.
            stripe_incidents.record_subscription_checkout_paid_but_unlinked(
                subscription_id=str(candidate.pk),
                organization_id=str(candidate.organization_id),
                user_id=str(candidate.user_id),
                session_id=candidate.stripe_checkout_session_id,
            )
            continue
        if verdict == "skip":
            continue
        with transaction.atomic():
            sub = (
                MembershipSubscription.objects.select_for_update()
                .filter(
                    pk=sub_id,
                    status=MembershipSubscription.SubscriptionStatus.PENDING,
                )
                .first()
            )
            # Re-check inside the lock: a resumed checkout or a racing
            # ``checkout.session.completed`` may have progressed the row — or
            # minted a fresh session, which would make the verdict above stale.
            if sub is None or sub.stripe_subscription_id:
                continue
            if sub.stripe_checkout_session_id != candidate.stripe_checkout_session_id:
                continue
            clear_stale_pending_checkout(sub)
            cleared += 1
            logger.info("subscription_reconcile_stale_pending_cleared", subscription_id=str(sub_id))
    return cleared


class UnlinkedCancelCounters(t.TypedDict):
    """Telemetry counters returned by ``cancel_unlinked_stripe_subscriptions``."""

    checked: int
    missing: int
    errors: int
    cancelled: int


@shared_task(name="events.cancel_unlinked_stripe_subscriptions")
def cancel_unlinked_stripe_subscriptions() -> UnlinkedCancelCounters:
    """Send the cancel again for a subscription that was paid after its local row ended (#2169).

    ``checkout.session.completed`` refuses to link that subscription to the ended row and
    tries one cancel. The row keeps its Checkout Session id, so Stripe can name the
    subscription here, and the row needs no link. No Stripe call holds a row lock.

    A subscription is cancelled only if the metadata of the session and of the subscription
    both name this row, and no local row is linked to it. The webhook can link it only to the
    row that the metadata names, and it never links an ended row, so a link cannot appear
    between the check and the cancel.

    ``events.reconcile_stripe_subscriptions`` starts this task each night. It is a separate
    task so that a slow or failed run of one does not stop the other.
    """
    import stripe as stripe_sdk

    from events.service.stripe_webhook_subscriptions import cancel_unlinked_stripe_subscription
    from events.service.subscription.stripe.payloads import stripe_account_kwargs

    counters: UnlinkedCancelCounters = {"checked": 0, "missing": 0, "errors": 0, "cancelled": 0}
    ended_ids = list(
        MembershipSubscription.objects.filter(
            plan__payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
            status__in=MembershipSubscription.TERMINAL_STATUSES,
            updated_at__gte=timezone.now() - datetime.timedelta(days=30),
        )
        .filter(models.Q(stripe_subscription_id="") | models.Q(stripe_subscription_id__isnull=True))
        .exclude(stripe_checkout_session_id="")
        .values_list("id", flat=True)
    )
    for sub_id in ended_ids:
        sub = MembershipSubscription.objects.select_related("organization").filter(pk=sub_id).first()
        if sub is None or not sub.is_terminal or sub.stripe_subscription_id or not sub.stripe_checkout_session_id:
            continue
        try:
            session = stripe_sdk.checkout.Session.retrieve(
                sub.stripe_checkout_session_id,
                expand=["subscription"],
                **stripe_account_kwargs(sub.organization),
            )
        except stripe_sdk.error.InvalidRequestError:
            counters["missing"] += 1
            logger.warning(
                "subscription_reconcile_session_missing",
                subscription_id=str(sub_id),
                stripe_checkout_session_id=sub.stripe_checkout_session_id,
            )
            continue
        except stripe_sdk.error.StripeError:
            counters["errors"] += 1
            logger.exception(
                "subscription_reconcile_session_retrieve_failed",
                subscription_id=str(sub_id),
                stripe_checkout_session_id=sub.stripe_checkout_session_id,
            )
            continue

        counters["checked"] += 1
        stripe_sub = session.get("subscription")
        if not stripe_sub or stripe_sub.get("status") in _STRIPE_CLOSED_STATUSES:
            continue  # never paid, or already closed: nothing can bill
        stripe_sub_id = stripe_sub["id"]
        owners = {(obj.get("metadata") or {}).get("membership_subscription_id") for obj in (session, stripe_sub)}
        if (
            owners != {str(sub.pk)}
            or MembershipSubscription.objects.filter(stripe_subscription_id=stripe_sub_id).exists()
        ):
            logger.warning(
                "subscription_reconcile_unlinked_not_owned",
                subscription_id=str(sub_id),
                stripe_checkout_session_id=sub.stripe_checkout_session_id,
                stripe_subscription_id=stripe_sub_id,
            )
            continue
        if cancel_unlinked_stripe_subscription(sub, stripe_sub_id, reason="reconcile_unlinked"):
            counters["cancelled"] += 1
        else:
            counters["errors"] += 1

    logger.info("cancel_unlinked_stripe_subscriptions_done", **counters)
    return counters


@shared_task(name="events.reconcile_stripe_subscriptions")
def reconcile_stripe_subscriptions() -> SubscriptionReconcileCounters:
    """Nightly drift repair: re-observe Stripe state for ONLINE subscriptions.

    Runs daily via Celery beat (see migration 0103).

    Webhook delivery is best-effort; a missed event leaves app-truth and
    billing-truth diverged until the next event happens to arrive (C4 in the
    2026-06-10 reassessment: paid-but-no-access, phantom pending plan changes,
    unpaid access until the local grace clock). This task closes the loop by
    retrieving each relevant Stripe Subscription and feeding the payload
    through :func:`sync_subscription_from_stripe` — the same idempotent,
    diff-based mirror the webhooks use.

    Scope: every non-terminal row with a ``stripe_subscription_id``, plus
    recently-updated terminal rows — their Stripe side may still be dunning.
    The terminal sync guard keeps those frozen locally, but a still-live Stripe
    subscription behind a terminal row means the terminalization's best-effort
    cancel failed, so it is re-issued here (idempotent). The Stripe retrieve
    happens OUTSIDE the per-row transaction; only the sync holds the row lock
    (see #458 for why no ``.iterator()`` + per-row commits).

    Two additional repairs ride along:

    - **Stale-PENDING sweep**: an abandoned ONLINE checkout leaves a PENDING
      row (no ``stripe_subscription_id``) that holds a ``max_subscriptions``
      cap slot. The ``checkout.session.expired`` webhook normally clears it;
      this sweep backstops a dropped delivery, clearing rows untouched for a
      day (sessions expire within ``PAYMENT_DEFAULT_EXPIRY_MINUTES``). Age is
      not enough on its own — the session is retrieved from Stripe first (see
      :func:`classify_stale_pending_checkout`), so a *paid* session whose
      ``checkout.session.completed`` never linked raises an incident and keeps
      its row instead of being swept into unrecoverable lost money.
    - **Ledger backfill**: mirroring status/period repairs *access* but not
      the payment ledger. When the retrieved subscription's latest invoice is
      paid and unknown locally (its ``invoice.paid`` was dropped beyond
      Stripe's retry window), record it — revenue and the platform-fee/VAT
      decomposition feed fee invoicing and referral payouts. Known invoice
      ids are skipped so a REFUNDED ledger row is never resurrected.

    The run first starts :func:`cancel_unlinked_stripe_subscriptions`, for the Stripe
    Subscriptions that were paid after their row ended and that no row links to.
    """
    import stripe as stripe_sdk

    from events.service.subscription.stripe import sync as subscription_stripe_sync
    from events.service.subscription.stripe.payloads import stripe_account_kwargs

    try:
        cancel_unlinked_stripe_subscriptions.delay()
    except OperationalError:
        # The broker refused the task. Repair the linked rows anyway; the next night starts it again.
        logger.exception("cancel_unlinked_stripe_subscriptions_dispatch_failed")

    now = timezone.now()
    counters: SubscriptionReconcileCounters = {
        "checked": 0,
        "missing": 0,
        "errors": 0,
        "stale_pending_cleared": _sweep_stale_pending_checkouts(now),
        "ledger_backfilled": 0,
    }

    candidate_ids = list(
        MembershipSubscription.objects.filter(
            plan__payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
        )
        # No Stripe Subscription to observe yet: a PENDING row mid-hosted-
        # checkout carries only a stripe_checkout_session_id — the Stripe
        # Subscription is created at session completion. Skip those.
        .exclude(stripe_subscription_id="")
        .exclude(stripe_subscription_id__isnull=True)
        .filter(
            ~models.Q(status__in=MembershipSubscription.TERMINAL_STATUSES)
            | models.Q(updated_at__gte=now - datetime.timedelta(days=30))
        )
        .values_list("id", flat=True)
    )

    for sub_id in candidate_ids:
        sub = MembershipSubscription.objects.select_related("organization", "plan").filter(pk=sub_id).first()
        if sub is None or not sub.stripe_subscription_id:
            continue
        try:
            stripe_sub = stripe_sdk.Subscription.retrieve(
                sub.stripe_subscription_id,
                expand=["latest_invoice"],
                **stripe_account_kwargs(sub.organization),
            )
        except stripe_sdk.error.InvalidRequestError:
            # resource_missing: Stripe has no such subscription (test-mode
            # wipe, manual deletion). Nothing to mirror; surface it.
            counters["missing"] += 1
            logger.warning(
                "subscription_reconcile_stripe_missing",
                subscription_id=str(sub_id),
                stripe_subscription_id=sub.stripe_subscription_id,
            )
            continue
        except stripe_sdk.error.StripeError:
            counters["errors"] += 1
            logger.exception(
                "subscription_reconcile_retrieve_failed",
                subscription_id=str(sub_id),
                stripe_subscription_id=sub.stripe_subscription_id,
            )
            continue

        with transaction.atomic():
            subscription_stripe_sync.sync_subscription_from_stripe(dict(stripe_sub))
        counters["checked"] += 1

        # Repair a terminalization cancel that failed transiently. Every path
        # that freezes a row already attempted the Stripe cancel; when that call
        # lost to a network blip it was never retried, so Smart Retries keep
        # dunning a member who has lost access locally — and a retry that
        # succeeds bills a terminal row (paid_while_terminal, refundable only by
        # hand). Re-issuing is idempotent, and the retrieve above already proved
        # Stripe still has a live subscription. Outside the row lock: the sync's
        # transaction has committed by here.
        if sub.is_terminal and stripe_sub.get("status") not in _STRIPE_CLOSED_STATUSES:
            from events.service.subscription.stripe import (
                checkout as subscription_stripe_checkout,  # lazy: avoid import cycle
            )

            subscription_stripe_checkout.cancel_stripe_subscription_best_effort(sub, reason="reconcile_terminal_drift")

        # Ledger backfill: a paid invoice we have no row for means its
        # ``invoice.paid`` was lost for good (redelivery exhausted). The
        # existence check keeps this a strict backfill — an already-known
        # invoice (SUCCEEDED or REFUNDED) is never touched.
        latest_invoice = stripe_sub.get("latest_invoice")
        if (
            isinstance(latest_invoice, dict)
            and latest_invoice.get("id")
            and latest_invoice.get("status") == "paid"
            and not MembershipPayment.objects.filter(stripe_invoice_id=latest_invoice["id"]).exists()
        ):
            try:
                subscription_stripe_sync.record_stripe_payment_from_invoice(dict(latest_invoice), succeeded=True)
            except stripe_sdk.error.StripeError, ValueError:
                # One subscription's unresolvable invoice (e.g. its stub Price can't be read)
                # must not abort the sweep for every subscription after it.
                counters["errors"] += 1
                logger.exception(
                    "subscription_reconcile_ledger_backfill_failed",
                    subscription_id=str(sub_id),
                    stripe_invoice_id=latest_invoice["id"],
                )
                continue
            counters["ledger_backfilled"] += 1
            logger.info(
                "subscription_reconcile_ledger_backfilled",
                subscription_id=str(sub_id),
                stripe_invoice_id=latest_invoice["id"],
            )

    logger.info("reconcile_stripe_subscriptions_done", **counters)
    return counters


@shared_task(name="events.resync_org_subscription_fees")
def resync_org_subscription_fees(org_id: str) -> "FeeResyncCounters":
    """Resync ``application_fee_percent`` on an org's live Stripe subscriptions.

    Dispatched by the :mod:`events.service.vies_service` wrappers whenever an
    org's VAT-status change moves its effective fee percent (the VAT gross-up
    frozen into each Stripe Subscription at Checkout). Per-subscription Stripe
    failures are logged and counted by the service, not raised — re-running
    is idempotent, and the ``resync_subscription_fees`` management command
    covers stragglers (including schedule-managed rows, which are skipped
    here so a pending downgrade is never dropped).
    """
    from events.models import Organization
    from events.service.subscription.stripe.fees import resync_subscription_application_fees

    org = Organization.objects.get(pk=org_id)
    return resync_subscription_application_fees(org)


@shared_task(name="events.expire_stale_approved_applications")
def expire_stale_approved_applications() -> int:
    """Cancel plan-bearing APPROVED applications whose payment window lapsed.

    An approved applicant who never pays would otherwise sit on the staff board
    forever. Rows with a live (non-terminal) linked subscription are payment in
    flight and are left alone; the stale-pending-checkout sweep and checkout
    webhooks own that lifecycle. The bulk ``update`` skips signals on purpose:
    no membership exists yet for these rows, so there is nothing to sync.

    # ponytail: fixed 30-day window, no applicant notification — revisit if
    # orgs need a configurable window or applicants deserve a courtesy email.

    Returns:
        Number of applications cancelled.
    """
    from events.models import OrganizationMembershipRequest

    cutoff = timezone.now() - datetime.timedelta(days=APPLICATION_PAYMENT_WINDOW_DAYS)
    non_terminal = [
        status
        for status in MembershipSubscription.SubscriptionStatus.values
        if status not in MembershipSubscription.TERMINAL_STATUSES
    ]
    cancelled = (
        OrganizationMembershipRequest.objects.filter(
            status=OrganizationMembershipRequest.Status.APPROVED,
            plan__isnull=False,
            updated_at__lt=cutoff,
        )
        # A row whose linked subscription is non-terminal AND still the applicant's is payment in flight.
        # NULL subscriptions survive the exclude (NULL never matches __in).
        .exclude(models.Q(subscription__status__in=non_terminal) & models.Q(subscription__user_id=models.F("user_id")))
        # Bulk update bypasses auto_now — stamp updated_at so the row records
        # its actual cancellation time, not the stale approval timestamp.
        .update(status=OrganizationMembershipRequest.Status.CANCELLED, updated_at=timezone.now())
    )
    if cancelled:
        logger.info("stale_approved_applications_cancelled", count=cancelled)
    return cancelled


@shared_task(name="events.expire_unpaid_offline_subscriptions")
def expire_unpaid_offline_subscriptions() -> int:
    """Cancel never-paid OFFLINE subscriptions whose payment window lapsed, and tell the person.

    A joiner who never pays would otherwise hold a PENDING row (and a held member slot) forever.
    The window runs from the later of the subscription's creation and its last payment activity (a
    payment created or updated since the cutoff, e.g. voided after a long-paid run, keeps it alive).
    Subscriptions with a SUCCEEDED or REFUNDED payment are never swept (same key as the close).
    Only rows whose member is held for them are swept: ``AWAITING_PAYMENT`` or missing, or an ACTIVE
    member on a *different* tier (a free member upgrading). A legacy row (ACTIVE member at the plan's
    tier, created before the awaiting state existed) was trusted by staff and is left alone.

    Returns:
        Number of subscriptions cancelled.
    """
    from accounts.models import RevelUser
    from events.models import OrganizationMember
    from events.service.subscription.notifications import dispatch_unpaid_offline_lapsed
    from events.utils.membership_access import awaiting_payment_memberships, eligible_memberships, is_eligible_status
    from events.utils.subscription_payment import is_never_paid_offline, is_never_paid_on_offline_plan

    cutoff = timezone.now() - datetime.timedelta(days=APPLICATION_PAYMENT_WINDOW_DAYS)
    holder = {"organization_id": models.OuterRef("organization_id"), "user_id": models.OuterRef("user_id")}
    members = OrganizationMember.objects.filter(
        organization_id=models.OuterRef("organization_id"), user_id=models.OuterRef("user_id")
    )
    candidate_ids = list(  # a list, not .iterator(): PgBouncer breaks server-side cursors
        annotate_last_payment_updated_at(
            MembershipSubscription.objects.filter(
                status=MembershipSubscription.SubscriptionStatus.PENDING,
                plan__payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
                # Entry-origin rows (#1874) are never swept, also after they moved to an account.
                record__isnull=True,
            )
        )
        # The window ends at ``payment_due_by`` (events.utils.subscription_payment): the later of creation
        # and last payment activity, plus the window.
        .alias(payment_anchor=payment_anchor_expression())
        .filter(payment_anchor__lt=cutoff)
        .exclude(
            models.Exists(
                MembershipPayment.objects.filter(
                    subscription=models.OuterRef("pk"),
                    status__in=(MembershipPayment.PaymentStatus.SUCCEEDED, MembershipPayment.PaymentStatus.REFUNDED),
                )
            )
        )
        .filter(
            ~models.Exists(members)
            | models.Q(held_member=False)  # the member pre-existed and is left alone: nothing to protect
            | models.Exists(awaiting_payment_memberships().filter(**holder))
            | models.Exists(eligible_memberships().filter(**holder).exclude(tier_id=models.OuterRef("plan__tier_id")))
        )
        .order_by("created_at", "pk")
        .values_list("pk", "user_id")
    )
    cancelled = 0
    for sub_id, user_id in candidate_ids:
        with transaction.atomic():
            # Same lock order as open_offline_subscription: user first, then the subscription.
            RevelUser.objects.select_for_update(no_key=True).get(pk=user_id)
            sub = (
                MembershipSubscription.objects.select_for_update(of=("self",))
                .select_related("plan__tier", "organization", "user")
                .get(pk=sub_id)
            )
            if not (is_never_paid_offline(sub) and is_never_paid_on_offline_plan(sub)):
                continue  # paid, refunded or cancelled since the candidate query
            if sub.held_member is None:
                # Legacy row: re-apply the A6 eligibility under the member lock (staff may have moved the
                # member onto the plan's tier since the candidate query); an ACTIVE member there is protected.
                member = (
                    OrganizationMember.objects.select_for_update(of=("self",))
                    .filter(organization_id=sub.organization_id, user_id=user_id)
                    .first()
                )
                if member is not None and is_eligible_status(member.status) and member.tier_id == sub.plan.tier_id:
                    continue
            sub.status = MembershipSubscription.SubscriptionStatus.CANCELLED
            sub.cancelled_at = timezone.now()
            sub.save(update_fields=["status", "cancelled_at", "updated_at"])
            transaction.on_commit(functools.partial(dispatch_unpaid_offline_lapsed, sub))
            cancelled += 1
    if cancelled:
        logger.info("unpaid_offline_subscriptions_expired", count=cancelled)
    return cancelled
