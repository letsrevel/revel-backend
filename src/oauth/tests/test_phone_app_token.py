"""An app token reads phone numbers in the staff views only with the ``org:members`` scope."""

import pytest
from django.test.client import Client

from events.models import Event, Organization, OrganizationMember, Ticket, TicketTier
from oauth.models import OAuthApplication
from oauth.tests.test_auth_class import make_access_token

pytestmark = pytest.mark.django_db

PHONE = "+436601234567"


@pytest.mark.parametrize(
    ("scopes", "expected"),
    [("org:read org:tickets", None), ("org:read org:tickets org:members", PHONE)],
)
def test_ticket_list(
    organization: Organization,
    oauth_event: Event,
    oauth_org_member: OrganizationMember,
    oauth_app: OAuthApplication,
    scopes: str,
    expected: str | None,
) -> None:
    holder = oauth_org_member.user
    holder.phone_number = PHONE
    holder.save(update_fields=["phone_number"])
    tier = TicketTier.objects.create(event=oauth_event, name="Door")
    Ticket.objects.create(
        event=oauth_event, tier=tier, user=holder, guest_name="Guest", status=Ticket.TicketStatus.ACTIVE
    )
    client = Client(HTTP_AUTHORIZATION=f"Bearer {make_access_token(organization.owner, oauth_app, scopes)}")
    response = client.get(f"/api/event-admin/{oauth_event.id}/tickets")
    assert response.status_code == 200, response.content
    user = response.json()["results"][0]["user"]
    assert user["email"] == holder.email
    assert user["phone_number"] == expected
