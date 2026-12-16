"""Counts-only summary of one organization for a period (#1683).

One query for each figure, all filtered to the organization. The result holds counts and amounts only. It
never holds a name, an email or a user id.
"""

import datetime
import decimal
import typing as t
from dataclasses import dataclass

from django.db.models import Count, Q, QuerySet, Sum

from events.models import (
    CancellationSource,
    Event,
    EventRSVP,
    Organization,
    OrganizationMembershipRequest,
    Payment,
    Refund,
    Ticket,
)
from events.service.platform_revenue_service import COLLECTED_STATUSES
from questionnaires.models import QuestionnaireEvaluation
from webhooks.catalog_org import MAX_UPCOMING_LINES, CurrencyAmount, UpcomingEvent

UPCOMING_DAYS = 7


@dataclass(frozen=True)
class OrgSummary:
    """The figures of the organization summary. They match the fields of ``OrganizationSummaryPayload``."""

    tickets_sold: int
    event_cancellations: int
    gross: list[CurrencyAmount]
    refunds: int
    refunded: list[CurrencyAmount]
    rsvps_yes: int
    rsvps_no: int
    rsvps_maybe: int
    membership_requests: int
    pending_evaluations: int
    upcoming: list[UpcomingEvent]
    upcoming_total: int


def _by_currency(qs: QuerySet[t.Any]) -> tuple[int, list[CurrencyAmount]]:
    """Return the row count and the summed amount for each currency."""
    rows = list(qs.order_by().values("currency").annotate(n=Count("pk"), total=Sum("amount")).order_by("currency"))
    amounts = [CurrencyAmount(currency=r["currency"], amount=r["total"] or decimal.Decimal("0")) for r in rows]
    return sum(r["n"] for r in rows), amounts


def _upcoming(organization: Organization, now: datetime.datetime) -> tuple[list[UpcomingEvent], int]:
    events = Event.objects.filter(
        organization=organization,
        status=Event.EventStatus.OPEN,
        start__gte=now,
        start__lt=now + datetime.timedelta(days=UPCOMING_DAYS),
    )
    rows = (
        events.select_related("venue")
        .annotate(
            n_tickets=Count("tickets", filter=Q(tickets__status__in=Ticket.ATTENDING_STATUSES), distinct=True),
            n_yes=Count("rsvps", filter=Q(rsvps__status=EventRSVP.RsvpStatus.YES), distinct=True),
        )
        .order_by("start")[: MAX_UPCOMING_LINES + 1]
    )
    upcoming = [
        UpcomingEvent(
            name=e.name,
            starts_at=e.start,
            attending=e.n_tickets + e.n_yes,
            capacity=e.effective_capacity or None,
        )
        for e in rows
    ]
    return upcoming, events.count()


def build_org_summary(
    organization: Organization, start: datetime.datetime, end: datetime.datetime, now: datetime.datetime
) -> OrgSummary:
    """Build the summary of ``organization`` for ``[start, end)``. The upcoming list is the next 7 days."""
    window = {"created_at__gte": start, "created_at__lt": end}
    # A group ticket counts once (#1770); ``attending`` above counts people.
    tickets_sold = (
        Ticket.objects.user_facing()
        .filter(event__organization=organization, status__in=Ticket.ATTENDING_STATUSES, **window)
        .count()
    )
    event_cancellations = Ticket.objects.filter(
        event__organization=organization,
        cancellation_source=CancellationSource.EVENT_CANCELLATION,
        cancelled_at__gte=start,
        cancelled_at__lt=end,
    ).count()
    _, gross = _by_currency(
        Payment.objects.filter(ticket__event__organization=organization, status__in=COLLECTED_STATUSES, **window)
    )
    refunds, refunded = _by_currency(
        Refund.objects.filter(
            payment__ticket__event__organization=organization,
            status=Refund.RefundStatus.SUCCEEDED,
            succeeded_at__gte=start,
            succeeded_at__lt=end,
        )
    )
    rsvps = dict(
        EventRSVP.objects.filter(event__organization=organization, **window)
        .order_by()
        .values_list("status")
        .annotate(n=Count("pk"))
    )
    pending = QuestionnaireEvaluation.objects.filter(
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.PENDING_REVIEW,
        submission__questionnaire__org_questionnaires__organization=organization,
    ).count()
    upcoming, upcoming_total = _upcoming(organization, now)
    return OrgSummary(
        tickets_sold=tickets_sold,
        event_cancellations=event_cancellations,
        gross=gross,
        refunds=refunds,
        refunded=refunded,
        rsvps_yes=rsvps.get(EventRSVP.RsvpStatus.YES, 0),
        rsvps_no=rsvps.get(EventRSVP.RsvpStatus.NO, 0),
        rsvps_maybe=rsvps.get(EventRSVP.RsvpStatus.MAYBE, 0),
        membership_requests=OrganizationMembershipRequest.objects.filter(organization=organization, **window).count(),
        pending_evaluations=pending,
        upcoming=upcoming,
        upcoming_total=upcoming_total,
    )


def is_empty(summary: OrgSummary) -> bool:
    """True when the period had no activity. The pending count and the upcoming list are snapshots."""
    return not (
        summary.tickets_sold
        or summary.event_cancellations
        or summary.refunds
        or summary.rsvps_yes
        or summary.rsvps_no
        or summary.rsvps_maybe
        or summary.membership_requests
    )
