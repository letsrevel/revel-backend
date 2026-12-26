"""Membership subscription *plan* management — CRUD plus price migration.

Split out of :mod:`events.service.subscription.lifecycle` (which owns the
per-subscription state machine) so each module stays well inside the
1000-line cap: this one only ever operates on a
:class:`~events.models.MembershipSubscriptionPlan` and its Stripe Price,
never on a single subscriber's lifecycle.
"""

import typing as t
from decimal import Decimal

import structlog
from django.db import transaction
from django.db.models import ProtectedError
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.exception_logging import error_summary
from events.models import (
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
)
from events.service.subscription.notifications import _dispatch_price_migration, _format_money, last_paid_amounts
from events.service.subscription.stripe import checkout as stripe_checkout
from events.service.subscription.stripe.base import ensure_stripe_price
from events.service.ticket_service import check_online_payment_prerequisites
from events.utils.subscription_plan_rules import validate_plan_shape
from notifications.enums import NotificationType

logger = structlog.get_logger(__name__)


def _maybe_sync_plan_to_stripe(plan: MembershipSubscriptionPlan) -> MembershipSubscriptionPlan:
    """Provision (or refresh) the Stripe Product+Price for an ONLINE plan.

    No-op for OFFLINE plans. Stripe failures bubble up as ``HttpError`` so the
    controller can return a clean ``502``; the DB transaction rolls back along
    with the plan write so we don't leave a half-provisioned row.

    Raises:
        StripeNotConnectedError: If the organization has no Stripe Connect account.
        BillingInfoRequiredError: If platform fees apply but billing info is incomplete.
    """
    if plan.payment_method != MembershipSubscriptionPlan.PaymentMethod.ONLINE:
        return plan
    # ONLINE plans generate platform fees, so the org must be invoiceable — same
    # gate ONLINE ticket tiers pass through. Runs before ``ensure_stripe_price``
    # (whose own connectivity guard raises a generic 400) so callers get the
    # typed exceptions and their actionable messages.
    check_online_payment_prerequisites(plan.tier.organization)

    return ensure_stripe_price(plan)


@transaction.atomic
def create_plan(
    tier: MembershipTier,
    *,
    name: str,
    price: Decimal,
    currency: str,
    period_unit: str,
    period_count: int = 1,
    description: str = "",
    is_active: bool = True,
    payment_method: str = MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    sales_status: str = MembershipSubscriptionPlan.SalesStatus.OPEN,
    max_subscriptions: int | None = None,
    payment_instructions: str | None = None,
    period_alignment: str = MembershipSubscriptionPlan.PeriodAlignment.ROLLING,
    calendar_start_month: int = 1,
    first_period_pricing: str = MembershipSubscriptionPlan.FirstPeriodPricing.PRORATED,
) -> MembershipSubscriptionPlan:
    """Create a subscription plan for a membership tier.

    For ONLINE plans, also provisions the matching Stripe Product+Price on
    the organization's Connect account.

    A tier's eligibility gates (manual approval / membership questionnaire) and
    its plans coexist: ``/subscribe`` runs the full gate stack before opening
    Checkout, so gate config on a monetized tier is enforced, not inert.
    """
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name=name,
        price=price,
        currency=currency,
        period_unit=period_unit,
        period_count=period_count,
        description=description,
        is_active=is_active,
        payment_method=payment_method,
        sales_status=sales_status,
        max_subscriptions=max_subscriptions,
        payment_instructions=payment_instructions,
        period_alignment=period_alignment,
        calendar_start_month=calendar_start_month,
        first_period_pricing=first_period_pricing,
    )
    return _maybe_sync_plan_to_stripe(plan)


@transaction.atomic
def update_plan(
    plan: MembershipSubscriptionPlan,
    **fields: t.Any,
) -> MembershipSubscriptionPlan:
    """Update a plan and return the updated instance.

    The plan is re-read under a row lock, so the caller's instance is not
    mutated: use the return value. Callers pass only the fields to change;
    full_clean runs on save. When the
    plan is ONLINE and any pricing-shape field changes, the Stripe Price is
    archived and a fresh one created (Stripe Prices are immutable).

    Refuses currency changes when the plan has any non-terminal subscriptions
    — cross-currency migration is risky and out of roadmap; staff must archive
    and create a new plan instead.

    Refuses cadence (``period_unit`` / ``period_count``) changes under the same
    condition (both guards also count subscriptions with a downgrade scheduled
    into this plan via ``pending_plan``; a ``period_count`` edit on a LIFETIME
    plan is not a cadence change). Swapping an ONLINE subscriber onto a Price
    with another interval (``proration_behavior="none"``) depends on the
    subscription's Stripe billing mode: flexible mode stretches the paid
    period without invoicing (observed in test mode, #1423), classic mode
    resets the billing date and charges the new Price at once. Neither is
    acceptable for existing subscribers.

    Also re-checks the (payment method, price, cadence) shape against the
    *merged* post-patch values: ``payment_method`` is not patchable, so a FREE
    plan can never acquire a price and an ONLINE plan can never lose one or
    become LIFETIME.
    """
    if not fields:
        return plan

    # Compare against the committed row, not the caller's instance: concurrent
    # PATCHes on this plan serialize here, so a stale resend of the old cadence
    # cannot revert another PATCH's change. Subscription creation locks the plan
    # row too (``ensure_plan_sales_capacity``: FOR NO KEY UPDATE if capped, FOR KEY SHARE
    # otherwise; both conflict with this FOR UPDATE), so a creation in flight
    # either commits before this read or waits for this transaction (#1427).
    # (A bare FK insert would not serialize: Django's FK constraints are
    # DEFERRABLE INITIALLY DEFERRED, so the FOR KEY SHARE is taken at commit,
    # after this check.) ``of=("self",)`` keeps the tier/org rows unlocked
    # across the Stripe calls below.
    plan = get_object_or_404(
        MembershipSubscriptionPlan.objects.select_for_update(of=("self",)).select_related("tier__organization"),
        pk=plan.pk,
    )

    new_unit = fields.get("period_unit", plan.period_unit)
    if plan.period_alignment == MembershipSubscriptionPlan.PeriodAlignment.CALENDAR and new_unit != plan.period_unit:
        raise HttpError(400, str(_("The billing period of a calendar plan cannot be changed.")))

    shape_error = validate_plan_shape(
        payment_method=plan.payment_method,
        price=fields.get("price", plan.price),
        period_unit=new_unit,
        period_alignment=plan.period_alignment,
        period_count=fields.get("period_count", plan.period_count),
        calendar_start_month=plan.calendar_start_month,
        first_period_pricing=fields.get("first_period_pricing", plan.first_period_pricing),
    )
    if shape_error:
        raise HttpError(400, shape_error)

    new_currency = fields.get("currency")
    currency_changes = new_currency is not None and new_currency.upper() != plan.currency.upper()
    cadence_changes = new_unit != plan.period_unit or (
        # LIFETIME ignores period_count, so editing it there changes nothing.
        new_unit != MembershipSubscriptionPlan.PeriodUnit.LIFETIME
        and fields.get("period_count", plan.period_count) != plan.period_count
    )
    if currency_changes or cadence_changes:
        # A scheduled downgrade (``pending_plan``) already pins this plan's
        # current Stripe Price into the subscriber's schedule.
        if plan.has_live_subscriptions():
            if currency_changes:
                msg = _(
                    "Cannot change currency when active subscriptions exist. Archive and create a new plan instead."
                )
            else:
                msg = _(
                    "Cannot change the billing period when active subscriptions exist. "
                    "Archive and create a new plan instead."
                )
            raise HttpError(400, str(msg))

    for field, value in fields.items():
        setattr(plan, field, value)
    plan.save(update_fields=[*fields.keys(), "updated_at"])
    return _maybe_sync_plan_to_stripe(plan)


@transaction.atomic
def archive_plan(plan: MembershipSubscriptionPlan) -> MembershipSubscriptionPlan:
    """Soft-disable a plan by flipping ``is_active``.

    For ONLINE plans, also archives the Stripe Price so it can't be used for
    new subscriptions. Existing subscribers keep paying their old Price.
    """
    if plan.is_active:
        plan.is_active = False
        plan.save(update_fields=["is_active", "updated_at"])
    if plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.ONLINE:
        stripe_checkout.archive_stripe_price(plan)
    return plan


@transaction.atomic
def delete_plan(plan: MembershipSubscriptionPlan) -> None:
    """Hard-delete a plan.

    Raises 400 if any subscription references it — staff should archive
    instead.
    """
    if plan.subscriptions.exists():
        raise HttpError(400, str(_("Cannot delete a plan with existing subscriptions. Archive it instead.")))
    try:
        plan.delete()
    except ProtectedError as exc:
        # Concurrent ``create_subscription`` slipped in between our existence
        # check and the delete: PROTECT raises ProtectedError which would
        # otherwise bubble up as a 500.
        raise HttpError(400, str(_("Cannot delete a plan with existing subscriptions. Archive it instead."))) from exc


class MigrationError(t.TypedDict):
    """Per-subscription error record produced by :func:`migrate_plan_subscribers`."""

    sub_id: str
    reason: str


class MigrationResult(t.TypedDict):
    """Aggregate result of a :func:`migrate_plan_subscribers` call."""

    migrated: int
    skipped: int
    skipped_schedule_managed: int
    failed: int
    errors: list[MigrationError]


def migrate_plan_subscribers(
    plan: MembershipSubscriptionPlan,
    *,
    initiated_by: RevelUser,
) -> MigrationResult:
    """Force-migrate non-terminal subscriptions on ``plan`` to its current price.

    For ONLINE subs: calls stripe_checkout.update_subscription_price,
    which issues stripe.Subscription.modify(proration_behavior='none'). The new
    price takes effect at the next renewal.

    For OFFLINE subs: no Stripe call; just notifies that next renewal will be
    at the new amount.

    Per-subscription errors are captured in result["errors"]; successful
    migrations are not rolled back. Re-running the endpoint after a partial
    failure is safe: ONLINE subs already on the current Stripe price are
    counted as ``skipped``, and OFFLINE subs whose price-change notice for
    this exact change was already sent are ``skipped`` too — the migration
    writes nothing to an OFFLINE row, so the notification ledger is the
    idempotency anchor that keeps a re-run (staff double-click, acks_late
    redelivery) from re-spamming subscribers.

    Schedule-managed ONLINE subs (a pending downgrade) are counted under
    ``skipped_schedule_managed`` and never touched — same carve-out, and same
    reasons, as :func:`stripe_checkout.resync_subscription_application_fees`.
    Re-run the migration once their schedule releases.

    Subscribers that moved plans or ended since the batch was listed, and
    subscribers left behind because the plan's price changed again mid-run
    (this run's notice quotes the batch price), are also counted as
    ``skipped``; the latter log ``migrate_plan_subscribers_skipped_price_changed_mid_run``
    and need the migration run that second change calls for.
    """
    result: MigrationResult = {
        "migrated": 0,
        "skipped": 0,
        "skipped_schedule_managed": 0,
        "failed": 0,
        "errors": [],
    }
    qs = (
        MembershipSubscription.objects.filter(plan=plan)
        .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
        .select_related("plan", "organization", "user")
    )
    new_price = plan.price

    # One batched anchor query (see ``last_paid_amounts``); ONLINE subs re-read theirs under the lock below.
    old_price_by_sub = last_paid_amounts(qs)

    cadence_of = _memoised_cadence_lookup()

    for sub in qs:
        try:
            if sub.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.ONLINE:
                locked_sub = _swap_online_price_locked(plan, sub, result, cadence_of)
                if locked_sub is None:
                    continue
                sub = locked_sub  # the notice must describe the row actually swapped
                # ...and quote the last payment as of that same locked state (a renewal
                # may have settled since the batch was listed).
                old_price = last_paid_amounts(MembershipSubscription.objects.filter(pk=sub.pk)).get(sub.id)
            else:
                # OFFLINE: no Stripe call. We still dispatch the notification so
                # the subscriber knows next renewal will be at the new amount.
                old_price = old_price_by_sub.get(sub.id)
            offline = sub.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.OFFLINE
            if offline and not _still_on_plan_and_live(sub, plan):
                # OFFLINE: the sub moved plans or ended since the batch was listed.
                result["skipped"] += 1
                continue
            if offline and not _plan_price_unchanged(
                MembershipSubscriptionPlan.objects.only("price", "currency").get(pk=plan.pk), plan
            ):
                _log_left_for_rerun(plan, sub)  # same rule as ONLINE: don't quote a stale price
                result["skipped"] += 1
                continue
            if old_price is None or old_price == new_price:
                # Skip the price-migration notification when there's no prior
                # successful payment to anchor against (would render X→X), or
                # when the subscriber already paid the new price.
                result["migrated"] += 1
                continue
            if offline and _price_migration_already_notified(sub, new_price):
                # OFFLINE re-run safety: nothing on the row records the
                # migration (the last-paid-price anchor stays stale until the
                # next renewal), so dedupe on the already-sent notice.
                result["skipped"] += 1
                continue
            _dispatch_price_migration(sub, old_price=old_price, new_price=new_price)
            result["migrated"] += 1
        except Exception as exc:  # noqa: BLE001 — caught for per-sub reporting
            result["failed"] += 1
            # No exception text: the line below logs the result, and Celery logs what the task returns.
            reason = error_summary(exc)
            result["errors"].append({"sub_id": str(sub.id), "reason": reason})
            logger.error(
                "migrate_plan_subscribers_failed_one",
                plan_id=str(plan.pk),
                subscription_id=str(sub.pk),
                error=reason,
            )

    logger.info(
        "migrate_plan_subscribers_done",
        plan_id=str(plan.pk),
        initiated_by=str(initiated_by.id),
        **result,
    )
    return result


def _memoised_cadence_lookup() -> stripe_checkout.CadenceLookup:
    """A per-run Price cadence lookup that fetches each (Price, Stripe account) once.

    Keyed by the Price being installed and the account it is read on (the locked
    subscription's), so a re-provisioned Price or a changed account is fetched afresh.
    A failed fetch raises before it is stored: that subscriber fails, the next retries.
    """
    cadences: dict[tuple[str, str | None], tuple[str, int] | None] = {}

    def cadence_of(price_id: str, organization: Organization) -> tuple[str, int] | None:
        key = (price_id, organization.stripe_account_id)
        if key not in cadences:
            cadences[key] = stripe_checkout.fetch_price_cadence(price_id, organization)
        return cadences[key]

    return cadence_of


def _swap_online_price_locked(
    plan: MembershipSubscriptionPlan,
    sub: MembershipSubscription,
    result: MigrationResult,
    cadence_of: stripe_checkout.CadenceLookup,
) -> MembershipSubscription | None:
    """Swap one ONLINE subscriber onto the plan's current Price; ``None`` when skipped (counted in ``result``).

    Re-reads the subscription under a row lock: ``change_online_plan`` holds the
    same lock across its Stripe calls and an upgrade re-points ``plan`` before
    it commits, so the two serialize and the swap cannot overwrite a member's
    own change made after the batch query (#1427). Holding one subscription's
    row lock across its own Stripe call matches ``change_online_plan``'s
    per-member blast radius.
    """
    with transaction.atomic():
        locked = (
            MembershipSubscription.objects.select_for_update(of=("self",))
            .select_related("plan", "organization", "user")
            .filter(pk=sub.pk)
            .first()
        )
        if (
            locked is None  # deleted since the batch was listed
            or locked.plan_id != plan.pk
            or locked.status in MembershipSubscription.TERMINAL_STATUSES
        ):
            result["skipped"] += 1
            return None
        if locked.stripe_schedule_id:
            # Stripe rejects a plain ``Subscription.modify`` while a schedule
            # is attached, and releasing the schedule would silently drop the
            # pending plan change. Without this the modify 502s straight into
            # ``failed``, where a staff-triggered batch (202 + logs only)
            # reads as a Stripe outage rather than the deliberate carve-out
            # it is.
            result["skipped_schedule_managed"] += 1
            logger.warning(
                "migrate_plan_subscribers_skipped_schedule_managed",
                plan_id=str(plan.pk),
                subscription_id=str(locked.pk),
                schedule_id=locked.stripe_schedule_id,
            )
            return None
        # The select_related plan came from the lock's own statement, so it can predate a
        # concurrent plan edit; re-read it now that the lock is held and target Stripe with it.
        locked.plan = MembershipSubscriptionPlan.objects.get(pk=plan.pk)
        if not _plan_price_unchanged(locked.plan, plan):
            # The plan's price changed again mid-run; this run's notice quotes
            # ``plan.price``, so leave the subscriber to the migration run that
            # change calls for (logged so a non-zero ``skipped`` is not read as done).
            _log_left_for_rerun(plan, locked)
            result["skipped"] += 1
            return None
        if not stripe_checkout.update_subscription_price(locked, cadence_of=cadence_of):
            result["skipped"] += 1
            return None
    return locked


def _still_on_plan_and_live(sub: MembershipSubscription, plan: MembershipSubscriptionPlan) -> bool:
    """True when ``sub`` is still on ``plan`` and non-terminal (re-checked right before an OFFLINE notice)."""
    return (
        MembershipSubscription.objects.filter(pk=sub.pk, plan=plan)
        .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
        .exists()
    )


def _plan_price_unchanged(current: MembershipSubscriptionPlan, snapshot: MembershipSubscriptionPlan) -> bool:
    """True when the plan still bills what this run's notice quotes (a same-amount re-provisioned Price is fine)."""
    return current.price == snapshot.price and current.currency.upper() == snapshot.currency.upper()


def _log_left_for_rerun(plan: MembershipSubscriptionPlan, sub: MembershipSubscription) -> None:
    logger.warning(
        "migrate_plan_subscribers_skipped_price_changed_mid_run",
        plan_id=str(plan.pk),
        subscription_id=str(sub.pk),
    )


def _price_migration_already_notified(subscription: MembershipSubscription, new_price: t.Any) -> bool:
    """True when this subscriber already received the notice for this exact price change."""
    from notifications.models import Notification  # lazy: keep app import edges thin

    plan = subscription.plan
    return Notification.objects.filter(
        user=subscription.user,
        notification_type=NotificationType.SUBSCRIPTION_PRICE_MIGRATION_NOTICE,
        context__organization_slug=subscription.organization.slug,
        context__plan_name=plan.name,
        context__new_amount=_format_money(new_price, plan.currency),
    ).exists()
