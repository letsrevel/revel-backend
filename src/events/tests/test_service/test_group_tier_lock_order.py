"""A group tier write locks the Event before the venue, like an event edit does (#1770).

The group check in ``TicketTier.clean()`` locks the Event row. A venue link locked before it would take
Venue -> Event, the reverse of ``update_event`` (Event -> Venue), and the two writes could deadlock.
"""

import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from events.models import Event, Organization, TicketTier, Venue
from events.schema import TicketTierCreateSchema, TicketTierUpdateSchema
from events.service import ticket_service
from events.tests.test_service.group_ticket_helpers import make_event, make_tier

pytestmark = pytest.mark.django_db

_EVENT_LOCK = re.compile(r'^SELECT .* FROM "events_event" .*FOR (NO KEY )?UPDATE', re.DOTALL)
_VENUE_LOCK = re.compile(r'^SELECT .* FROM "events_venue" .*FOR (NO KEY )?UPDATE', re.DOTALL)


def _first(pattern: re.Pattern[str], sqls: list[str]) -> int:
    return next(i for i, sql in enumerate(sqls) if pattern.search(sql))


def _assert_event_locked_before_venue(ctx: CaptureQueriesContext) -> None:
    sqls = [q["sql"] for q in ctx.captured_queries]
    assert _first(_EVENT_LOCK, sqls) < _first(_VENUE_LOCK, sqls)


@pytest.fixture
def group_event(organization: Organization) -> Event:
    return make_event(organization)


@pytest.fixture
def venue(organization: Organization) -> Venue:
    return Venue.objects.create(organization=organization, name="Group Venue", capacity=50)


def test_group_tier_update_naming_a_venue_locks_the_event_first(group_event: Event, venue: Venue) -> None:
    tier = make_tier(group_event, TicketTier.PaymentMethod.OFFLINE)

    with CaptureQueriesContext(connection) as ctx:
        ticket_service.update_ticket_tier(tier, TicketTierUpdateSchema.model_validate({"venue_id": venue.pk}))

    _assert_event_locked_before_venue(ctx)


def test_group_tier_create_with_a_display_order_and_a_venue_locks_the_event_first(
    group_event: Event, venue: Venue
) -> None:
    payload = TicketTierCreateSchema.model_validate(
        {
            "name": "Pinned group",
            "payment_method": TicketTier.PaymentMethod.OFFLINE,
            "people_per_ticket": 2,
            "display_order": 5,
            "venue_id": venue.pk,
        }
    )

    with CaptureQueriesContext(connection) as ctx:
        ticket_service.create_ticket_tier(group_event, payload)

    _assert_event_locked_before_venue(ctx)
