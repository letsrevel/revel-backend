"""Django admin: a group (#1770) has one owner, so ``user`` is disabled on every member's change form."""

import pytest
from django.contrib.admin.sites import site
from django.test import RequestFactory

from accounts.models import RevelUser
from events.models import Organization, Ticket, TicketTier
from events.tests.test_service.group_ticket_helpers import buy_group, lead_and_companions, make_event, make_tier

pytestmark = pytest.mark.django_db


def _disabled(ticket: Ticket, superuser: RevelUser) -> set[str]:
    request = RequestFactory().get("/")
    request.user = superuser
    form = site._registry[Ticket].get_form(request, ticket, change=True)
    return {name for name, field in form.base_fields.items() if field.disabled}


def test_user_is_disabled_for_every_group_member(
    organization: Organization, member_user: RevelUser, django_user_model: type[RevelUser]
) -> None:
    """A member moved to another user alone would split the group; a single ticket keeps an editable user."""
    superuser = django_user_model.objects.create_superuser(username="root", email="root@example.com", password="x")
    event = make_event(organization)
    tier = make_tier(event, TicketTier.PaymentMethod.ONLINE)
    lead, companions = lead_and_companions(buy_group(event, tier, member_user))
    single = Ticket.objects.create(event=event, tier=tier, user=member_user, status=Ticket.TicketStatus.ACTIVE)

    assert {"user", "status"} <= _disabled(lead, superuser)
    assert {"user", "status"} <= _disabled(companions[0], superuser)
    assert "user" not in _disabled(single, superuser)
    assert "status" in _disabled(single, superuser)  # create-only for every ticket
