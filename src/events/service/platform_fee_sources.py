"""The platform-fee rows of a period: one definition for the invoice, the referral payout and the operator totals."""

import typing as t
from datetime import date, datetime, time, timedelta

from django.db.models import F, Q, QuerySet, Value
from django.utils import timezone

from events.models.invoice import PlatformFeeRecord
from events.models.subscription import MembershipPayment
from events.models.ticket import Payment


def period_bounds(period_start: date, period_end: date) -> tuple[datetime, datetime]:
    """Half-open ``[start, end)`` aware datetimes for an inclusive date period."""
    return (
        timezone.make_aware(datetime.combine(period_start, time.min)),
        timezone.make_aware(datetime.combine(period_end + timedelta(days=1), time.min)),
    )


def fee_sources(start: datetime, end: datetime) -> list[QuerySet[t.Any]]:
    """The fee rows in ``[start, end)``: the live payments and the records of removed payments.

    Each row has ``fee_org_id``, ``fee_at`` (when the payment was created) and ``is_ticket`` (False: a
    membership payment). Read the sources with :func:`read_together`, never one by one.

    SUCCEEDED rows and REFUNDED rows count, because a refund does not return the fee. A
    REFUNDED ticket row counts only with a Stripe payment intent, which is stored when Stripe confirms the
    payment: staff can also mark a ticket refunded that was never paid online. A membership row counts only
    with a fee: OFFLINE / staff-recorded rows carry none, so they must not reach the counts, the revenue or the
    VAT treatment. A row without an organization does not count.
    """
    records = PlatformFeeRecord.objects.annotate(fee_org_id=F("organization_id"), fee_at=F("paid_at"))
    # The three status enums share these values.
    succeeded, refunded = Q(status=PlatformFeeRecord.Status.SUCCEEDED), Q(status=PlatformFeeRecord.Status.REFUNDED)
    ticket = succeeded | (refunded & Q(stripe_payment_intent_id__gt=""))
    membership = (succeeded | refunded) & Q(platform_fee__gt=0)
    sources: list[tuple[bool, QuerySet[t.Any]]] = [
        (
            True,
            Payment.objects.annotate(fee_org_id=F("ticket__event__organization_id"), fee_at=F("created_at")).filter(
                ticket
            ),
        ),
        (
            False,
            MembershipPayment.objects.annotate(
                fee_org_id=F("subscription__organization_id"), fee_at=F("created_at")
            ).filter(membership),
        ),
        (True, records.filter(ticket, source=PlatformFeeRecord.Source.TICKET)),
        (False, records.filter(membership, source=PlatformFeeRecord.Source.MEMBERSHIP)),
    ]
    return [
        rows.filter(fee_org_id__isnull=False, fee_at__gte=start, fee_at__lt=end)
        .annotate(is_ticket=Value(is_ticket))
        .order_by()
        for is_ticket, rows in sources
    ]


def read_together(queries: list[QuerySet[t.Any]]) -> QuerySet[t.Any]:
    """The rows of ``queries`` from one SQL statement, so from one snapshot.

    An account deletion moves a payment into a record. Between two statements, the same fee could be read twice.
    """
    return queries[0].union(*queries[1:], all=True)
