"""Django admin: a group companion's status follows its lead, so it is read-only there (#1770)."""

import pytest
from django.contrib.admin.sites import site
from django.test import RequestFactory

from accounts.models import RevelUser
from events.models import Organization, Ticket, TicketTier
from events.tests.test_service.group_ticket_helpers import buy_group, lead_and_companions, make_event, make_tier

pytestmark = pytest.mark.django_db


def test_status_is_read_only_for_a_companion_only(organization: Organization, member_user: RevelUser) -> None:
    event = make_event(organization)
    lead, companions = lead_and_companions(
        buy_group(event, make_tier(event, TicketTier.PaymentMethod.ONLINE), member_user)
    )
    admin = site._registry[Ticket]
    request = RequestFactory().get("/")

    assert "status" in admin.get_readonly_fields(request, companions[0])
    assert "status" not in admin.get_readonly_fields(request, lead)
    assert "status" not in admin.get_readonly_fields(request, None)


def test_user_is_read_only_for_every_group_member(organization: Organization, member_user: RevelUser) -> None:
    """A group has one owner: a member moved to another user alone would split it (#1770)."""
    event = make_event(organization)
    tier = make_tier(event, TicketTier.PaymentMethod.ONLINE)
    lead, companions = lead_and_companions(buy_group(event, tier, member_user))
    single = Ticket.objects.create(event=event, tier=tier, user=member_user, status=Ticket.TicketStatus.ACTIVE)
    admin = site._registry[Ticket]
    request = RequestFactory().get("/")

    assert "user" in admin.get_readonly_fields(request, lead)
    assert "user" in admin.get_readonly_fields(request, companions[0])
    assert "user" not in admin.get_readonly_fields(request, single)
