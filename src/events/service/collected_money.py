"""The money rows of the revenue: one definition for the report, the organization summary and the operator recap.

The rows are the live payments and the sale records of the payments that account deletions removed. The report
reads the querysets. The two summaries read the totals of a period.
"""

import typing as t
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from django.db.models import Count, F, OuterRef, Q, QuerySet, Subquery, Sum
from django.db.models.functions import Coalesce

from events.models import (
    MembershipPayment,
    Organization,
    Payment,
    PlatformFeeRecord,
    Refund,
    SaleRecordRefund,
    Ticket,
    TicketTier,
)
from events.service.platform_fee_sources import read_together
from events.service.platform_revenue_service import COLLECTED_STATUSES


@dataclass(frozen=True)
class PaymentTotals:
    """A number of payments or refunds, and the summed amount per currency."""

    count: int = 0
    by_currency: dict[str, Decimal] = field(default_factory=dict)


def online_payments(organization: Organization | None) -> QuerySet[Payment]:
    """The collected ticket payments, while the tier of the ticket is ONLINE. None: all organizations."""
    qs = Payment.objects.filter(
        ticket__tier__payment_method=TicketTier.PaymentMethod.ONLINE, status__in=COLLECTED_STATUSES
    )
    return qs if organization is None else qs.filter(ticket__event__organization=organization)


def membership_payments(organization: Organization | None) -> QuerySet[MembershipPayment]:
    """The collected membership payments. None: all organizations."""
    qs = MembershipPayment.objects.filter(status__in=COLLECTED_STATUSES)
    return qs if organization is None else qs.filter(subscription__organization=organization)


def ticket_records(organization: Organization | None) -> QuerySet[PlatformFeeRecord]:
    """The ticket sales that account deletions removed, also those whose event was deleted later.

    The payer of a ticket can be gone while the holder and the ticket stay. The tier can then still change its
    payment method, and the record counts by the rule of a live payment: only while the tier is ONLINE. On
    another tier the ticket itself is the sale. Without the ticket, ``sold_at`` decides.

    None: all organizations. A record without an organization and without an event is then not included.
    """
    # Like a live sale, a record follows its event. The stored organization counts when the event is gone. The
    # join finds that, not ``event_id``: the previous release deletes an event without clearing the link.
    if organization is None:
        owner = Q(event__organization__isnull=False) | Q(organization__isnull=False)
    else:
        owner = Q(event__organization=organization) | Q(event__organization__isnull=True, organization=organization)
    live_method = Ticket.objects.filter(pk=OuterRef("ticket_id")).values("tier__payment_method")
    return PlatformFeeRecord.objects.annotate(live_method=Subquery(live_method)).filter(
        owner,
        Q(live_method=TicketTier.PaymentMethod.ONLINE) | Q(live_method__isnull=True, sold_at__isnull=False),
        source__in=[PlatformFeeRecord.Source.TICKET, PlatformFeeRecord.Source.OFFLINE_TICKET],
    )


def membership_records(organization: Organization | None) -> QuerySet[PlatformFeeRecord]:
    """The membership payments that account deletions removed. None: all records that have an organization."""
    qs = PlatformFeeRecord.objects.filter(source=PlatformFeeRecord.Source.MEMBERSHIP, sold_at__isnull=False)
    if organization is None:
        return qs.filter(organization__isnull=False)
    return qs.filter(organization=organization)


def _totals(sources: list[tuple[QuerySet[t.Any], t.Any, str]], start: datetime, end: datetime) -> PaymentTotals:
    """The totals of the rows in ``[start, end)``, from one SQL statement.

    Each source is its rows, the date that decides the period of a row, and the field of the currency.
    """
    queries = [
        rows.annotate(money_at=money_at)
        .filter(money_at__gte=start, money_at__lt=end)
        .values(money_currency=F(currency))
        .annotate(n=Count("pk"), total=Sum("amount"))
        .order_by()
        for rows, money_at, currency in sources
    ]
    count = 0
    by_currency: dict[str, Decimal] = defaultdict(Decimal)
    for row in read_together(queries):
        count += row["n"]
        by_currency[row["money_currency"]] += row["total"]
    return PaymentTotals(count=count, by_currency=dict(sorted(by_currency.items())))


def _online_ticket_records(organization: Organization | None) -> QuerySet[PlatformFeeRecord]:
    """The records of online sales. An offline ticket record is not online money."""
    return ticket_records(organization).filter(source=PlatformFeeRecord.Source.TICKET)


def ticket_payment_totals(start: datetime, end: datetime, organization: Organization | None = None) -> PaymentTotals:
    """The online ticket sales of ``[start, end)``, with their full amounts."""
    return _totals(
        [
            (online_payments(organization), F("created_at"), "currency"),
            (_online_ticket_records(organization), Coalesce("sold_at", "paid_at"), "currency"),
        ],
        start,
        end,
    )


def ticket_refund_totals(start: datetime, end: datetime, organization: Organization | None = None) -> PaymentTotals:
    """The successful refunds of online ticket sales in ``[start, end)``, also of sales of an earlier period."""
    succeeded = Refund.RefundStatus.SUCCEEDED
    live = Refund.objects.filter(payment__in=online_payments(organization), status=succeeded)
    removed = SaleRecordRefund.objects.filter(record__in=_online_ticket_records(organization), status=succeeded)
    return _totals(
        [
            # A refund from before ``succeeded_at`` existed counts at its last change.
            (live, Coalesce("succeeded_at", "updated_at"), "payment__currency"),
            (removed, F("succeeded_at"), "record__currency"),
        ],
        start,
        end,
    )


def membership_payment_totals(
    start: datetime, end: datetime, organization: Organization | None = None
) -> PaymentTotals:
    """The membership payments of ``[start, end)``, online and recorded by staff, with their full amounts."""
    return _totals(
        [
            (membership_payments(organization), Coalesce("occurred_at", "created_at"), "currency"),
            (membership_records(organization), F("sold_at"), "currency"),
        ],
        start,
        end,
    )
