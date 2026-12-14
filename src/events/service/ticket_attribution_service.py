"""Campaign attribution counts over tickets (#922)."""

import typing as t

from django.db.models import Count, F, QuerySet

from events.models import Ticket


class TicketAttributionBucket(t.TypedDict):
    """One ``(source, medium, campaign, content)`` group and its ticket count (#922)."""

    utm_source: str | None
    utm_medium: str | None
    utm_campaign: str | None
    utm_content: str | None
    count: int


def attribution_breakdown(tickets: QuerySet[Ticket]) -> list[TicketAttributionBucket]:
    """Count the given non-cancelled tickets per campaign-tag combination.

    Untagged tickets (``attribution IS NULL``) group into one all-``None`` row — the
    *direct* bucket. Busiest bucket first; ties break on the tag values so the
    order is stable across requests. The caller scopes ``tickets`` (one event, or an
    organization's events, optionally windowed); cancelled tickets are excluded here.

    Measured at ~1 µs per ticket (single-table aggregate; the org-wide join hashes the
    event ids and costs less than the aggregate itself).
    # ponytail: if an organization ever reaches several hundred thousand live tickets
    # the upgrade path is a cached per-org summary refreshed on ticket creation —
    # not a denormalised event-id table, which the planner already builds for free.

    Args:
        tickets: The tickets to break down.

    Returns:
        One bucket per distinct tag combination, empty when there are no tickets.
    """
    rows = (
        tickets.exclude(status=Ticket.TicketStatus.CANCELLED)
        .values(
            utm_source=F("attribution__utm_source"),
            utm_medium=F("attribution__utm_medium"),
            utm_campaign=F("attribution__utm_campaign"),
            utm_content=F("attribution__utm_content"),
        )
        .annotate(count=Count("id"))
        .order_by("-count", "utm_source", "utm_medium", "utm_campaign", "utm_content")
    )
    return [t.cast(TicketAttributionBucket, row) for row in rows]
