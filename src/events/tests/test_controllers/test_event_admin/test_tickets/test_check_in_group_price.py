"""Check-in route: a different door price on a group that already has one is a 409 (#1770)."""

from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Organization, Ticket, TicketTier
from events.service.ticket_service import confirm_ticket_payment
from events.tests.test_service.group_ticket_helpers import buy_group, lead_and_companions, make_event, make_tier

pytestmark = pytest.mark.django_db


def test_a_second_different_door_price_is_a_409(
    organization_owner_client: Client, organization: Organization, member_user: RevelUser
) -> None:
    event = make_event(organization)
    tier = make_tier(
        event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )
    lead, companions = lead_and_companions(buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00")))
    confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))

    def check_in(ticket: Ticket, price: str) -> int:
        url = reverse("api:check_in_ticket", kwargs={"event_id": event.pk, "code": ticket.pk})
        response = organization_owner_client.post(url, {"price_paid": price}, content_type="application/json")
        return int(response.status_code)

    assert check_in(companions[0], "10.00") == 200
    assert check_in(companions[1], "3.00") == 409
    assert Ticket.objects.get(pk=lead.pk).price_paid == Decimal("10.00")
    assert Ticket.objects.get(pk=companions[1].pk).status == Ticket.TicketStatus.ACTIVE
