"""Organizer/system Stripe refunds — the single refund primitive.

Every path that moves refund money (user cancellation, series-pass cancel,
organizer API, bulk event cancellation) goes through ``issue_refund``. One
``Refund`` row per attempt; the ``charge.refunded`` webhook finalizes rows
(PENDING → SUCCEEDED) and maintains ``Payment``'s denormalized totals.
"""

import typing as t
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

import structlog
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.exception_logging import error_summary
from events.exceptions import (
    NothingToRefundError,
    RefundInsufficientBalanceError,
    StripeRefundFailed,
    TicketAlreadyCancelledError,
)
from events.models import Event, Payment, Refund, SaleRecordRefund, Ticket, TicketTier
from events.service import ticket_group
from events.service.seating.pricing import recorded_or_resolved_price
from events.utils.currency import to_stripe_amount

if t.TYPE_CHECKING:
    import stripe

logger = structlog.get_logger(__name__)

_ZERO = Decimal("0")
_CENT = Decimal("0.01")
# The Refund row id is derived from the idempotency key, so a retry after rollback sends the same metadata.
_REFUND_ID_NAMESPACE = uuid.UUID("7b0e3f8a-5c1d-4e2b-9a6f-3d8c1e4b2a90")


def remaining_refundable(payment: Payment) -> Decimal:
    """The amount still refundable: ``payment.amount − Σ non-FAILED refund rows`` (floor 0).

    PENDING rows count against the remainder so a second refund cannot
    over-refund while the first one's webhook is still in flight.

    Sums in Python over ``payment.refunds.all()`` rather than a fresh
    ``.filter().aggregate()`` query so a caller that already
    ``prefetch_related("refunds")``d (e.g. the event refund preview, looping
    over many payments) hits the prefetch cache instead of issuing one query
    per payment.
    """
    return amount_left(Decimal(payment.amount), payment.refunds.all())


def amount_left(amount: Decimal, refunds: t.Iterable[Refund | SaleRecordRefund]) -> Decimal:
    """``amount`` minus the refunds that did not fail (floor 0): for a payment and for a sale record."""
    taken = sum((r.amount for r in refunds if r.status != Refund.RefundStatus.FAILED), _ZERO)
    return max(amount - taken, _ZERO)


def next_refund_status(current: str, outcome: str) -> str:
    """The status of a refund row after Stripe reports ``outcome``: for a live row and for a sale record row.

    PENDING moves to SUCCEEDED or FAILED, and SUCCEEDED moves to FAILED. Nothing goes back to PENDING, and
    FAILED is final.
    """
    if outcome == Refund.RefundStatus.FAILED:
        return outcome
    if outcome == Refund.RefundStatus.SUCCEEDED and current == Refund.RefundStatus.PENDING:
        return outcome
    return current


def issue_refund(
    payment: Payment,
    *,
    amount: Decimal | None,
    initiated_by: RevelUser | None,
    reason: str,
    source: str,
    metadata_extra: dict[str, str] | None = None,
) -> Refund:
    """Create a ``Refund`` row and the matching Stripe refund. Caller must be inside ``atomic()``.

    The Stripe call happens inside the caller's transaction on purpose — same
    documented trade-off as ``cancellation_service.cancel_ticket_by_user``: the
    idempotency key ``refund:{payment.pk}:{sequence}:{amount}`` is deterministic
    for a retry after rollback (same sequence, same amount → Stripe returns the
    same refund object), and the ``charge.refunded`` webhook self-heals a lost
    response via the ``refund_id`` metadata. The row id is derived from the key,
    so a retry sends the same metadata too: Stripe rejects a reused key whose
    parameters differ.

    ``sequence`` counts ALL of the payment's refund rows, whatever their status.
    A rolled-back attempt leaves no row, so a crash-retry reuses the same key
    (deterministic, no double refund); a persisted FAILED row advances the key,
    so a retry after e.g. ``balance_insufficient`` gets a fresh key instead of
    replaying the 4xx response Stripe caches per key for ~24h.

    Args:
        payment: The Payment to refund (will be re-locked via select_for_update).
        amount: Refund amount in major units; ``None`` = full remaining refundable.
        initiated_by: The acting user, if any.
        reason: Free-text reason stored on the row.
        source: A ``Refund.Source`` value.
        metadata_extra: Extra Stripe metadata entries (merged over the defaults).

    Returns:
        The PENDING ``Refund`` row (webhook flips it to SUCCEEDED).

    Raises:
        NothingToRefundError: not an online Stripe payment, or nothing left to refund.
        HttpError: 400 when an explicit ``amount`` is not in (0, remaining].
        RefundInsufficientBalanceError: Stripe declined for lack of funds.
        StripeRefundFailed: any other Stripe error.
    """
    import stripe
    from django.conf import settings

    # of=("self",): only the Payment is locked across the Stripe call, never Ticket/Event/Organization.
    locked = (
        Payment.objects.select_for_update(of=("self",)).select_related("ticket__event__organization").get(pk=payment.pk)
    )
    # Gate on the Payment row itself, not the ticket's tier: a series pass paid
    # online can be materialized onto an OFFLINE/FREE-tier ticket (the tier
    # governs display/checkout for that event, not how the pass itself was
    # charged), so `tier.payment_method` is not authoritative here — see
    # `series_pass_service.cancel_held_pass`.
    if not locked.stripe_payment_intent_id or locked.status not in (
        Payment.PaymentStatus.SUCCEEDED,
        Payment.PaymentStatus.REFUNDED,
    ):
        raise NothingToRefundError(str(_("This payment has no refundable Stripe charge.")))

    remaining = remaining_refundable(locked)
    if remaining <= _ZERO:
        raise NothingToRefundError(str(_("This payment is already fully refunded.")))

    resolved = (amount if amount is not None else remaining).quantize(_CENT, rounding=ROUND_HALF_UP)
    if resolved <= _ZERO or resolved > remaining:
        raise HttpError(
            400,
            str(_("Refund amount must be between 0 and the remaining refundable amount (%(amount)s)."))
            % {"amount": remaining},
        )

    sequence = locked.refunds.count()  # all statuses — FAILED rows advance the key (see docstring)
    idempotency_key = f"refund:{locked.pk}:{sequence}:{resolved}"
    refund_row = Refund.objects.create(
        id=uuid.uuid5(_REFUND_ID_NAMESPACE, idempotency_key),
        payment=locked,
        amount=resolved,
        currency=locked.currency,
        status=Refund.RefundStatus.PENDING,
        initiated_by=initiated_by,
        reason=reason or "",
        source=source,
    )

    metadata = {"ticket_id": str(locked.ticket_id), "refund_id": str(refund_row.pk), "source": source}
    if metadata_extra:
        metadata.update(metadata_extra)
    refund_kwargs: dict[str, t.Any] = {
        "payment_intent": locked.stripe_payment_intent_id,
        "amount": to_stripe_amount(resolved, locked.currency),
        "metadata": metadata,
        "idempotency_key": idempotency_key,
    }
    org_stripe_account = locked.ticket.event.organization.stripe_account_id
    if org_stripe_account and org_stripe_account != settings.STRIPE_ACCOUNT:
        refund_kwargs["stripe_account"] = org_stripe_account

    try:
        stripe_refund = stripe.Refund.create(**refund_kwargs)
    except stripe.error.StripeError as exc:
        logger.error(
            "stripe_refund_failed",
            payment_id=str(locked.pk),
            refund_row_id=str(refund_row.pk),
            code=getattr(exc, "code", None),
            error=error_summary(exc),
        )
        if getattr(exc, "code", None) == "balance_insufficient":
            raise RefundInsufficientBalanceError() from exc
        raise StripeRefundFailed(str(exc)) from exc

    refund_row.stripe_refund_id = stripe_refund.id
    refund_row.save(update_fields=["stripe_refund_id"])
    # Mirror the latest attempt on the legacy Payment fields (webhook writes the totals).
    locked.stripe_refund_id = stripe_refund.id
    locked.refund_status = Payment.RefundStatus.PENDING
    locked.refund_failure_reason = ""
    locked.save(update_fields=["stripe_refund_id", "refund_status", "refund_failure_reason"])
    return refund_row


def issue_refund_for_ticket(
    ticket: Ticket,
    *,
    amount: Decimal | None,
    initiated_by: RevelUser | None,
    reason: str,
    source: str,
    metadata_extra: dict[str, str] | None = None,
) -> Refund:
    """Resolve ``ticket``'s Payment and issue a refund inside one atomic transaction.

    Thin wrapper around :func:`issue_refund` for callers (the admin refund
    endpoint) that start from a ``Ticket`` rather than an already-resolved
    ``Payment``. Keeps two things consistent with every other refund path:

    - "no payment on this ticket" answers 409 ``NothingToRefundError`` like
      every other nothing-to-refund case, instead of a bare 404.
    - the Stripe call happens inside ``transaction.atomic()`` so a failure
      (e.g. ``balance_insufficient``) rolls back the PENDING ``Refund`` row
      instead of committing an orphan (ATOMIC_REQUESTS only rolls back on an
      *uncaught* exception escaping the view; Ninja Extra's own exception
      handling means a mapped exception like this one does not propagate that
      far, so the caller must open its own block).
    - a Stripe failure additionally persists a FAILED ``Refund`` row (after
      the rollback, in a fresh transaction): it keeps the audit trail and
      advances ``issue_refund``'s idempotency sequence, so the documented
      recovery ("top up your balance and retry") gets a fresh key instead of
      replaying the 4xx response Stripe caches per key for ~24h.

    Raises:
        NothingToRefundError: no ``Payment`` row exists for this ticket.
        HttpError: 400 when an explicit ``amount`` is not in (0, remaining].
        RefundInsufficientBalanceError: Stripe declined for lack of funds.
        StripeRefundFailed: any other Stripe error.
    """
    from django.db import transaction

    # A group (#1770) is refunded as one: its Payment is the lead's, whichever member is given.
    payment = Payment.objects.filter(ticket_id=ticket_group.lead_id(ticket)).first()
    if payment is None:
        raise NothingToRefundError(str(_("This ticket has no payment to refund.")))
    try:
        with transaction.atomic():
            return issue_refund(
                payment,
                amount=amount,
                initiated_by=initiated_by,
                reason=reason,
                source=source,
                metadata_extra=metadata_extra,
            )
    except (RefundInsufficientBalanceError, StripeRefundFailed) as exc:
        # The atomic block above already rolled the PENDING row back, so the
        # attempted amount is recomputed from committed state only. This
        # FAILED-row-on-failure behavior is deliberately limited to this
        # standalone endpoint path: cancel-with-refund and user-cancel keep
        # pure rollback semantics (nothing persists, so their retry replays
        # the same key for up to ~24h — matching the pre-#865 behavior of the
        # old ``refund:{ticket.id}`` key).
        attempted = (amount if amount is not None else remaining_refundable(payment)).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
        with transaction.atomic():
            Refund.objects.create(
                payment=payment,
                amount=attempted,
                currency=payment.currency,
                status=Refund.RefundStatus.FAILED,
                failure_reason=str(exc) or exc.__class__.__name__,
                initiated_by=initiated_by,
                reason=reason or "",
                source=source,
            )
        raise


@dataclass(frozen=True)
class RefundContext:
    """Admin refund preview for one ticket."""

    payment_method: TicketTier.PaymentMethod
    amount_paid: Decimal
    currency: str
    total_refunded: Decimal
    total_pending: Decimal
    remaining_refundable: Decimal
    policy_suggested_amount: Decimal | None
    refunds: list[Refund]


def build_refund_context(ticket: Ticket, now: datetime) -> RefundContext:
    """Assemble the admin refund preview: paid/refunded/remaining + the policy-quoted suggestion.

    The policy suggestion reuses the user-cancellation quote (snapshot-driven); a
    block reason (NOT_PERMITTED, PAST_DEADLINE, ...) yields no suggestion rather
    than an error — the organizer may refund any amount regardless.

    Offline/at-the-door tickets have no ``Payment``: a paid one reports its collected
    amount as refundable (a recorded manual refund, #1011); once cancelled, the recorded
    ``offline_refund_amount`` and nothing left to refund.
    """
    from events.service.cancellation_service import quote_cancellation
    from events.service.offline_payment_state import is_offline_paid

    ticket = ticket_group.lead_of(ticket)  # a group (#1770) reports the lead's money, whichever member is given
    payment_method = TicketTier.PaymentMethod(ticket.tier.payment_method)
    payment = getattr(ticket, "payment", None)
    # Series-pass tickets are excluded: the pass, not the ticket, carries the money (an
    # online pass even leaves a Payment on an offline-tier ticket), and the offline
    # refund/cancel paths reject them — never quote the tier price as refundable.
    if (
        payment is None
        and ticket.held_pass_id is None
        and payment_method != TicketTier.PaymentMethod.ONLINE
        and (is_offline_paid(ticket) or ticket.offline_refund_amount is not None)
    ):
        paid = recorded_or_resolved_price(ticket.tier, ticket.seat, ticket.price_paid)
        refunded = ticket.offline_refund_amount or _ZERO
        return RefundContext(
            payment_method=payment_method,
            amount_paid=paid,
            currency=str(ticket.tier.currency),
            total_refunded=refunded,
            total_pending=_ZERO,
            remaining_refundable=_ZERO if ticket.status == Ticket.TicketStatus.CANCELLED else paid - refunded,
            policy_suggested_amount=None,
            refunds=[],
        )
    if payment is None or payment_method != TicketTier.PaymentMethod.ONLINE:
        return RefundContext(
            payment_method=TicketTier.PaymentMethod(ticket.tier.payment_method),
            amount_paid=_ZERO,
            currency=str(ticket.tier.currency),
            total_refunded=_ZERO,
            total_pending=_ZERO,
            remaining_refundable=_ZERO,
            policy_suggested_amount=None,
            refunds=[],
        )
    rows = list(payment.refunds.all())
    succeeded = sum((r.amount for r in rows if r.status == Refund.RefundStatus.SUCCEEDED), _ZERO)
    pending = sum((r.amount for r in rows if r.status == Refund.RefundStatus.PENDING), _ZERO)
    quote = quote_cancellation(ticket, now)
    suggestion = quote.refund_amount if quote.can_cancel and quote.refund_amount > _ZERO else None
    return RefundContext(
        payment_method=TicketTier.PaymentMethod(ticket.tier.payment_method),
        amount_paid=Decimal(payment.amount),
        currency=str(payment.currency),
        total_refunded=succeeded,
        total_pending=pending,
        remaining_refundable=remaining_refundable(payment),
        policy_suggested_amount=suggestion,
        refunds=rows,
    )


@dataclass(frozen=True)
class RefundPreviewCurrencyLine:
    """Refund totals vs the connected account's Stripe balance, for one currency."""

    currency: str
    total_refundable: Decimal
    available_balance: Decimal | None
    balance_sufficient: bool | None


@dataclass(frozen=True)
class EventRefundPreview:
    """Aggregates for the advisory bulk-refund preview."""

    active_tickets: int
    online_refundable_tickets: int
    offline_tickets: int
    currencies: list[RefundPreviewCurrencyLine]
    tickets_refund_started_at: datetime | None


def build_event_refund_preview(event: Event) -> EventRefundPreview:
    """Totals to refund per currency vs the connected account's available balance.

    The balance is advisory (racy by nature); a Stripe error fetching it yields
    ``available_balance=None`` rather than failing the preview.
    """
    import stripe
    from django.conf import settings

    tickets = Ticket.objects.filter(event=event).exclude(status=Ticket.TicketStatus.CANCELLED)
    active = tickets.count()
    offline = tickets.exclude(tier__payment_method=TicketTier.PaymentMethod.ONLINE).count()
    # No tier/payment-method filter here: `issue_refund`'s real gate is the Payment
    # row itself (status + a Stripe intent), not the ticket's tier — an online-paid
    # series pass can be materialized onto an offline/free-tier ticket (see
    # `issue_refund`'s docstring), and the sweep will still attempt to refund it.
    # `online_refundable_tickets` below means "payments the sweep will try to
    # refund", not "tickets on an online tier".
    payments = (
        Payment.objects.filter(
            ticket__event=event,
            status__in=[Payment.PaymentStatus.SUCCEEDED, Payment.PaymentStatus.REFUNDED],
            stripe_payment_intent_id__isnull=False,
        )
        .exclude(ticket__status=Ticket.TicketStatus.CANCELLED)
        .prefetch_related("refunds")
    )
    totals: dict[str, Decimal] = {}
    refundable_tickets = 0
    for p in payments:
        remaining = remaining_refundable(p)
        if remaining > _ZERO:
            refundable_tickets += 1
            totals[p.currency] = totals.get(p.currency, _ZERO) + remaining

    balances: dict[str, Decimal | None] = dict.fromkeys(totals)
    org_account = event.organization.stripe_account_id
    if totals:
        try:
            kwargs: dict[str, t.Any] = {}
            if org_account and org_account != settings.STRIPE_ACCOUNT:
                kwargs["stripe_account"] = org_account
            balance = stripe.Balance.retrieve(**kwargs)
            from events.utils.currency import from_stripe_amount

            for entry in balance.available:
                # Stripe reports balance currencies lowercase; Payment.currency is
                # stored uppercase (settings.DEFAULT_CURRENCY / tier defaults) — normalize
                # before the dict lookup.
                cur = entry["currency"].upper()
                if cur in balances:
                    balances[cur] = from_stripe_amount(int(entry["amount"]), cur)
        except stripe.error.StripeError as exc:
            logger.warning("refund_preview_balance_failed", event_id=str(event.pk), error=error_summary(exc))

    currencies: list[RefundPreviewCurrencyLine] = []
    for cur, total in sorted(totals.items()):
        available = balances[cur]
        currencies.append(
            RefundPreviewCurrencyLine(
                currency=cur,
                total_refundable=total,
                available_balance=available,
                balance_sufficient=(available >= total) if available is not None else None,
            )
        )
    return EventRefundPreview(
        active_tickets=active,
        online_refundable_tickets=refundable_tickets,
        offline_tickets=offline,
        currencies=currencies,
        tickets_refund_started_at=event.tickets_refund_started_at,
    )


def admin_cancel_ticket(
    ticket: Ticket,
    *,
    cancelled_by: RevelUser,
    reason: str | None,
    refund_amount: Decimal | None,
) -> Ticket:
    """Organizer ticket cancellation with an optional refund, any payment method.

    Offline/at-the-door tickets delegate to the existing offline primitives so
    their behavior (offline_refund_amount, record-only Payment mutation) is
    unchanged. Online tickets cancel + optionally refund via Stripe in one
    transaction — a Stripe failure rolls the cancellation back.
    """
    from django.db import transaction

    from events.service import ticket_service

    if ticket.tier.payment_method != TicketTier.PaymentMethod.ONLINE:
        if refund_amount is not None:
            return ticket_service.mark_offline_ticket_refunded(
                ticket, cancelled_by=cancelled_by, reason=reason, refund_amount=refund_amount
            )
        return ticket_service.cancel_offline_ticket(ticket, cancelled_by=cancelled_by, reason=reason)

    ticket_service._reject_series_pass_ticket(ticket)
    with transaction.atomic():
        # Lock order: Payment -> TicketTier -> Ticket (docs/engineering-notes.md). The Payment
        # row(s) come first, refund or not, so this cancel serializes with every other path that
        # changes the ticket (user cancel, webhooks, reclaim routes). Across the Stripe call only
        # the Payment and its new Refund row are locked; tier and ticket are locked after it.
        # A group (#1770) locks the Payment rows of all its members and refunds the lead's.
        payments = ticket_group.lock_payments(ticket)
        refund_row: Refund | None = None
        if refund_amount is not None and refund_amount > _ZERO:
            # Status is stable here: ticket changes need this Payment lock, except check-in.
            if Ticket.objects.filter(pk=ticket_group.lead_id(ticket), status=Ticket.TicketStatus.CANCELLED).exists():
                raise TicketAlreadyCancelledError
            payment = next((p for p in payments if p.ticket_id == ticket_group.lead_id(ticket)), None)
            if payment is None:
                raise NothingToRefundError(str(_("This ticket has no payment to refund.")))
            refund_row = issue_refund(
                payment,
                amount=refund_amount,
                initiated_by=cancelled_by,
                reason=reason or "",
                source=Refund.Source.ORGANIZER_API,
            )
        locked_ticket, companions = ticket_group.split(
            ticket_group.lock_members(ticket, "tier", "event__organization"), ticket
        )
        if locked_ticket is None:  # a reclaim deleted the ticket while we waited on the Payment lock
            raise TicketAlreadyCancelledError
        if locked_ticket.status == Ticket.TicketStatus.CANCELLED:
            raise TicketAlreadyCancelledError
        if refund_row is not None:
            # Pre-save hints for the TICKET_CANCELLED notification signal handler,
            # same mechanism as cancellation_service._finalize_cancellation — use the
            # persisted Refund row's amount/currency (post-clamp) rather than the raw
            # request payload, so the notification reports what was actually issued.
            locked_ticket._refund_amount = str(refund_row.amount)  # type: ignore[attr-defined]
            locked_ticket._refund_currency = refund_row.currency  # type: ignore[attr-defined]
        ticket_service._cancel_offline_ticket_core(
            locked_ticket, cancelled_by=cancelled_by, reason=reason or "", companions=companions
        )
    return ticket_group.lead_with_members(ticket)  # the lead (#1770)


def queue_late_payment_refund_if_captured(payment: Payment | None) -> bool:
    """Mark a captured payment of a just-cancelled ticket "refund due" and queue its refund (#1459).

    For a caller that holds the Payment lock and has cancelled the ticket in the same transaction. Only a
    charged payment (SUCCEEDED, an amount, a payment intent) with no ``Refund`` row at all qualifies: a
    payment whose earlier refund failed keeps that failure for the organizer.
    """
    if (
        payment is None
        or payment.status != Payment.PaymentStatus.SUCCEEDED
        or payment.amount <= 0
        or not payment.stripe_payment_intent_id
        or payment.refunds.exists()
    ):
        return False
    from django.db import transaction
    from django.utils import timezone

    Payment.objects.filter(pk=payment.pk).update(refund_status=Payment.RefundStatus.PENDING, updated_at=timezone.now())
    transaction.on_commit(late_payment_refund_dispatch([str(payment.pk)]))
    return True


def late_payment_refund_dispatch(payment_ids: list[str]) -> t.Callable[[], None]:
    """An on-commit callback that queues one late-payment refund per payment (#1459).

    A failed dispatch is logged and does not stop the transaction's later callbacks;
    ``cleanup_expired_payments`` re-queues the payment later.
    """

    def dispatch_late_payment_refunds() -> None:
        from events.tasks.refunds import refund_late_payment

        for payment_id in payment_ids:
            try:
                refund_late_payment.delay(payment_id)
            except Exception:
                logger.error("late_payment_refund_dispatch_failed", payment_id=payment_id, exc_info=True)

    return dispatch_late_payment_refunds


# Stripe refund metadata key of an automatic refund of a session with no Payment rows (#1489). The
# ``refund.failed`` / ``refund.updated`` webhook uses it to find a refund that failed after it was created.
ORPHANED_CHECKOUT_REFUND_METADATA_KEY = "revel_orphaned_checkout_session"


def refund_orphaned_checkout_session(
    *, session_id: str, payment_intent_id: str, stripe_account: str
) -> "stripe.Refund":
    """Refund in full a completed checkout session that has no Payment rows; return the Stripe refund (#1489).

    No ``Refund`` row is written: there is no Payment to attach it to. The idempotency key is derived from
    the session id, so a retry or a second dispatch gets back the same Stripe refund. The platform fee is
    kept (no ``refund_application_fee``), as for every refund. The caller must not hold row locks. The
    refund can be ``pending`` and fail later: its metadata carries the session id
    (``ORPHANED_CHECKOUT_REFUND_METADATA_KEY``), so the refund-failure webhook can find it.

    Raises:
        stripe.error.StripeError: The Stripe call failed.
    """
    import stripe

    refund_kwargs: dict[str, t.Any] = {
        "payment_intent": payment_intent_id,
        "metadata": {"source": "orphaned_checkout", ORPHANED_CHECKOUT_REFUND_METADATA_KEY: session_id},
        "idempotency_key": f"orphaned-checkout-refund:{session_id}",
    }
    if stripe_account:
        refund_kwargs["stripe_account"] = stripe_account
    return stripe.Refund.create(**refund_kwargs)


def orphaned_checkout_refund_dispatch(
    *, session_id: str, payment_intent_id: str, stripe_account: str, organization_id: str
) -> t.Callable[[], None]:
    """An on-commit callback that queues the refund of a completed session with no Payment rows (#1489).

    The queueing is logged (``orphaned_checkout_refund_queued``). A failed dispatch increments a counter and
    logs at ERROR with the ids that a manual refund needs.
    """

    def dispatch_orphaned_checkout_refund() -> None:
        from events.service.stripe_incidents import record_orphaned_checkout_refund_dispatch_failed
        from events.tasks.refunds import refund_orphaned_checkout_session as refund_task

        ids = {"session_id": session_id, "payment_intent_id": payment_intent_id, "organization_id": organization_id}
        try:
            refund_task.delay(session_id, payment_intent_id, stripe_account, organization_id)
        except Exception:
            record_orphaned_checkout_refund_dispatch_failed(**ids)
            return
        logger.info("orphaned_checkout_refund_queued", **ids)

    return dispatch_orphaned_checkout_refund
