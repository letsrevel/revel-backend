"""An event or series with a ticket other than an unfinished checkout cannot be deleted (#1784).

Covers the services, the REST routes and the Django admin (delete page, bulk action, race fallback).
"""

import typing as t
from datetime import datetime, timedelta

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.exceptions import PermissionDenied
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.admin.event import EventAdmin, EventSeriesAdmin
from events.exceptions import EventHasTicketsError
from events.models import Event, EventSeries, Organization, Ticket, TicketTier
from events.service.event_series_service import delete_event_series
from events.service.event_update_service import delete_event

pytestmark = pytest.mark.django_db

REFUSED_STATUSES = [Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.CHECKED_IN, Ticket.TicketStatus.CANCELLED]


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def organization_owner_client(organization_owner_user: RevelUser) -> Client:
    refresh = RefreshToken.for_user(organization_owner_user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


@pytest.fixture
def free_event(organization: Organization) -> Event:
    """A second event with no tickets, outside the series."""
    return Event.objects.create(organization=organization, name="Free", slug="free-event", start=_start())


@pytest.fixture
def free_series(organization: Organization) -> EventSeries:
    """A second series, with one event and no tickets."""
    series = EventSeries.objects.create(organization=organization, name="Free series", slug="free-series")
    Event.objects.create(
        organization=organization, name="Free in series", slug="free-in-series", start=_start(), event_series=series
    )
    return series


def _start() -> datetime:
    return timezone.now() + timedelta(days=10)


def _ticket(event: Event, user: RevelUser, status: Ticket.TicketStatus) -> Ticket:
    tier = TicketTier.objects.filter(event=event).first() or TicketTier.objects.create(
        event=event, name="Standard", price=0
    )
    return Ticket.objects.create(event=event, tier=tier, user=user, status=status, guest_name="Holder")


class TestDeleteEventService:
    @pytest.mark.parametrize("status", REFUSED_STATUSES)
    def test_event_with_an_issued_ticket_is_not_deleted(
        self, event: Event, member_user: RevelUser, status: Ticket.TicketStatus
    ) -> None:
        """An ACTIVE, CHECKED_IN or CANCELLED ticket has payment records: the delete is refused."""
        ticket = _ticket(event, member_user, status)

        with pytest.raises(EventHasTicketsError):
            delete_event(event)

        assert Event.objects.filter(pk=event.pk).exists()
        assert Ticket.objects.filter(pk=ticket.pk).exists()

    def test_event_with_only_pending_tickets_is_deleted(self, event: Event, member_user: RevelUser) -> None:
        """An unfinished checkout does not block the delete; it cascades."""
        ticket = _ticket(event, member_user, Ticket.TicketStatus.PENDING)

        delete_event(event)

        assert not Event.objects.filter(pk=event.pk).exists()
        assert not Ticket.objects.filter(pk=ticket.pk).exists()

    def test_event_without_tickets_is_deleted(self, event: Event) -> None:
        delete_event(event)

        assert not Event.objects.filter(pk=event.pk).exists()


class TestDeleteEventSeriesService:
    def test_series_with_an_event_holding_an_active_ticket_is_not_deleted(
        self, event_series: EventSeries, event: Event, member_user: RevelUser
    ) -> None:
        ticket = _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)

        with pytest.raises(EventHasTicketsError):
            delete_event_series(event_series)

        assert EventSeries.objects.filter(pk=event_series.pk).exists()
        assert Event.objects.filter(pk=event.pk).exists()
        assert Ticket.objects.filter(pk=ticket.pk).exists()

    def test_series_with_only_pending_tickets_is_deleted(
        self, event_series: EventSeries, event: Event, member_user: RevelUser
    ) -> None:
        _ticket(event, member_user, Ticket.TicketStatus.PENDING)

        delete_event_series(event_series)

        assert not EventSeries.objects.filter(pk=event_series.pk).exists()
        assert not Event.objects.filter(pk=event.pk).exists()


class TestDeleteRoutes:
    def test_delete_event_returns_409(
        self, organization_owner_client: Client, event: Event, member_user: RevelUser
    ) -> None:
        _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)

        response = organization_owner_client.delete(reverse("api:delete_event", kwargs={"event_id": event.pk}))

        assert response.status_code == 409, response.content
        assert "detail" in response.json()
        assert Event.objects.filter(pk=event.pk).exists()

    def test_delete_event_series_returns_409(
        self, organization_owner_client: Client, event_series: EventSeries, event: Event, member_user: RevelUser
    ) -> None:
        _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)

        response = organization_owner_client.delete(
            reverse("api:delete_event_series", kwargs={"series_id": event_series.pk})
        )

        assert response.status_code == 409, response.content
        assert "detail" in response.json()
        assert EventSeries.objects.filter(pk=event_series.pk).exists()
        assert Event.objects.filter(pk=event.pk).exists()


def _delete_view(admin_client: Client, model: str, pk: t.Any) -> t.Any:
    return admin_client.post(reverse(f"admin:events_{model}_delete", args=[pk]), {"post": "yes"}, follow=True)


def _bulk_delete(admin_client: Client, model: str, pks: list[t.Any]) -> t.Any:
    data = {"action": "delete_selected", "_selected_action": [str(pk) for pk in pks], "post": "yes"}
    return admin_client.post(reverse(f"admin:events_{model}_changelist"), data, follow=True)


class TestAdminDelete:
    def test_event_delete_page_refuses_an_event_with_an_active_ticket(
        self, admin_client: Client, event: Event, member_user: RevelUser
    ) -> None:
        ticket = _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)

        response = _delete_view(admin_client, "event", event.pk)

        assert response.status_code == 200
        assert "cannot be deleted" in response.content.decode()
        assert Event.objects.filter(pk=event.pk).exists()
        assert Ticket.objects.filter(pk=ticket.pk).exists()

    def test_event_bulk_delete_refuses_the_whole_mixed_selection(
        self, admin_client: Client, event: Event, free_event: Event, member_user: RevelUser
    ) -> None:
        """One blocked event stops the bulk action: the free event stays too."""
        _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)

        response = _bulk_delete(admin_client, "event", [event.pk, free_event.pk])

        # Refused up front by get_deleted_objects, not rolled back later by the delete_model fallback (a 403).
        assert response.status_code == 200
        assert "cannot be deleted" in response.content.decode()

        assert Event.objects.filter(pk=event.pk).exists()
        assert Event.objects.filter(pk=free_event.pk).exists()

    def test_event_series_delete_page_refuses_a_series_with_an_active_ticket(
        self, admin_client: Client, event_series: EventSeries, event: Event, member_user: RevelUser
    ) -> None:
        _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)

        response = _delete_view(admin_client, "eventseries", event_series.pk)

        assert response.status_code == 200
        assert "cannot be deleted" in response.content.decode()
        assert EventSeries.objects.filter(pk=event_series.pk).exists()
        assert Event.objects.filter(pk=event.pk).exists()

    def test_event_series_bulk_delete_refuses_the_whole_mixed_selection(
        self,
        admin_client: Client,
        event_series: EventSeries,
        free_series: EventSeries,
        event: Event,
        member_user: RevelUser,
    ) -> None:
        _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)

        response = _bulk_delete(admin_client, "eventseries", [event_series.pk, free_series.pk])

        # Refused up front by get_deleted_objects, not rolled back later by the delete_model fallback (a 403).
        assert response.status_code == 200
        assert "cannot be deleted" in response.content.decode()

        assert EventSeries.objects.filter(pk=event_series.pk).exists()
        assert EventSeries.objects.filter(pk=free_series.pk).exists()

    def test_event_delete_model_refuses_a_ticket_sold_after_the_check(
        self, rf: t.Any, superuser: RevelUser, event: Event, member_user: RevelUser
    ) -> None:
        """The race fallback: a ticket sold after the confirmation page makes delete_model raise PermissionDenied."""
        ticket = _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)
        request = rf.post("/")
        request.user = superuser

        with pytest.raises(PermissionDenied):
            EventAdmin(Event, AdminSite()).delete_model(request, event)

        assert Event.objects.filter(pk=event.pk).exists()
        assert Ticket.objects.filter(pk=ticket.pk).exists()

    def test_event_series_delete_model_refuses_a_ticket_sold_after_the_check(
        self, rf: t.Any, superuser: RevelUser, event_series: EventSeries, event: Event, member_user: RevelUser
    ) -> None:
        _ticket(event, member_user, Ticket.TicketStatus.ACTIVE)
        request = rf.post("/")
        request.user = superuser

        with pytest.raises(PermissionDenied):
            EventSeriesAdmin(EventSeries, AdminSite()).delete_model(request, event_series)

        assert EventSeries.objects.filter(pk=event_series.pk).exists()
