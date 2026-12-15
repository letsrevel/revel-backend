"""The admin ticket list costs the same number of queries with or without groups (#1770)."""

from decimal import Decimal

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, Organization, TicketTier
from events.tests.test_service.group_ticket_helpers import buy_group, make_event, make_tier

pytestmark = pytest.mark.django_db

PWYC = Decimal("17.00")


@pytest.fixture
def event(organization: Organization) -> Event:
    return make_event(organization)


@pytest.fixture
def pwyc_tier(event: Event) -> TicketTier:
    return make_tier(
        event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )


def _list(client: Client, event: Event) -> dict[str, dict[str, object]]:
    response = client.get(reverse("api:list_tickets", kwargs={"event_id": event.pk}), {"page_size": 100})
    assert response.status_code == 200
    return {row["id"]: row for row in response.json()["results"]}


def test_the_list_query_count_does_not_grow_with_groups(
    organization_owner_client: Client, event: Event, pwyc_tier: TicketTier, member_user: RevelUser
) -> None:
    buy_group(event, pwyc_tier, member_user, pwyc_amount=PWYC)
    with CaptureQueriesContext(connection) as one_group:
        _list(organization_owner_client, event)
    for _ in range(3):
        buy_group(event, pwyc_tier, member_user, pwyc_amount=PWYC)

    with CaptureQueriesContext(connection) as four_groups:
        rows = _list(organization_owner_client, event)

    assert len(rows) == 4  # a group is one row, its lead
    assert len(four_groups.captured_queries) == len(one_group.captured_queries)
