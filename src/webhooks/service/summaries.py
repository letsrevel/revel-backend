"""Periodic summaries: the platform recap for operator destinations, a counts-only summary for organization ones.

A summary is an ``operator.summary`` or ``organization.summary`` outbox event with one delivery for one
destination. It is created already fanned out, so the relay never sends it to the destinations that subscribe
by ``event_types``. The dedup key holds the destination, the cadence and the period, so a repeated run of the
beat task never sends a period twice.
"""

import datetime
import zoneinfo
from dataclasses import dataclass

import structlog
from django.conf import settings
from django.db import transaction
from pydantic import BaseModel

from common.models import SiteSettings
from common.utils import on_commit_independent
from events.service import admin_recap_service
from webhooks.catalog_operator import OPERATOR_SUMMARY, OperatorSummaryPayload
from webhooks.catalog_org import ORGANIZATION_SUMMARY, OrganizationSummaryPayload
from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.service import org_summary
from webhooks.service.destinations import exclude_switched_off_providers

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class DuePeriod:
    """The latest summary period of a destination. All datetimes are aware."""

    scheduled_at: datetime.datetime
    period_start: datetime.datetime
    period_end: datetime.datetime


def _local(day: datetime.date, hour: int, zone: zoneinfo.ZoneInfo) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour), tzinfo=zone)


def latest_due_period(destination: Destination, now: datetime.datetime) -> DuePeriod | None:
    """Return the latest period that is due for the destination at ``now``, or None.

    Daily: the previous local calendar day, due at ``summary_hour`` local time. Weekly: the previous
    Monday-to-Monday week, due on Monday at ``summary_hour``. There is no backfill: a period that was
    scheduled before the destination existed is never due.
    """
    if destination.summary_cadence == Destination.SummaryCadence.OFF:
        return None
    zone = zoneinfo.ZoneInfo(destination.timezone)
    today = now.astimezone(zone).date()
    if destination.summary_cadence == Destination.SummaryCadence.DAILY:
        anchor, span = today, 1
    else:
        anchor, span = today - datetime.timedelta(days=today.weekday()), 7
    scheduled_at = _local(anchor, destination.summary_hour, zone)
    if scheduled_at > now:
        anchor -= datetime.timedelta(days=span)
        scheduled_at = _local(anchor, destination.summary_hour, zone)
    if scheduled_at < destination.created_at:
        return None
    return DuePeriod(
        scheduled_at=scheduled_at,
        period_start=_local(anchor - datetime.timedelta(days=span), 0, zone),
        period_end=_local(anchor, 0, zone),
    )


def _dedup_key(destination: Destination, due: DuePeriod) -> str:
    start = due.period_start.astimezone(datetime.UTC).isoformat()
    return f"summary:{destination.pk}:{destination.summary_cadence}:{start}"


def _operator_event(destination: Destination, due: DuePeriod) -> tuple[str, BaseModel] | None:
    recap = admin_recap_service.build_daily_recap(start=due.period_start, end=due.period_end)
    if admin_recap_service.is_empty(recap) and not destination.send_empty_summary:
        return None
    return OPERATOR_SUMMARY, OperatorSummaryPayload(
        cadence=Destination.SummaryCadence(destination.summary_cadence),
        period_start=due.period_start,
        period_end=due.period_end,
        text=admin_recap_service.format_daily_recap(recap, label=destination.summary_cadence),
    )


def _organization_event(
    destination: Destination, due: DuePeriod, now: datetime.datetime
) -> tuple[str, BaseModel] | None:
    organization = destination.organization
    if organization is None:
        return None
    summary = org_summary.build_org_summary(organization, due.period_start, due.period_end, now)
    if org_summary.is_empty(summary) and not destination.send_empty_summary:
        return None
    base_url = SiteSettings.get_solo().frontend_base_url.rstrip("/")
    return ORGANIZATION_SUMMARY, OrganizationSummaryPayload(
        cadence=Destination.SummaryCadence(destination.summary_cadence),
        period_start=due.period_start,
        period_end=due.period_end,
        timezone=destination.timezone,
        dashboard_url=f"{base_url}/org/{organization.slug}/admin",
        **vars(summary),
    )


def send_summary(destination: Destination, due: DuePeriod, now: datetime.datetime) -> bool:
    """Create the summary event and its delivery, and start a drain after commit.

    Returns:
        True when a summary was queued. False when the summary is empty (and the destination wants no empty
        summary) or when the period was already sent.
    """
    if destination.scope == Destination.Scope.ORGANIZATION:
        built = _organization_event(destination, due, now)
    else:
        built = _operator_event(destination, due)
    if built is None:
        return False
    event_type, payload = built
    event = OutboundEvent(
        type=event_type,
        organization=destination.organization,
        payload=payload.model_dump(mode="json"),
        dedup_key=_dedup_key(destination, due),
        fanned_out_at=now,
    )
    with transaction.atomic():
        OutboundEvent.objects.bulk_create([event], ignore_conflicts=True)
        if not OutboundEvent.objects.filter(pk=event.pk).exists():
            return False
        Delivery.objects.create(event=event, destination=destination)
    destination_id = str(destination.pk)

    def dispatch_drain() -> None:
        from webhooks import tasks  # tasks imports this module

        tasks.drain.delay(destination_id)

    on_commit_independent(dispatch_drain, "webhooks_summary_drain_dispatch_failed", destination_id=destination_id)
    return True


def dispatch_due_summaries(now: datetime.datetime | None = None) -> int:
    """Send the due summary to each destination that has a cadence. Return the number sent.

    Organization destinations are included only when ``WEBHOOKS_ORG_ENABLED`` is on.
    Generic destinations are included only when ``WEBHOOKS_GENERIC_ENABLED`` is on.

    One failing destination is logged and does not stop the others.
    """
    now = now or datetime.datetime.now(datetime.UTC)
    scopes = [Destination.Scope.OPERATOR]
    if settings.WEBHOOKS_ORG_ENABLED:
        scopes.append(Destination.Scope.ORGANIZATION)
    destinations = exclude_switched_off_providers(
        Destination.objects.filter(scope__in=scopes, enabled=True).exclude(
            summary_cadence=Destination.SummaryCadence.OFF
        )
    )
    sent = 0
    for destination in destinations:
        try:
            due = latest_due_period(destination, now)
            if due is None or OutboundEvent.objects.filter(dedup_key=_dedup_key(destination, due)).exists():
                continue
            if send_summary(destination, due, now):
                sent += 1
        except Exception:
            logger.exception("webhooks_summary_failed", destination_id=str(destination.pk))
    return sent
