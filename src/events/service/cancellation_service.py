"""User-initiated ticket cancellation & refund quoting.

Two pure functions (``quote_cancellation``, ``build_cancellation_preview``)
compute refund amounts from a ticket's snapshot; ``cancel_ticket_by_user``
orchestrates the end-to-end flow including Stripe refund and DB mutations.
"""

import typing as t
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import structlog
from django.db import transaction
from pydantic import ValidationError as PydanticValidationError

from common.exception_logging import error_summary
from events.exceptions import StripeRefundFailed as StripeRefundFailed
from events.models import Payment, Refund, Ticket, TicketTier
from events.models.ticket import CancellationBlockReason, CancellationSource
from events.service import discount_code_service, ticket_group
from events.service.offline_payment_state import record_offline_payment_kept
from events.service.waitlist_service import enqueue_waitlist_processing
from events.utils.refund_policy import (
    MAX_CANCELLATION_DEADLINE_MINUTES,
    RefundPolicy,
    effective_cancellation_deadline_minutes,
    validate_refund_policy,
)
from webhooks.service import org_events

logger = structlog.get_logger(__name__)

_ZERO = Decimal("0")
_CENT = Decimal("0.01")


class CancellationNotOwner(Exception):
    """Raised when the caller is not the ticket holder."""


class CancellationBlocked(Exception):
    """Raised when a business rule (ALREADY_CANCELLED, CHECKED_IN, ...) blocks cancellation.

    Attributes:
        reason: The specific ``CancellationBlockReason`` that prevented cancellation.
    """

    def __init__(self, reason: CancellationBlockReason) -> None:
        """Initialize with the blocking reason."""
        super().__init__(str(reason.label))
        self.reason = reason


@dataclass(frozen=True)
class CancellationResult:
    """Outcome of a successful ``cancel_ticket_by_user`` call.

    Attributes:
        ticket: The mutated ticket instance (status == CANCELLED).
        refund_amount: The refund issued (``Decimal("0")`` for free/offline tickets).
        currency: ISO-4217 currency code matching the refund.
        refund_status: ``Payment.RefundStatus`` value, or ``None`` for offline/free.
    """

    ticket: Ticket
    refund_amount: Decimal
    currency: str
    refund_status: str | None


@dataclass(frozen=True)
class RefundWindowDto:
    """One segment of the refund-vs-time curve for UI rendering."""

    refund_percentage: Decimal
    refund_amount: Decimal
    effective_until: datetime


@dataclass(frozen=True)
class RefundQuote:
    """Result of ``quote_cancellation``."""

    can_cancel: bool
    reason: CancellationBlockReason | None
    refund_amount: Decimal
    currency: str
    deadline: datetime | None


@dataclass(frozen=True)
class CancellationPreview:
    """Full preview payload for the preview endpoint."""

    can_cancel: bool
    reason: CancellationBlockReason | None
    refund_amount: Decimal
    currency: str
    deadline: datetime | None
    flat_fee: Decimal
    payment_method: str
    windows: list[RefundWindowDto] = field(default_factory=list)
    policy_snapshot: RefundPolicy | None = None


def _ticket_currency(ticket: Ticket) -> str:
    payment = getattr(ticket, "payment", None)
    if payment is not None:
        return str(payment.currency)
    return str(ticket.tier.currency)


def _ticket_amount(ticket: Ticket) -> Decimal:
    """Per-ticket refundable gross amount. Online → payment.amount; otherwise 0."""
    payment = getattr(ticket, "payment", None)
    if payment is None:
        return _ZERO
    if ticket.tier.payment_method != TicketTier.PaymentMethod.ONLINE:
        return _ZERO
    return Decimal(payment.amount)


def _remaining_refundable(ticket: Ticket) -> Decimal:
    """The payment's remaining refundable amount (gross − non-FAILED refund rows), 0 if no payment."""
    from events.service import refund_service

    payment = getattr(ticket, "payment", None)
    if payment is None:
        return _ZERO
    return refund_service.remaining_refundable(payment)


def _deadline(ticket: Ticket) -> datetime:
    minutes = effective_cancellation_deadline_minutes(
        ticket.tier.cancellation_deadline_minutes, ticket.tier.cancellation_deadline_hours
    )
    if minutes is None:
        return ticket.event.start
    return ticket.event.start - timedelta(minutes=minutes)


def _load_snapshot(ticket: Ticket) -> RefundPolicy | None:
    """Load the snapshot, tolerating malformed historical data.

    Malformed stored data falls back to "no refund" rather than 500ing the preview.
    Logged for ops visibility.
    """
    try:
        return validate_refund_policy(ticket.refund_policy_snapshot)
    except PydanticValidationError as exc:
        logger.warning(
            "refund_policy_snapshot_invalid",
            ticket_id=str(ticket.id),
            error=error_summary(exc),
        )
        return None


def _block_reason(ticket: Ticket, now: datetime) -> CancellationBlockReason | None:
    if ticket.held_pass_id is not None:
        # Series-pass tickets are never user-cancellable, regardless of ticket state
        # (including an already-cancelled pass ticket) — only the organizer can cancel
        # the whole pass via series_pass_service.cancel_held_pass.
        return CancellationBlockReason.PART_OF_SERIES_PASS
    if ticket.status == Ticket.TicketStatus.CANCELLED:
        return CancellationBlockReason.ALREADY_CANCELLED
    if ticket.status == Ticket.TicketStatus.CHECKED_IN:
        # A group (#1770) is cancelled as one and the lead speaks for it: a checked-in lead means the group is in.
        return CancellationBlockReason.CHECKED_IN
    if now >= ticket.event.start:
        return CancellationBlockReason.EVENT_STARTED
    if not ticket.tier.allow_user_cancellation:
        return CancellationBlockReason.NOT_PERMITTED
    if now > _deadline(ticket):
        return CancellationBlockReason.PAST_DEADLINE
    return None


def _refund_for_tier(gross: Decimal, tier_pct: Decimal, flat_fee: Decimal) -> Decimal:
    """Per-tier refund: ``gross × pct / 100 − flat_fee``, clamped to zero, quantized to cents.

    Single source of truth for the refund formula — used by both ``_compute_refund``
    (live quote against the user's current ``minutes_remaining``) and ``_derive_windows``
    (preview of every window's refund amount). Keeps quote and preview from drifting.
    """
    adjusted = (gross * tier_pct) / Decimal(100) - flat_fee
    if adjusted <= _ZERO:
        return _ZERO
    return adjusted.quantize(_CENT, rounding=ROUND_HALF_UP)


def _compute_refund(policy: RefundPolicy, minutes_remaining: Decimal, gross: Decimal) -> Decimal:
    for tier in policy.tiers:
        # Same clamp as the preview windows, so both agree for a stored bracket past the write bound (#1949).
        if minutes_remaining >= min(tier.minutes_before_event, MAX_CANCELLATION_DEADLINE_MINUTES):
            return _refund_for_tier(gross, tier.refund_percentage, policy.flat_fee)
    return _ZERO


def quote_cancellation(ticket: Ticket, now: datetime) -> RefundQuote:
    """Compute whether ``ticket`` can be cancelled and the refund amount if so.

    Not pure: when the policy-computed refund is > 0, this reads
    ``payment.refunds.all()`` (via ``_remaining_refundable``) to cap the quote at
    what a prior partial refund left outstanding (#865) — a DB query unless the
    caller already prefetched ``payment__refunds`` on ``ticket``. Ownership
    (NOT_OWNER) is enforced by the controller, not here.

    Args:
        ticket: The ticket to evaluate. Prefetch ``payment__refunds`` to avoid an
            extra query when the ticket has a prior refund.
        now: The current datetime (timezone-aware). Injected for testability.

    Returns:
        A ``RefundQuote`` describing whether cancellation is allowed and the
        computed refund amount.
    """
    reason = _block_reason(ticket, now)
    currency = _ticket_currency(ticket)
    deadline = _deadline(ticket)

    if reason is not None:
        return RefundQuote(
            can_cancel=False,
            reason=reason,
            refund_amount=_ZERO,
            currency=currency,
            deadline=deadline,
        )

    gross = _ticket_amount(ticket)
    policy = _load_snapshot(ticket)
    if policy is None or gross == _ZERO:
        return RefundQuote(
            can_cancel=True,
            reason=None,
            refund_amount=_ZERO,
            currency=currency,
            deadline=deadline,
        )

    # Convert timedelta → Decimal minutes without going through float. ``total_seconds()``
    # returns a float, and ``Decimal(float)`` carries binary-float artifacts (e.g.
    # ``Decimal(0.1) → Decimal('0.10000000000000000555…')``) which can flip the
    # ``minutes_remaining >= tier.minutes_before_event`` comparison for users cancelling
    # exactly on a tier edge (T-2880min ± a few µs). Sum the timedelta components instead.
    delta = ticket.event.start - now
    total_microseconds = delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds
    minutes_remaining = Decimal(total_microseconds) / Decimal(60_000_000)
    refund = _compute_refund(policy, minutes_remaining, gross)
    # Policy math stays gross-based (the preview windows display policy tiers),
    # but the quoted amount must never exceed what is actually still refundable —
    # a prior organizer partial refund (#865) reduces the remainder while the
    # ticket stays ACTIVE.
    if refund > _ZERO:
        refund = min(refund, _remaining_refundable(ticket))
    return RefundQuote(
        can_cancel=True,
        reason=None,
        refund_amount=refund,
        currency=currency,
        deadline=deadline,
    )


def _derive_windows(
    policy: RefundPolicy,
    event_start: datetime,
    gross: Decimal,
) -> list[RefundWindowDto]:
    windows: list[RefundWindowDto] = []
    for tier in policy.tiers:
        amount = _refund_for_tier(gross, tier.refund_percentage, policy.flat_fee)
        windows.append(
            RefundWindowDto(
                refund_percentage=tier.refund_percentage,
                refund_amount=amount,
                # Clamp: a stored bracket from before the write bound must not overflow the date maths (#1949).
                effective_until=event_start
                - timedelta(minutes=min(tier.minutes_before_event, MAX_CANCELLATION_DEADLINE_MINUTES)),
            )
        )
    return windows


def build_cancellation_preview(ticket: Ticket, now: datetime) -> CancellationPreview:
    """Build the full preview DTO powering the UI timeline + decision state.

    Args:
        ticket: The ticket to preview cancellation for.
        now: The current datetime (timezone-aware). Injected for testability.

    Returns:
        A ``CancellationPreview`` with per-window breakdown and current quote.
    """
    ticket = ticket_group.lead_of(ticket)  # a group (#1770) shows the lead's money, whichever member is given
    quote = quote_cancellation(ticket, now)
    policy = _load_snapshot(ticket)
    gross = _ticket_amount(ticket)
    windows = _derive_windows(policy, ticket.event.start, gross) if policy is not None and gross > _ZERO else []
    flat_fee = policy.flat_fee if policy is not None else _ZERO
    return CancellationPreview(
        can_cancel=quote.can_cancel,
        reason=quote.reason,
        refund_amount=quote.refund_amount,
        currency=quote.currency,
        deadline=quote.deadline,
        flat_fee=flat_fee,
        payment_method=ticket.tier.payment_method,
        windows=windows,
        policy_snapshot=policy,
    )


def cancel_ticket_by_user(
    ticket: Ticket,
    user: t.Any,
    reason: str,
    now: datetime,
) -> CancellationResult:
    """Run the full user-initiated cancellation flow atomically.

    Validates ownership and business rules, optionally issues a Stripe refund,
    then mutates the ticket and tier rows within a single transaction.

    Args:
        ticket: The ticket to cancel. Must be fully loaded (tier, event, payment).
        user: The requesting user. Must match ``ticket.user``.
        reason: Free-text cancellation reason supplied by the user.
        now: Current datetime (timezone-aware). Injected for testability.

    Returns:
        A ``CancellationResult`` describing the outcome.

    Raises:
        CancellationNotOwner: caller is not the ticket holder.
        CancellationBlocked: business-rule guard failed.
        StripeRefundFailed: Stripe refund API call failed.
        RefundInsufficientBalanceError: Stripe declined the refund for lack of
            connected-account funds (``refund_service.issue_refund``).
        NothingToRefundError: the payment has no refundable Stripe charge, or
            is already fully refunded (should not occur on this path in
            practice — the quote already gates on ``refund_amount > 0`` and an
            online tier — but propagates from ``issue_refund`` regardless).
        HttpError: 400 if the resolved refund amount somehow falls outside
            ``(0, remaining]`` (same practical-unreachability caveat as above).

    Note:
        The Stripe ``Refund.create`` call happens **inside** the
        ``transaction.atomic()`` block. The trade-off is intentional:

        * **No double-charge.** ``idempotency_key=f"refund:{payment.pk}:{sequence}:{amount}"``
          (``refund_service.issue_refund``) guarantees that a retry with the
          same sequence/amount returns the same refund object, not a new
          one. So if the post-Stripe DB writes raise and the transaction
          rolls back, a user-driven retry produces the correct end state
          without charging twice.
        * **Self-healing via webhook.** Even without a retry, Stripe sends
          ``charge.refunded`` seconds later. ``handle_charge_refunded`` is
          record-only: it matches the refund to the ``Refund`` row via the
          ``refund_id`` metadata (``issue_refund`` keeps sending it) and
          flips that row PENDING → SUCCEEDED, updating ``Payment``'s
          denormalized totals. It never re-cancels the ticket or touches
          ``quantity_sold`` — the local cancel above already committed both,
          synchronously, in this flow — so ``cancellation_source`` stays
          ``USER``, ``cancelled_by`` stays this user, and
          ``cancellation_reason`` keeps the caller's text.
        * **Lock contention is bounded.** Only the Payment (and its new
          Refund row) is locked across the Stripe call. The tier and ticket
          rows are locked after Stripe returns (Payment -> TicketTier ->
          Ticket, see ``docs/engineering-notes.md``), so concurrent cancels of
          *other* tickets on the same tier do not wait for the network call.
        * **A changed ticket rolls back only the final step.** If the ticket
          changed before the tier and ticket locks (a ticket without a Payment is
          serialized only by them), the status change is rolled back, any Refund
          row stays, and ``cancel_rolled_back_after_refund`` is logged.

        The alternative — calling Stripe outside the transaction with a
        two-phase ``PENDING_CANCELLATION`` state and a janitor task — costs
        ~100 LoC of new control flow + a migration to recover audit-field
        accuracy on a single-digit-ppm failure path. Not worth it given
        webhook self-healing already covers the financial outcome.
    """
    if ticket.user_id != user.id:
        raise CancellationNotOwner()
    # A group (#1770) is cancelled as one, and the lead carries its money: a companion id acts on the lead.
    ticket = ticket_group.lead_of(ticket)
    if ticket.user_id != user.id:  # one owner per group; a split group must never cancel another user's lead
        raise CancellationNotOwner()

    quote = quote_cancellation(ticket, now)
    if not quote.can_cancel:
        # reason is guaranteed non-None when can_cancel is False
        assert quote.reason is not None
        raise CancellationBlocked(quote.reason)

    with transaction.atomic():
        # Lock order: Payment -> TicketTier -> Ticket (docs/engineering-notes.md). Every path
        # that changes a ticket with a Payment locks the Payment first, so the ticket status
        # read below cannot change under us.
        # A group locks the Payment rows of all its members; ``payment`` is the lead's.
        payment: Payment | None = next(
            (p for p in ticket_group.lock_payments(ticket) if p.ticket_id == ticket.pk), None
        )
        current = Ticket.objects.filter(pk=ticket.pk).first()
        if current is None:  # a reclaim deleted the ticket while we waited on the Payment lock
            raise CancellationBlocked(CancellationBlockReason.ALREADY_CANCELLED)
        _raise_if_not_cancellable(current)

        # Online tickets with refund > 0 -> hit Stripe before mutating local state. Only the
        # Payment (and its new Refund row) is locked across that call: never the tier or ticket.
        refund_status, actual_refund_amount = _refund_if_required(ticket, payment, quote, user)

        # Now lock tier, then ticket, and re-check: two concurrent cancels must not both
        # decrement quantity_sold, and a ticket without a Payment has no other lock. The nested atomic is a
        # savepoint: if the re-check fails after a refund, only this step rolls back and the
        # Refund row stays, so the ``charge.refunded`` webhook can record the refund.
        block: CancellationBlocked | None = None
        locked_ticket: Ticket | None = None
        try:
            with transaction.atomic():
                locked_ticket = _lock_and_finalize(ticket, user, reason, now, actual_refund_amount, quote.currency)
        except CancellationBlocked as exc:
            if refund_status is None:
                raise
            block = exc
            logger.warning("cancel_rolled_back_after_refund", ticket_id=str(ticket.pk), reason=str(exc.reason))
        except Exception:
            if refund_status is not None:
                logger.warning("cancel_rolled_back_after_refund", ticket_id=str(ticket.pk), exc_info=True)
            raise

    if block is not None:
        raise block
    assert locked_ticket is not None
    return CancellationResult(
        ticket=locked_ticket,
        refund_amount=actual_refund_amount,
        currency=quote.currency,
        refund_status=refund_status,
    )


def _lock_and_finalize(
    ticket: Ticket, user: t.Any, reason: str, now: datetime, refund_amount: Decimal, currency: str
) -> Ticket:
    """Lock the tier and the whole group, re-check it and cancel it; return the locked lead (#1770 for a group)."""
    locked_ticket, companions = ticket_group.split(
        ticket_group.lock_members(ticket, "tier", "event__organization"), ticket
    )
    if locked_ticket is None:  # a ticket with no Payment can be deleted by a cascade meanwhile
        raise CancellationBlocked(CancellationBlockReason.ALREADY_CANCELLED)
    _raise_if_not_cancellable(locked_ticket)
    _finalize_cancellation(locked_ticket, user, reason, now, refund_amount, currency, companions)
    return locked_ticket


def _raise_if_not_cancellable(ticket: Ticket) -> None:
    """Raise ``CancellationBlocked`` when the ticket is already CANCELLED or CHECKED_IN."""
    if ticket.status == Ticket.TicketStatus.CANCELLED:
        raise CancellationBlocked(CancellationBlockReason.ALREADY_CANCELLED)
    if ticket.status == Ticket.TicketStatus.CHECKED_IN:
        raise CancellationBlocked(CancellationBlockReason.CHECKED_IN)


def _refund_if_required(
    ticket: Ticket, payment: Payment | None, quote: RefundQuote, user: t.Any
) -> tuple[str | None, Decimal]:
    """Issue a Stripe refund when the ticket is an online paid ticket with refund > 0.

    Must run inside ``cancel_ticket_by_user``'s atomic block, with ``payment`` already
    locked by the caller. Only the Payment (and the new Refund row) is locked across
    the Stripe call. Returns ``(refund_status, actual_amount)``: ``actual_amount`` is
    the amount actually issued to Stripe — capped under the row lock, which may be
    less than ``quote.refund_amount`` when a concurrent organizer/webhook refund
    landed between the pre-atomic quote and this lock. Callers must report this
    capped amount, not the pre-lock quote, so notifications and the API response
    stay truthful. Returns ``(None, Decimal("0"))`` when no refund applies.
    """
    from events.service import refund_service

    if (
        ticket.tier.payment_method == TicketTier.PaymentMethod.ONLINE
        and payment is not None
        and payment.stripe_payment_intent_id
        and quote.refund_amount > _ZERO
    ):
        # Re-cap under the row lock: the quote is already remaining-aware, but a
        # concurrent organizer/webhook refund may have landed between the
        # pre-atomic quote and this lock. A zero remainder means the money has
        # already been returned — the cancellation itself must still proceed.
        amount = min(quote.refund_amount, refund_service.remaining_refundable(payment))
        if amount <= _ZERO:
            return None, _ZERO
        refund_service.issue_refund(
            payment,
            amount=amount,
            initiated_by=user,
            reason="user_cancellation",
            source=Refund.Source.USER_CANCELLATION,
        )
        return str(Payment.RefundStatus.PENDING), amount
    return None, _ZERO


def _finalize_cancellation(
    locked_ticket: Ticket,
    user: t.Any,
    reason: str,
    now: datetime,
    refund_amount: Decimal,
    currency: str,
    companions: list[Ticket] | None = None,
) -> None:
    """Mutate ticket + tier rows for a confirmed cancellation (inside the caller's txn).

    ``companions`` are the locked other members of a group (#1770): they are cancelled with the lead and give
    their places back with it. The refund, the discount use and the cancellation events of the money are the lead's.
    """
    # Set pre-save hints used by the TICKET_CANCELLED notification signal handler
    # so the user sees the refund amount in the same notification that announces
    # the cancellation (rather than only later via TICKET_REFUNDED on webhook).
    # Skip when there is no refund — templates gate on `{% if context.refund_amount %}`
    # and the truthy string "0.00" would render a misleading "Refund of 0..." line.
    # ``refund_amount`` is the actually-issued (capped) amount from
    # ``_refund_if_required``, not the pre-lock quote — a concurrent refund may
    # have shrunk it between the quote and the row lock.
    if refund_amount > _ZERO:
        locked_ticket._refund_amount = str(refund_amount)  # type: ignore[attr-defined]
        locked_ticket._refund_currency = currency  # type: ignore[attr-defined]

    record_offline_payment_kept(locked_ticket)
    was_pending = locked_ticket.status == Ticket.TicketStatus.PENDING
    # Before the lead's save: it releases the buyer's potluck claims, judged from the buyer's other tickets.
    cancelled_companions = ticket_group.cancel_companions(
        companions or [], cancelled_by=user, source=CancellationSource.USER, reason=reason or "", now=now
    )
    released = 1 + cancelled_companions
    locked_ticket._companions_cancelled = cancelled_companions  # type: ignore[attr-defined]  # the waitlist signal reads it
    locked_ticket.status = Ticket.TicketStatus.CANCELLED
    locked_ticket.cancelled_at = now
    locked_ticket.cancelled_by = user
    locked_ticket.cancellation_source = CancellationSource.USER
    locked_ticket.cancellation_reason = reason or ""
    locked_ticket.save(
        update_fields=[
            "status",
            "cancelled_at",
            "cancelled_by",
            "cancellation_source",
            "cancellation_reason",
            "offline_refund_amount",
        ]
    )

    ticket_group.release_places(locked_ticket.tier_id, released)
    if was_pending:
        # Unfinished checkout: give the code's use back (after the tier lock). A confirmed ticket keeps it.
        discount_code_service.release_discount_uses([locked_ticket.discount_code_id])

    enqueue_waitlist_processing(locked_ticket.event_id)
    refunded = refund_amount > _ZERO
    if not was_pending or org_events.was_sold(locked_ticket):  # Never sold: no ticket.cancelled.
        org_events.emit_ticket_cancelled(locked_ticket, "user", refund_amount if refunded else None, currency)
