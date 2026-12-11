"""Deleting an organization is refused while an event has a ticket that is not PENDING (#1797, #1799)."""

import html
import re
import typing as t

import pytest
from django.contrib import admin
from django.db import connection
from django.test import RequestFactory
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.admin.organization import OrganizationAdmin
from events.exceptions import EventHasTicketsError
from events.models import Event, Organization, Ticket, TicketTier
from events.service import organization_service
from events.service.sold_ticket_guard import ORGANIZATION_HAS_TICKETS_MESSAGE
from webhooks.models import Delivery, Destination
from webhooks.tests.helpers import make_delivery, make_destination

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


def _tier(event: Event) -> TicketTier:
    return TicketTier.objects.filter(event=event).first() or TicketTier.objects.create(event=event, name="T")


def _ticket(event: Event, user: RevelUser, status: str) -> Ticket:
    return Ticket.objects.create(event=event, tier=_tier(event), user=user, status=status)


def _delete(client: Client, org: Organization) -> t.Any:
    return client.post(reverse("admin:events_organization_delete", args=[org.pk]), {"post": "yes"})


@pytest.mark.parametrize(
    "status",
    [Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.CHECKED_IN, Ticket.TicketStatus.CANCELLED],
)
def test_admin_delete_refuses_an_organization_with_a_sold_ticket(
    admin_client: Client, organization: Organization, event: Event, member_user: RevelUser, status: str
) -> None:
    ticket = _ticket(event, member_user, status)

    response = _delete(admin_client, organization)

    assert html.escape(str(ORGANIZATION_HAS_TICKETS_MESSAGE)) in response.content.decode()
    assert Organization.objects.filter(pk=organization.pk).exists()
    assert Event.objects.filter(pk=event.pk).exists()
    assert Ticket.objects.filter(pk=ticket.pk).exists()


def test_admin_delete_removes_an_organization_with_only_pending_tickets(
    admin_client: Client, organization: Organization, event: Event, member_user: RevelUser
) -> None:
    _ticket(event, member_user, Ticket.TicketStatus.PENDING)

    response = _delete(admin_client, organization)

    assert response.status_code == 302
    assert not Organization.objects.filter(pk=organization.pk).exists()
    assert not Ticket.objects.filter(event=event).exists()


def test_late_ticket_after_the_confirmation_page_still_refuses_the_delete(
    admin_client: Client, organization: Organization, event: Event, member_user: RevelUser
) -> None:
    """A ticket that commits after the protected check: 403 from the service guard."""
    from unittest.mock import patch

    _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)
    with patch.object(OrganizationAdmin, "get_deleted_objects", return_value=([], {}, set(), [])):
        response = _delete(admin_client, organization)

    assert response.status_code == 403
    assert Organization.objects.filter(pk=organization.pk).exists()


def test_bulk_delete_keeps_the_blocked_organization(
    superuser: RevelUser, organization: Organization, event: Event, member_user: RevelUser, django_user_model: t.Any
) -> None:
    from django.core.exceptions import PermissionDenied

    _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)
    owner = django_user_model.objects.create_user(username="o2", email="o2@example.com", password="pass")
    free = Organization.objects.create(name="Free", slug="free-org", owner=owner)
    request = RequestFactory().post("/")
    request.user = superuser
    model_admin = OrganizationAdmin(Organization, admin.site)

    with pytest.raises(PermissionDenied):
        model_admin.delete_queryset(request, Organization.objects.filter(pk__in=[organization.pk, free.pk]))

    assert Organization.objects.filter(pk=organization.pk).exists()


def test_service_refuses_and_deletes_nothing(organization: Organization, event: Event, member_user: RevelUser) -> None:
    ticket = _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)

    with pytest.raises(EventHasTicketsError):
        organization_service.delete_organization(organization)

    assert Organization.objects.filter(pk=organization.pk).exists()
    assert Event.objects.filter(pk=event.pk).exists()
    assert Ticket.objects.filter(pk=ticket.pk).exists()


def test_delete_locks_destinations_after_the_organization_in_pk_order_before_the_cascade(
    organization: Organization,
) -> None:
    dests = [
        make_destination(scope=Destination.Scope.ORGANIZATION, organization=organization, name=f"d{i}")
        for i in range(3)
    ]
    for dest in dests:
        make_delivery(dest)

    with CaptureQueriesContext(connection) as ctx:
        organization_service.delete_organization(organization)
    sql = [q["sql"] for q in ctx.captured_queries]

    org_locks = [i for i, q in enumerate(sql) if "FOR NO KEY UPDATE" in q and 'FROM "events_organization"' in q]
    dest_locks = [i for i, q in enumerate(sql) if "FOR NO KEY UPDATE" in q and 'FROM "webhooks_destination"' in q]
    deletes = [
        i
        for i, q in enumerate(sql)
        if q.startswith("DELETE") and ('"webhooks_delivery"' in q[:60] or '"webhooks_destination"' in q[:60])
    ]
    assert org_locks and dest_locks and deletes
    assert org_locks[0] < dest_locks[0] < deletes[0]
    # The destinations are locked in ascending pk order. The query selects only the pk, so "ORDER BY 1" is the pk.
    assert sql[dest_locks[0]].startswith('SELECT "webhooks_destination"."id" AS "pk" FROM')
    assert re.search(r'ORDER BY (1|"webhooks_destination"\."id") ASC FOR NO KEY UPDATE$', sql[dest_locks[0]])
    assert not Destination.objects.filter(pk__in=[d.pk for d in dests]).exists()
    assert not Delivery.objects.exists()
