"""Keep the sales, and their platform fees, that an account deletion removes.

The revenue of the organizer, the platform fee invoice, the referral payout and the operator fee totals read
payments and paid tickets. These records hold the data of the removed ones, without the person.
"""

import typing as t

import structlog
from django.db import transaction
from django.db.models import Q, QuerySet, Subquery

from events.models import (
    Event,
    MembershipPayment,
    MembershipSubscription,
    Payment,
    PlatformFeeRecord,
    Refund,
    SaleRecordRefund,
    Ticket,
    TicketTier,
)
from events.service.revenue_sales import (
    TicketSale,
    counted_offline_tickets_q,
    sale_of_offline_ticket,
    sale_of_payment,
)
from events.service.ticket_number_service import format_ticket_number

if t.TYPE_CHECKING:
    from accounts.models import RevelUser
    from events.service.account_deletion_service import KeptHoldings

logger = structlog.get_logger(__name__)

# The same values on Payment and MembershipPayment.
_PAID_STATUSES = (PlatformFeeRecord.Status.SUCCEEDED, PlatformFeeRecord.Status.REFUNDED)


def _fee_fields(payment: Payment | MembershipPayment) -> dict[str, t.Any]:
    """The columns that a ticket payment and a membership payment share."""
    return {
        "id": payment.pk,
        "status": payment.status,
        "paid_at": payment.created_at,
        "amount": payment.amount,
        "currency": payment.currency,
        "platform_fee": payment.platform_fee,
        "platform_fee_net": payment.platform_fee_net,
        "platform_fee_vat": payment.platform_fee_vat,
        "platform_fee_vat_rate": payment.platform_fee_vat_rate,
        "platform_fee_reverse_charge": payment.platform_fee_reverse_charge,
        "refund_amount": payment.refund_amount,
        "refunded_at": payment.refunded_at,
        "stripe_payment_intent_id": payment.stripe_payment_intent_id or "",
    }


def _ticket_fields(ticket: Ticket) -> dict[str, t.Any]:
    """What was sold. No name of the holder, and no note."""
    return {
        "organization_id": ticket.event.organization_id,
        "event_id": ticket.event_id,
        "tier_id": ticket.tier_id,
        "event_end": ticket.event.end,
        "item_name": ticket.event.name,
        "tier_name": ticket.tier.name,
        "ticket_id": ticket.pk,
        "ticket_number": format_ticket_number(ticket),
        "discount_amount": ticket.discount_amount,
    }


def _sale_fields(sale: TicketSale) -> dict[str, t.Any]:
    """The tax, the price and the country, as the revenue report shows them now."""
    return {
        "net_amount": sale.net,
        "vat_amount": sale.vat_amount,
        "vat_rate": sale.vat_rate,
        "reverse_charge": sale.reverse_charge,
        "buyer_country": sale.buyer_country[:10],
        "stripe_session_id": sale.stripe_session_id,
    }


def _payment_record(payment: Payment) -> PlatformFeeRecord:
    """The unsaved record of a ticket payment.

    A pass that was paid online can give a ticket on an offline tier. The report counts that sale through the
    ticket, so the record of its payment gets no ``sold_at``. While the ticket of another person stays, the
    revenue reads the tier instead of ``sold_at``: see :func:`settle_records_of_removed_tickets`.
    """
    ticket = payment.ticket
    in_revenue = ticket.tier.payment_method == TicketTier.PaymentMethod.ONLINE
    return PlatformFeeRecord(
        **_fee_fields(payment),
        **_ticket_fields(ticket),
        **_sale_fields(sale_of_payment(payment, ticket.event.organization.vat_rate)),
        source=PlatformFeeRecord.Source.TICKET,
        sold_at=payment.created_at if in_revenue else None,
    )


def settle_records_of_removed_tickets(tickets: QuerySet[Ticket]) -> None:
    """Set ``sold_at`` on the records of earlier deletions whose ticket goes now. Call it before each ticket delete.

    The payer of a ticket can delete the account before the holder. The tier can change its payment method
    between the two, and it decides whether the payment or the ticket is the sale. Without the ticket the
    revenue reads ``sold_at``, so it takes the last state of the tier. The save also changes the report hash.
    """
    online = set(tickets.filter(tier__payment_method=TicketTier.PaymentMethod.ONLINE).values_list("pk", flat=True))
    records = PlatformFeeRecord.objects.filter(
        source=PlatformFeeRecord.Source.TICKET, ticket_id__in=tickets.values("pk")
    )
    for record in records.select_for_update(of=("self",)).order_by("pk"):
        sold_at = record.paid_at if record.ticket_id in online else None
        if record.sold_at != sold_at:
            record.sold_at = sold_at
            record.save(update_fields=["sold_at", "updated_at"])


def _refund_record(refund: Refund) -> SaleRecordRefund:
    """The unsaved copy of one refund. An old row without ``succeeded_at`` counts at its last change."""
    succeeded = refund.status == Refund.RefundStatus.SUCCEEDED
    return SaleRecordRefund(
        id=refund.pk,
        record_id=refund.payment_id,
        amount=refund.amount,
        currency=refund.currency,
        status=refund.status,
        succeeded_at=(refund.succeeded_at or refund.updated_at) if succeeded else None,
        stripe_refund_id=refund.stripe_refund_id,
    )


def _offline_record(ticket: Ticket) -> PlatformFeeRecord:
    """The unsaved record of a paid offline or door ticket. Its id is the id of the ticket."""
    sale = sale_of_offline_ticket(ticket, ticket.event.organization)
    refunded_at, refund_amount = sale.refunds[0] if sale.refunds else (None, None)
    fully_refunded = refund_amount is not None and refund_amount >= sale.gross
    return PlatformFeeRecord(
        **_ticket_fields(ticket),
        **_sale_fields(sale),
        id=ticket.pk,
        source=PlatformFeeRecord.Source.OFFLINE_TICKET,
        status=PlatformFeeRecord.Status.REFUNDED if fully_refunded else PlatformFeeRecord.Status.SUCCEEDED,
        paid_at=sale.sold_at,
        sold_at=sale.sold_at,
        amount=sale.gross,
        currency=sale.currency,
        platform_fee=0,
        refund_amount=refund_amount,
        refunded_at=refunded_at,
    )


def _membership_record(payment: MembershipPayment) -> PlatformFeeRecord:
    """The unsaved record of a membership payment."""
    return PlatformFeeRecord(
        **_fee_fields(payment),
        organization_id=payment.subscription.organization_id,
        source=PlatformFeeRecord.Source.MEMBERSHIP,
        sold_at=payment.occurred_at or payment.created_at,
        item_name=payment.subscription.plan.name,
        stripe_invoice_id=payment.stripe_invoice_id,
    )


def _lock_memberships(user: "RevelUser") -> QuerySet[MembershipPayment]:
    """The paid membership payments of ``user``, to be read under row locks.

    The locks are the payments, then the subscriptions of the account, each in pk order. The refund webhook
    and the delete cascade take a payment before its subscription. The invoice webhook inserts a renewal
    while it holds the subscription, so the second read of the payments sees every committed renewal. It also
    locks them, so a refund that holds a new renewal commits before the copy.
    """
    payments = MembershipPayment.objects.filter(subscription__user=user)
    list(payments.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
    list(
        MembershipSubscription.objects.select_for_update(of=("self",))
        .filter(user=user)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    return payments.select_for_update(of=("self",)).order_by("pk")


@transaction.atomic
def record_sales(
    *,
    payments: QuerySet[Payment],
    tickets: QuerySet[Ticket],
    memberships: QuerySet[MembershipPayment],
) -> int:
    """Write a :class:`PlatformFeeRecord` for each sale in rows that the caller is about to delete.

    The caller holds the row locks and deletes exactly these rows in the same transaction. Unpaid rows get no
    record. A record that exists stays as it is.

    Args:
        payments: Ticket payments. Succeeded and refunded ones count, with or without a platform fee.
        tickets: Tickets. The offline and door tickets that the revenue report counts as paid count.
        memberships: Membership payments. Succeeded and refunded ones count.

    Returns:
        The number of sales that were recorded.
    """
    settle_records_of_removed_tickets(tickets)
    paid = list(
        payments.filter(status__in=_PAID_STATUSES)
        .select_related("ticket__event__organization", "ticket__tier")
        .prefetch_related("refunds")
    )
    offline = tickets.filter(counted_offline_tickets_q()).select_related("event__organization", "tier", "seat")
    records = [
        *(_payment_record(payment) for payment in paid),
        *(_offline_record(ticket) for ticket in offline),
        *(
            _membership_record(payment)
            for payment in memberships.filter(status__in=_PAID_STATUSES).select_related("subscription__plan")
        ),
    ]
    PlatformFeeRecord.objects.bulk_create(records, ignore_conflicts=True)
    SaleRecordRefund.objects.bulk_create(
        [_refund_record(refund) for payment in paid for refund in payment.refunds.all()], ignore_conflicts=True
    )
    return len(records)


@transaction.atomic
def keep_event_end(event: Event) -> None:
    """Copy the last end of ``event`` to its sale records. Call it before the event is deleted.

    The 10 years of a record start at the end of the event, and the event can have moved after the record was
    written. The end is read from the database: ``event`` can be older than the last change.
    """
    records = PlatformFeeRecord.objects.filter(event_id=event.pk)
    ids = list(records.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
    if ids:
        end = Event.objects.filter(pk=event.pk).values("end")
        PlatformFeeRecord.objects.filter(pk__in=ids).update(event_end=Subquery(end))


def record_removed_sales(user: "RevelUser", kept: "KeptHoldings | None") -> int:
    """Record each sale that deleting ``user`` removes.

    Call it inside the deletion transaction, after ``release_capacity_of_account`` and the hand-back of the
    register subscriptions, and before the cascade. ``release_capacity_of_account`` holds the row locks of the
    tickets and of the payments, also of the payments of ``user`` for tickets of other persons.

    Args:
        user: The account that is deleted or erased.
        kept: The holdings that stay with an erased account; their sales stay too. None for a full delete.

    Returns:
        The number of sales that were recorded.
    """
    kept_ids = kept.ticket_ids if kept else frozenset[t.Any]()
    count = record_sales(
        payments=Payment.objects.filter(Q(user=user) | Q(ticket__user=user)).exclude(ticket_id__in=kept_ids),
        tickets=Ticket.objects.filter(user=user).exclude(pk__in=kept_ids),
        memberships=_lock_memberships(user),
    )
    logger.info("sale_records_written", user_id=str(user.pk), count=count)
    return count
