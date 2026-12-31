"""One ticket sale as the revenue code reads it: from a payment, a paid offline ticket, or a sale record.

The revenue report reads these, and ``platform_fee_record_service`` writes its records from them. So a record
holds what the report showed at the deletion.
"""

import typing as t
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.db.models import Q

from common.service.vat_utils import calculate_vat_inclusive
from events.models import Event, Organization, Payment, PlatformFeeRecord, Refund, Ticket, TicketTier
from events.service.offline_payment_state import offline_paid_q
from events.service.seating.pricing import recorded_or_resolved_price
from events.service.ticket_number_service import format_ticket_number

ZERO = Decimal("0.00")
OFFLINE_METHODS = (TicketTier.PaymentMethod.OFFLINE, TicketTier.PaymentMethod.AT_THE_DOOR)


@dataclass(frozen=True)
class TicketSale:
    """A ticket sale with its tax and its refunds, each refund with the date that decides its period."""

    payment_id: str
    event: Event | None  # None: a sale record whose event was deleted
    event_name: str
    tier: str
    sold_at: datetime
    currency: str
    gross: Decimal
    net: Decimal
    vat_rate: Decimal
    vat_amount: Decimal
    reverse_charge: bool
    buyer_country: str
    discount: Decimal
    ticket_number: str
    refunds: list[tuple[datetime, Decimal]]
    stripe_session_id: str = ""
    stripe_payment_intent_id: str = ""


def counted_offline_tickets_q() -> Q:
    """Offline and door tickets that the revenue counts: paid ones, and paid ones that were cancelled (#1010)."""
    return offline_paid_q() | Q(
        tier__payment_method__in=OFFLINE_METHODS,
        status=Ticket.TicketStatus.CANCELLED,
        offline_refund_amount__isnull=False,
    )


def _resolve_payment_vat(payment: Payment, org_rate: Decimal) -> tuple[Decimal, Decimal, Decimal, bool]:
    """Return (net, vat, rate, reverse_charge) for a payment's gross amount.

    Reverse charge is the checkout's own decision (the billing snapshot), never inferred from a 0%
    rate: exempt and small-business sales are 0% without being reverse-charged.
    """
    snapshot: dict[str, t.Any] = payment.buyer_billing_snapshot or {}
    reverse_charge = bool(snapshot.get("reverse_charge"))
    if payment.net_amount is not None and payment.vat_amount is not None and payment.vat_rate is not None:
        return payment.net_amount, payment.vat_amount, payment.vat_rate, reverse_charge
    if reverse_charge:
        return payment.amount, ZERO, ZERO, True
    breakdown = calculate_vat_inclusive(payment.amount, org_rate)
    return breakdown.net_amount, breakdown.vat_amount, breakdown.vat_rate, False


def sale_of_payment(payment: Payment, org_rate: Decimal) -> TicketSale:
    """The sale of an online payment. Join ``ticket__event`` and ``ticket__tier``, and prefetch ``refunds``."""
    ticket = payment.ticket
    net, vat, rate, reverse_charge = _resolve_payment_vat(payment, org_rate)
    return TicketSale(
        payment_id=str(payment.id),
        event=ticket.event,
        event_name=ticket.event.name,
        tier=ticket.tier.name if ticket.tier else "",
        sold_at=payment.created_at,
        currency=payment.currency,
        gross=payment.amount,
        net=net,
        vat_rate=rate,
        vat_amount=vat,
        reverse_charge=reverse_charge,
        buyer_country=str((payment.buyer_billing_snapshot or {}).get("vat_country_code", "")),
        discount=ticket.discount_amount or ZERO,
        ticket_number=format_ticket_number(ticket),
        # Refunds are attributed per Refund row, not via Payment's denormalized
        # running total (#865): ``payment.refund_amount`` accumulates across partials
        # and ``payment.refunded_at`` is overwritten by each one, which would migrate
        # an earlier period's refund into the latest refund's period on regeneration.
        # ``succeeded_at`` is the webhook's confirmation stamp; rows predating the
        # field fall back to ``updated_at`` (last webhook touch).
        refunds=[
            (r.succeeded_at or r.updated_at, r.amount)
            for r in payment.refunds.all()
            if r.status == Refund.RefundStatus.SUCCEEDED
        ],
        stripe_session_id=payment.stripe_session_id,
        stripe_payment_intent_id=payment.stripe_payment_intent_id or "",
    )


def sale_of_offline_ticket(ticket: Ticket, org: Organization) -> TicketSale:
    """The sale of a paid offline or door ticket. Join ``event``, ``tier`` and ``seat``."""
    gross = recorded_or_resolved_price(ticket.tier, ticket.seat, ticket.price_paid)
    breakdown = calculate_vat_inclusive(gross, org.vat_rate)
    refunds: list[tuple[datetime, Decimal]] = []
    # A zero ``offline_refund_amount`` marks a paid ticket cancelled with the money kept
    # (#1010): it keeps the sale in the report but is not a refund.
    if ticket.status == Ticket.TicketStatus.CANCELLED and ticket.offline_refund_amount and ticket.cancelled_at:
        refunds.append((ticket.cancelled_at, ticket.offline_refund_amount))
    return TicketSale(
        payment_id=f"offline:{ticket.id}",
        event=ticket.event,
        event_name=ticket.event.name,
        tier=ticket.tier.name if ticket.tier else "",
        sold_at=ticket.created_at,
        currency=ticket.tier.currency if ticket.tier else org.vat_country_code,
        gross=gross,
        net=breakdown.net_amount,
        vat_rate=org.vat_rate,
        vat_amount=breakdown.vat_amount,
        reverse_charge=False,
        buyer_country=org.vat_country_code,
        discount=ticket.discount_amount or ZERO,
        ticket_number=format_ticket_number(ticket),
        refunds=refunds,
    )


def sale_of_record(record: PlatformFeeRecord) -> TicketSale:
    """The sale of a ticket that was removed with an account. Join ``event`` and ``tier``, and prefetch ``refunds``."""
    if record.source == PlatformFeeRecord.Source.OFFLINE_TICKET:
        payment_id = f"offline:{record.id}"
        refunds = [(record.refunded_at, record.refund_amount)] if record.refunded_at and record.refund_amount else []
    else:
        payment_id = str(record.id)
        refunds = [
            (r.succeeded_at, r.amount)
            for r in record.refunds.all()
            if r.status == Refund.RefundStatus.SUCCEEDED and r.succeeded_at
        ]
    return TicketSale(
        payment_id=payment_id,
        event=record.event,
        event_name=record.event.name if record.event else record.item_name,
        tier=record.tier.name if record.tier else record.tier_name,
        sold_at=record.sold_at or record.paid_at,  # no sold_at: the tier became ONLINE after the deletion
        currency=record.currency,
        gross=record.amount,
        net=record.net_amount or ZERO,
        vat_rate=record.vat_rate or ZERO,
        vat_amount=record.vat_amount or ZERO,
        reverse_charge=record.reverse_charge,
        buyer_country=record.buyer_country,
        discount=record.discount_amount or ZERO,
        ticket_number=record.ticket_number,
        refunds=refunds,
        stripe_session_id=record.stripe_session_id,
        stripe_payment_intent_id=record.stripe_payment_intent_id,
    )
