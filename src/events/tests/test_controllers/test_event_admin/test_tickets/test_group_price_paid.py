"""Admin ticket schemas expose ``group_price_paid``: the lead's price for every member of a group (#1770)."""

from decimal import Decimal

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier
from events.schema import AdminTicketSchema
from events.tests.test_service.group_ticket_helpers import buy_group, lead_and_companions, make_event, make_tier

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


def test_list_and_detail_carry_the_group_price(
    organization_owner_client: Client, event: Event, pwyc_tier: TicketTier, member_user: RevelUser
) -> None:
    lead, companions = lead_and_companions(buy_group(event, pwyc_tier, member_user, pwyc_amount=PWYC))
    single = Ticket.objects.create(
        event=event, tier=pwyc_tier, user=member_user, guest_name="Solo", price_paid=Decimal("9.00")
    )

    rows = _list(organization_owner_client, event)

    assert rows[str(lead.pk)]["group_price_paid"] == "17.00"
    assert [rows[str(c.pk)]["group_price_paid"] for c in companions] == ["17.00", "17.00"]
    assert [rows[str(c.pk)]["price_paid"] for c in companions] == ["0.00", "0.00"]
    assert rows[str(single.pk)]["group_price_paid"] is None
    detail = organization_owner_client.get(
        reverse("api:get_ticket", kwargs={"event_id": event.pk, "ticket_id": companions[0].pk})
    )
    assert detail.status_code == 200
    assert detail.json()["group_price_paid"] == "17.00"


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

    assert len(rows) == 12
    assert len(four_groups.captured_queries) == len(one_group.captured_queries)


def test_the_unannotated_fallback_reads_the_lead(event: Event, pwyc_tier: TicketTier, member_user: RevelUser) -> None:
    """Routes that return the schema without ``with_group_price()`` still get the lead's price."""
    lead, companions = lead_and_companions(buy_group(event, pwyc_tier, member_user, pwyc_amount=PWYC))

    assert AdminTicketSchema.resolve_group_price_paid(Ticket.objects.get(pk=companions[0].pk)) == PWYC
    assert AdminTicketSchema.resolve_group_price_paid(Ticket.objects.get(pk=lead.pk)) == PWYC
