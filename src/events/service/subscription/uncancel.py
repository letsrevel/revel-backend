"""Undo a scheduled cancellation on a membership subscription.

Split out of :mod:`events.service.subscription.lifecycle` and
:mod:`events.service.subscription.stripe.checkout` (both at the 1000-line
file-length cap). Holds the exact inverse of
``cancel_subscription(immediate=False)``: clearing ``cancel_at_period_end`` so
the subscription keeps renewing.

Nothing else moves — status, period and payment history are untouched — so this
is only ever a way *back* from a scheduled cancel, never a way to resurrect a
terminalized row (that is what revival is for).
"""

from uuid import UUID

import stripe
import structlog
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from common.exception_logging import error_summary
from events.models import MembershipSubscription, MembershipSubscriptionPlan, OrganizationMember
from events.service.subscription.accountless import refuse_uncancel_of_ended_entry
from events.service.subscription.stripe.payloads import stripe_account_kwargs

logger = structlog.get_logger(__name__)


def _uncancel_on_stripe(subscription: MembershipSubscription, stripe_subscription_id: str) -> None:
    """Clear ``cancel_at_period_end`` on the linked Stripe subscription.

    Mirrors :func:`subscription.stripe.checkout.pause_online_subscription`'s
    failure handling: any Stripe error surfaces as the module-wide retryable
    502 and leaves local state untouched, so we never record a renewal Stripe
    never accepted.
    """
    try:
        stripe.Subscription.modify(
            stripe_subscription_id,
            cancel_at_period_end=False,
            **stripe_account_kwargs(subscription.organization),
        )
    except stripe.error.StripeError as exc:
        logger.error(
            "subscription_stripe_uncancel_failed",
            subscription_id=str(subscription.pk),
            stripe_subscription_id=stripe_subscription_id,
            error=error_summary(exc),
        )
        raise HttpError(502, str(_("Payment processing failed. Please try again later."))) from exc


def _assert_membership_allows_renewal(subscription: MembershipSubscription, *, staff: bool) -> None:
    """Refuse to restart renewals for a suspended or banned member.

    A staff-imposed PAUSE (or ban) suspends access, and
    ``_mirror_status_to_subscriptions`` mirrors it onto the subscription so
    nobody is billed meanwhile. Undoing a scheduled cancellation would put the
    subscription back on the renewal clock — billing for access the member does
    not currently have, and (before the ``sync_member_from_subscription`` fix)
    handing the member a way to clear their own suspension. Membership has to be
    restored first; that is an organizer action, so both the member-facing and
    the staff endpoint are refused here — with caller-appropriate copy, since
    "contact the organizers" is wrong advice when the reader *is* the organizer.
    """
    if subscription.user_id is None:
        return  # account-less (#1874): no member to suspend
    member_status = (
        OrganizationMember.objects.filter(
            organization_id=subscription.organization_id,
            user_id=subscription.user_id,
        )
        .values_list("status", flat=True)
        .first()
    )
    if member_status in (
        OrganizationMember.MembershipStatus.PAUSED,
        OrganizationMember.MembershipStatus.BANNED,
    ):
        message = (
            _("This membership is suspended. Restore the member before resuming renewals.")
            if staff
            else _("This membership is suspended. Contact the organizers to have it restored first.")
        )
        raise HttpError(403, str(message))


@transaction.atomic
def uncancel_subscription(
    subscription: MembershipSubscription, *, staff: bool = False, expected_user_id: UUID | None = None
) -> MembershipSubscription:
    """Clear ``cancel_at_period_end`` so the subscription renews again.

    ``staff`` only selects the copy of the suspended-membership 403 (the staff
    endpoint's reader *is* the organizer); the refusal itself is identical for
    both callers.

    Refuses a terminal row — the cancellation already happened, so there is
    nothing left to undo — a row whose plan has since been archived, with the
    same reason a fresh subscribe would give, and a subscriber whose membership
    is suspended (see :func:`_assert_membership_allows_renewal`). A row that is
    not scheduled to cancel is already in the requested state and returns
    unchanged, mirroring :func:`subscription.lifecycle.pause_subscription`'s
    already-PAUSED no-op.

    For ONLINE (Stripe-managed) subscriptions the flag is cleared on Stripe
    first; the ``customer.subscription.updated`` webhook then re-settles local
    state. As in ``cancel_online_subscription`` the flag is also mirrored
    locally right away so the caller need not wait for the webhook round-trip.
    An ONLINE row with no Stripe link yet (cancelled while its first checkout
    was still pending) takes the local path, exactly as the cancel side does.

    ``expected_user_id`` (the member-facing caller's id) answers 404 when the locked row no longer belongs to
    that user, for example after staff unlinked it from the account (#1874).
    """
    # Same lock protocol as cancel/pause/resume: reload under a row lock that is
    # held across the Stripe call, which serializes this mutation against echo
    # webhooks (see docs/engineering-notes.md).
    subscription = get_object_or_404(
        MembershipSubscription.objects.select_for_update(of=("self",)).select_related(
            "plan", "plan__tier", "organization"
        ),  # not "record": the ended-entry guard must read it after the lock
        pk=subscription.pk,
    )
    if expected_user_id is not None and subscription.user_id != expected_user_id:
        raise HttpError(404, str(_("Not found.")))
    if subscription.is_terminal:
        raise HttpError(400, str(_("Cannot resume renewal on a cancelled or expired subscription.")))
    if not subscription.cancel_at_period_end:
        return subscription
    if not subscription.plan.is_active:
        # Same refusal as ``create_subscription`` / ``_validate_revivable``:
        # keeping the renewal alive would go on billing a retired plan.
        raise HttpError(400, str(_("This plan is archived and no longer accepts new subscriptions.")))
    _assert_membership_allows_renewal(subscription, staff=staff)
    refuse_uncancel_of_ended_entry(subscription)

    if (
        subscription.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.ONLINE
        and subscription.stripe_subscription_id
    ):
        _uncancel_on_stripe(subscription, subscription.stripe_subscription_id)

    subscription.cancel_at_period_end = False
    subscription.save(update_fields=["cancel_at_period_end", "updated_at"])
    logger.info("subscription_uncancelled", subscription_id=str(subscription.pk))
    return subscription
