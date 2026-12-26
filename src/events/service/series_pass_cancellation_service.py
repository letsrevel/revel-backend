"""Series pass cancellation: held-pass expiry (atomic claim and release) and holder cancellation."""

import functools
import typing as t
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import F, QuerySet
from django.shortcuts import get_object_or_404
from django.utils import timezone

from accounts.models import RevelUser
from common.exception_logging import error_summary
from events.models import (
    HeldSeriesPass,
    Payment,
    Refund,
    SeriesPass,
    Ticket,
    TicketTier,
)
from events.models.ticket import CancellationSource
from events.service import (
    refund_service,
    ticket_service,
)
from notifications.signals.series_pass import send_series_pass_cancelled

logger = structlog.get_logger(__name__)

_ZERO = Decimal("0.00")


def _claim_and_release_pending_pass(held_pass: HeldSeriesPass) -> bool:
    """Atomically claim one PENDING held pass to CANCELLED and floor-release its SeriesPass counter.

    Shared by ``expire_stranded_held_passes`` (session-keyed) and
    ``expire_held_passes_for_tickets`` (ticket-keyed). Atomic claim: overlapping
    expiry routes (beat sweep, ``payment_intent.canceled`` webhook, user
    ``cancel_pending_checkout``) can each snapshot the same PENDING pass — only the
    route that wins this conditional UPDATE may decrement the pass counter, or
    concurrent claims would double-release it.

    Returns:
        True if this call won the claim (and released the counter).
    """
    claimed = HeldSeriesPass.objects.filter(pk=held_pass.pk, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING).update(
        status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
    )
    if claimed != 1:
        return False
    SeriesPass.objects.filter(pk=held_pass.series_pass_id, quantity_sold__gt=0).update(
        quantity_sold=F("quantity_sold") - 1
    )
    logger.info(
        "series_pass_stranded_checkout_expired",
        held_pass_id=str(held_pass.id),
        series_pass_id=str(held_pass.series_pass_id),
        stripe_session_id=held_pass.stripe_session_id,
    )
    return True


def expire_stranded_held_passes(session_ids: t.Collection[str]) -> int:
    """Cancel PENDING held passes whose Stripe checkout session is dead.

    Shared by every online-payment expiry route that only has the Stripe session id
    to key off of — currently the ``payment_intent.canceled`` webhook — so an
    abandoned or expired pass checkout never strands the buyer: the pass flips to
    CANCELLED (freeing the conditional unique constraint for a re-purchase) and
    ``SeriesPass.quantity_sold`` is floor-decremented.

    Tier counters are intentionally NOT touched here — each expiry route already
    releases tier capacity per ticket.

    Args:
        session_ids: Stripe checkout session ids whose payments expired/died.

    Returns:
        The number of held passes cancelled.
    """
    ids = [sid for sid in session_ids if sid]
    if not ids:
        return 0
    stranded = list(
        HeldSeriesPass.objects.filter(stripe_session_id__in=ids, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING)
    )
    return sum(1 for held_pass in stranded if _claim_and_release_pending_pass(held_pass))


def expire_held_passes_for_tickets(ticket_ids: t.Collection[UUID]) -> int:
    """Cancel PENDING held passes reachable from the given (about-to-be-reclaimed) tickets.

    Session-id-agnostic reclaim for #632: a reserved-but-not-sessioned series pass
    has held_pass.stripe_session_id="" so expire_stranded_held_passes (session-keyed)
    can't find it. The tickets always link to the held pass (materialize_tickets),
    so we reclaim via them — works for sessioned AND un-sessioned reserves. Mirrors
    expire_stranded_held_passes' atomic-claim + SeriesPass.quantity_sold
    floor-decrement (both share ``_claim_and_release_pending_pass``).

    Tier counters are intentionally NOT touched here — each expiry route already
    releases tier capacity per ticket.

    Args:
        ticket_ids: Ids of tickets about to be reclaimed by an expiry route.

    Returns:
        The number of held passes cancelled.
    """
    if not ticket_ids:
        return 0
    stranded = list(
        HeldSeriesPass.objects.filter(
            tickets__id__in=ticket_ids, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING
        ).distinct()
    )
    return sum(1 for held_pass in stranded if _claim_and_release_pending_pass(held_pass))


def _expire_stripe_session(held_pass: HeldSeriesPass) -> None:
    """Best-effort expiry of the pass's pending Stripe Checkout session.

    Prevents a buyer completing payment on a session whose pass the organizer just
    cancelled. Already-expired/completed sessions raise ``InvalidRequestError`` —
    tolerated (logged): the pass is cancelled either way and the
    ``checkout.session.completed`` handler refuses to resurrect cancelled tickets.
    """
    import stripe
    from django.conf import settings

    expire_kwargs: dict[str, t.Any] = {}
    org_stripe_account = held_pass.series_pass.event_series.organization.stripe_account_id
    if org_stripe_account and org_stripe_account != settings.STRIPE_ACCOUNT:
        expire_kwargs["stripe_account"] = org_stripe_account
    try:
        stripe.checkout.Session.expire(held_pass.stripe_session_id, **expire_kwargs)
    except stripe.error.StripeError as exc:
        logger.warning(
            "series_pass_session_expire_failed",
            held_pass_id=str(held_pass.id),
            stripe_session_id=held_pass.stripe_session_id,
            error=error_summary(exc),
        )


def _cancel_locked_tickets(tickets: list[Ticket], cancelled_by: RevelUser, reason: str, now: datetime) -> int:
    """Cancel already-locked pass tickets and release one unit of each tier (floored at zero)."""
    for ticket in tickets:
        ticket.status = Ticket.TicketStatus.CANCELLED
        ticket.cancelled_at = now
        ticket.cancelled_by = cancelled_by
        ticket.cancellation_source = CancellationSource.ORGANIZER
        ticket.cancellation_reason = reason
        ticket.save(
            update_fields=[
                "status",
                "cancelled_at",
                "cancelled_by",
                "cancellation_source",
                "cancellation_reason",
            ]
        )
        TicketTier.objects.filter(pk=ticket.tier_id, quantity_sold__gt=0).update(quantity_sold=F("quantity_sold") - 1)
    return len(tickets)


def _late_free_ticket_ids(late: QuerySet[Ticket], held_pass_pk: t.Any) -> list[t.Any]:
    """Return the ids of ``late`` tickets that have no Payment; log any that have one.

    Only free tickets are expected here: extension and activation backfill create no Payment.
    A ticket with a Payment is not expected. This call does not cancel or refund it; it logs it
    for a manual decision, because its Payment was not locked before the pass lock.
    """
    rows = list(late.values_list("pk", "payment"))
    for ticket_id, payment_id in rows:
        if payment_id is not None:
            logger.warning(
                "series_pass_cancel_skipped_late_paid_ticket", ticket_id=str(ticket_id), held_pass_id=str(held_pass_pk)
            )
    return [ticket_id for ticket_id, payment_id in rows if payment_id is None]


def cancel_held_pass(
    held_pass: HeldSeriesPass,
    cancelled_by: RevelUser,
    reason: str | None = None,
) -> HeldSeriesPass:
    """Organizer-initiated cancellation of an entire series pass.

    Cancels every future, non-checked-in ticket materialized from ``held_pass``;
    past-event and checked-in tickets are left untouched. "Future" is decided when the
    cancel starts for the tickets it already holds. Free tickets added while it waits on
    the pass lock are cancelled with the rest. A ticket with a Payment added in that window
    is not cancelled or refunded; it is logged (``series_pass_cancel_skipped_late_paid_ticket``)
    for a manual decision. Later steps re-check only the ticket status. Refunds any
    successfully-paid ticket (a pass paid online may be mapped to offline/free
    tiers — the Payment row, not the tier's payment method, is authoritative),
    decrements each cancelled ticket's tier ``quantity_sold`` and the pass's own
    ``quantity_sold``, then marks the pass itself CANCELLED. Cancelling an
    already-CANCELLED pass is an idempotent no-op.

    Per-ticket saves in the loop below never emit per-ticket TICKET_CANCELLED
    notifications (``notifications/signals/ticket.py`` gates on ``held_pass_id``);
    instead, a single SERIES_PASS_CANCELLED notification fires to the holder and
    org staff/owners once the cancellation actually commits, carrying the total
    refunded amount and cancelled-ticket count.

    For a PENDING pass with a live Stripe checkout session, the pending Payment
    rows are marked FAILED (so the payment-expiry sweep can't re-release the tier
    capacity this cancellation already freed) and the session is expired at
    Stripe before the SeriesPass, tier and ticket locks, so a late buyer payment
    can't slip through.

    Args:
        held_pass: The HeldSeriesPass to cancel.
        cancelled_by: The organizer/staff user performing the cancellation.
        reason: Optional free-text reason recorded on each cancelled ticket.

    Returns:
        The same HeldSeriesPass instance, now with status CANCELLED.

    Note:
        Mirrors ``cancel_ticket_by_user``'s trade-off: Stripe refunds run
        **inside** this transaction, so a Stripe failure rolls back every ticket/tier
        mutation too. Each refund goes through ``refund_service.issue_refund``, keyed by
        ``idempotency_key=f"refund:{payment.pk}:{sequence}:{amount}"``, so a retry cannot
        double-charge, and Stripe's ``charge.refunded`` webhook self-heals the financial
        state even without one.
    """
    if held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED:
        return held_pass

    now = timezone.now()
    refunded_total = _ZERO
    cancelled_count = 0

    held_pass_pk = held_pass.pk

    def _cancellable_tickets() -> QuerySet[Ticket]:
        return Ticket.objects.filter(held_pass_id=held_pass_pk, event__start__gt=now).exclude(
            status__in=[Ticket.TicketStatus.CANCELLED, Ticket.TicketStatus.CHECKED_IN]
        )

    with transaction.atomic():
        # Decide the candidate tickets before the Payment lock. ``event__start`` can change
        # meanwhile (no lock covers it), so later steps re-check only the status of these ids:
        # every ticket this call cancels had its Payment locked and considered for a refund.
        candidate_ids = list(_cancellable_tickets().values_list("pk", flat=True))

        # Lock order: Payment -> HeldSeriesPass -> SeriesPass -> TicketTier -> Ticket
        # (docs/engineering-notes.md). Across the Stripe refunds only the Payment rows (pk
        # order), their new Refund rows and the HeldSeriesPass row are locked. The SeriesPass,
        # tier and ticket rows are locked after the last Stripe call.
        payments = list(
            Payment.objects.select_for_update(of=("self",)).filter(ticket_id__in=candidate_ids).order_by("pk")
        )
        # Re-read under a row lock and re-check the status: the caller's instance is
        # unlocked, so a concurrent cancel (or expiry route) may have committed
        # CANCELLED after the fast-path check above — cancelling again would
        # double-decrement the pass counter and re-release tier capacity.
        held_pass = get_object_or_404(
            HeldSeriesPass.objects.select_for_update(of=("self",)).select_related(
                "series_pass__event_series__organization", "user"
            ),
            pk=held_pass_pk,
        )
        if held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED:
            return held_pass
        # An extension or activation backfill may have committed tickets while we waited on the
        # HeldSeriesPass lock. Free ones need no refund, so they join the set; nothing can add more
        # while we hold the lock. Build the filter only now: ``pk__in`` copies the list when built.
        candidate_ids += _late_free_ticket_ids(_cancellable_tickets().exclude(pk__in=candidate_ids), held_pass_pk)
        # Lazy: each use below (values_list, select_related) runs a fresh query on these ids.
        still_cancellable = Ticket.objects.filter(pk__in=candidate_ids).exclude(
            status__in=[Ticket.TicketStatus.CANCELLED, Ticket.TicketStatus.CHECKED_IN]
        )
        was_pending = held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING
        if was_pending and held_pass.stripe_session_id:
            # Only Payment and HeldSeriesPass are locked here, so the Stripe call is allowed.
            # Expire before the SeriesPass/tier/ticket locks: the buyer must not pay a cancelled pass.
            _expire_stripe_session(held_pass)

        # Statuses can still change before the tier/ticket lock (check-in locks only the tier and the ticket).
        # lock_tier_then_ticket re-reads the set under the row locks, so only tickets that are still
        # cancellable get cancelled. A ticket checked in after its refund keeps its status and its
        # refund, and is logged.
        cancellable_ids = set(still_cancellable.values_list("pk", flat=True))
        refunded_ticket_ids: set[t.Any] = set()
        for payment in payments:
            if payment.ticket_id not in cancellable_ids:
                continue
            if payment.status == Payment.PaymentStatus.SUCCEEDED and payment.stripe_payment_intent_id:
                refund_row = refund_service.issue_refund(
                    payment,
                    amount=None,  # full remaining
                    initiated_by=cancelled_by,
                    reason="series_pass_cancelled",
                    source=Refund.Source.ORGANIZER_API,
                )
                refunded_total += refund_row.amount
                refunded_ticket_ids.add(payment.ticket_id)
            elif payment.status == Payment.PaymentStatus.PENDING:
                # Never-completed checkout: fail the payment so the expiry sweep
                # (which only processes PENDING payments) can't decrement this
                # ticket's tier a second time after we release it below.
                payment.status = Payment.PaymentStatus.FAILED
                payment.save(update_fields=["status"])

        held_pass.status = HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
        held_pass.save(update_fields=["status"])
        # SeriesPass (the UPDATE locks the row), then tier rows, then ticket rows (purchase's order).
        SeriesPass.objects.filter(pk=held_pass.series_pass_id, quantity_sold__gt=0).update(
            quantity_sold=F("quantity_sold") - 1
        )

        locked_tickets = ticket_service.lock_tier_then_ticket(still_cancellable.select_related("tier", "event"))
        locked_ids = {ticket.pk for ticket in locked_tickets}
        for ticket_id in refunded_ticket_ids - locked_ids:
            # Refunded at Stripe, but the ticket changed meanwhile (e.g. a check-in): leave it as it is.
            # The ``charge.refunded`` webhook records the refund.
            logger.warning("cancel_rolled_back_after_refund", ticket_id=str(ticket_id), held_pass_id=str(held_pass.pk))
        cancelled_count = _cancel_locked_tickets(locked_tickets, cancelled_by, reason or "", now)

    # Only reached when this call actually performed the cancellation (both early
    # returns above exit the function first), so a repeat cancel can't double-notify.
    transaction.on_commit(
        functools.partial(send_series_pass_cancelled, held_pass.pk, refunded_total, cancelled_count, reason or "")
    )

    return held_pass
