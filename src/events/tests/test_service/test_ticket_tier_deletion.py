"""A ticket tier with tickets other than unfinished checkouts cannot be deleted (#1776)."""

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.exceptions import TicketTierHasTicketsError
from events.models import Event, Ticket, TicketTier
from events.service.ticket_tier_deletion_service import delete_ticket_tier

pytestmark = pytest.mark.django_db

REFUSED_STATUSES = [Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.CHECKED_IN, Ticket.TicketStatus.CANCELLED]


@pytest.fixture
def organization_owner_client(organization_owner_user: RevelUser) -> Client:
    refresh = RefreshToken.for_user(organization_owner_user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return TicketTier.objects.create(event=event, name="Standard", price=0)


def _ticket(tier: TicketTier, user: RevelUser, status: Ticket.TicketStatus) -> Ticket:
    return Ticket.objects.create(event=tier.event, tier=tier, user=user, status=status, guest_name="Holder")


@pytest.mark.parametrize("status", REFUSED_STATUSES)
def test_tier_with_a_ticket_is_not_deleted(
    tier: TicketTier, member_user: RevelUser, status: Ticket.TicketStatus
) -> None:
    ticket = _ticket(tier, member_user, status)

    with pytest.raises(TicketTierHasTicketsError):
        delete_ticket_tier(tier)

    assert TicketTier.objects.filter(pk=tier.pk).exists()
    assert Ticket.objects.filter(pk=ticket.pk).exists()


def test_tier_without_tickets_is_deleted(tier: TicketTier) -> None:
    delete_ticket_tier(tier)

    assert not TicketTier.objects.filter(pk=tier.pk).exists()


def test_tier_with_only_pending_tickets_is_deleted(tier: TicketTier, member_user: RevelUser) -> None:
    """An unfinished checkout does not block the delete; it cascades as before."""
    pending = _ticket(tier, member_user, Ticket.TicketStatus.PENDING)

    delete_ticket_tier(tier)

    assert not TicketTier.objects.filter(pk=tier.pk).exists()
    assert not Ticket.objects.filter(pk=pending.pk).exists()


def test_pending_and_sold_tickets_together_are_refused(tier: TicketTier, member_user: RevelUser) -> None:
    pending = _ticket(tier, member_user, Ticket.TicketStatus.PENDING)
    _ticket(tier, member_user, Ticket.TicketStatus.ACTIVE)

    with pytest.raises(TicketTierHasTicketsError):
        delete_ticket_tier(tier)

    assert Ticket.objects.filter(pk=pending.pk).exists()


@pytest.mark.parametrize("status", REFUSED_STATUSES)
def test_delete_endpoint_answers_409_with_a_message(
    organization_owner_client: Client, tier: TicketTier, member_user: RevelUser, status: Ticket.TicketStatus
) -> None:
    _ticket(tier, member_user, status)
    url = reverse("api:delete_ticket_tier", kwargs={"event_id": tier.event_id, "tier_id": tier.pk})

    response = organization_owner_client.delete(url)

    assert response.status_code == 409, response.content
    assert response.json() == {
        "detail": "This tier has tickets and cannot be deleted. Pause its sales or hide it instead."
    }
    assert TicketTier.objects.filter(pk=tier.pk).exists()


def test_delete_endpoint_still_deletes_a_tier_without_tickets(
    organization_owner_client: Client, tier: TicketTier
) -> None:
    url = reverse("api:delete_ticket_tier", kwargs={"event_id": tier.event_id, "tier_id": tier.pk})

    response = organization_owner_client.delete(url)

    assert response.status_code == 204, response.content
    assert not TicketTier.objects.filter(pk=tier.pk).exists()


def test_ticket_statuses_are_read_under_a_lock(tier: TicketTier, member_user: RevelUser) -> None:
    """A ticket with no Payment row (an offline pass) is locked too, so it cannot turn ACTIVE before the delete."""
    _ticket(tier, member_user, Ticket.TicketStatus.PENDING)

    with CaptureQueriesContext(connection) as ctx:
        delete_ticket_tier(tier)

    sql = [q["sql"] for q in ctx.captured_queries]
    ticket_lock = next(i for i, q in enumerate(sql) if q.startswith('SELECT "events_ticket"') and "FOR UPDATE" in q)
    status_read = next(
        i for i, q in enumerate(sql) if q.startswith('SELECT "events_ticket"."status"') and "FOR UPDATE" not in q
    )
    tier_delete = next(i for i, q in enumerate(sql) if q.startswith('DELETE FROM "events_tickettier"'))
    assert ticket_lock < status_read < tier_delete
