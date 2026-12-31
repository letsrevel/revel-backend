"""Copies of a ticket tier carry the confirmation of the organizer notice (#2072)."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    DayMemberNoticeConfirmation,
    Event,
    EventSeries,
    MembershipTier,
    Organization,
    RecurrenceRule,
    TicketTier,
)
from events.service import day_member_notice, recurrence_service
from events.service.duplication import duplicate_event

pytestmark = pytest.mark.django_db


def _granting_tier(event: Event, name: str = "Day ticket") -> TicketTier:
    temp_tier, _ = MembershipTier.objects.get_or_create(
        organization=event.organization, name="Day", kind=MembershipTier.Kind.TEMPORARY
    )
    return TicketTier.objects.create(event=event, name=name, max_tickets_per_user=3, grants_membership_tier=temp_tier)


def _confirm(tier: TicketTier, user: RevelUser, version: str, days_ago: int = 0) -> DayMemberNoticeConfirmation:
    row = day_member_notice.confirm_for_tier(tier, user, version)
    row.confirmed_at = timezone.now() - timedelta(days=days_ago)
    row.save(update_fields=["confirmed_at"])
    return row


def _assert_carried(source: DayMemberNoticeConfirmation, copy: TicketTier) -> None:
    row = DayMemberNoticeConfirmation.objects.get(tier=copy)
    assert row.pk != source.pk
    fields = ("organization_id", "user_id", "user_email", "version", "confirmed_at")
    assert [getattr(row, f) for f in fields] == [getattr(source, f) for f in fields]
    assert row.tier_name == copy.name
    assert copy.pk in day_member_notice.day_member_tier_ids([copy])


@pytest.mark.parametrize("count", [1, 10])
def test_duplicate_event_carries_the_newest(event: Event, organization_owner_user: RevelUser, count: int) -> None:
    TicketTier.objects.filter(event=event).delete()
    newest = {}
    for index in range(count):
        tier = _granting_tier(event, f"T{index}")
        _confirm(tier, organization_owner_user, "old", days_ago=30)
        newest[tier.name] = _confirm(tier, organization_owner_user, "new", days_ago=2)
    _granting_tier(event, "unconfirmed")

    with CaptureQueriesContext(connection) as queries:
        copy = duplicate_event(event, "Copy", event.start + timedelta(days=7))

    for name, source in newest.items():
        _assert_carried(source, copy.ticket_tiers.get(name=name))
    assert not DayMemberNoticeConfirmation.objects.filter(tier=copy.ticket_tiers.get(name="unconfirmed")).exists()
    assert len([q for q in queries.captured_queries if "daymembernoticeconfirmation" in q["sql"]]) == 2


def test_series_occurrence_carries_the_template_confirmation(
    organization: Organization, organization_owner_user: RevelUser
) -> None:
    series: EventSeries = recurrence_service.create_recurring_event_series(
        organization,
        recurrence_data={
            "frequency": RecurrenceRule.Frequency.WEEKLY,
            "interval": 1,
            "weekdays": [0],
            "dtstart": timezone.now() + timedelta(days=1),
        },
        series_name="Weekly",
        series_description=None,
        auto_publish=False,
        generation_window_weeks=2,
        event_data={
            "name": "Night",
            "start": timezone.now() + timedelta(days=1),
            "end": timezone.now() + timedelta(days=1, hours=2),
            "requires_ticket": True,
        },
    )
    assert series.template_event is not None
    source = _confirm(_granting_tier(series.template_event), organization_owner_user, "v", days_ago=1)

    occurrence = recurrence_service.materialize_occurrence(series, timezone.now() + timedelta(days=60), 99)

    _assert_carried(source, occurrence.ticket_tiers.get(name="Day ticket"))


def test_no_copy_into_another_organization(event: Event, organization_owner_user: RevelUser) -> None:
    source = _granting_tier(event)
    _confirm(source, organization_owner_user, "v")
    other = Organization.objects.create(name="Other", slug="other", owner=organization_owner_user)
    foreign_event = Event.objects.create(organization=other, name="E", start=event.start, end=event.end)
    foreign = TicketTier.objects.create(event=foreign_event, name="Copy")

    day_member_notice.carry_confirmations([(source, foreign)])

    assert not DayMemberNoticeConfirmation.objects.filter(tier=foreign).exists()
