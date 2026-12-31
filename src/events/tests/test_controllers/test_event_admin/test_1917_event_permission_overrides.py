"""A per-event staff override decides the event-admin permission checks (#1917).

A permission that the override names wins for that event. A permission that it leaves out follows the
default permission map (#2137). Another event of the same organization keeps the default map. The organization owner
is never affected.
"""

import json
import typing as t
import uuid
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import (
    Event,
    Organization,
    OrganizationStaff,
    OrganizationUserNote,
    PermissionsSchema,
    Ticket,
    TicketTier,
)

pytestmark = pytest.mark.django_db

NOTE = "Prefers quiet seating"


def _client(
    organization: Organization,
    user: RevelUser,
    default: dict[str, bool],
    overrides: dict[uuid.UUID, dict[str, bool]] | None = None,
) -> Client:
    schema = PermissionsSchema.model_validate({"default": default, "event_overrides": overrides or {}})
    OrganizationStaff.objects.create(organization=organization, user=user, permissions=schema.model_dump(mode="json"))
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def other_event(organization: Organization) -> Event:
    """A second event of the same organization."""
    return Event.objects.create(
        organization=organization,
        name="Other",
        slug="other",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        max_attendees=10,
        status="open",
        start=timezone.now(),
    )


def _edit(client: Client, event: Event) -> int:
    response = client.put(
        reverse("api:edit_event", kwargs={"event_id": event.pk}),
        data=json.dumps({"name": "Renamed"}),
        content_type="application/json",
    )
    return int(response.status_code)


def _list_tickets(client: Client, event: Event) -> int:
    return int(client.get(reverse("api:list_tickets", kwargs={"event_id": event.pk})).status_code)


class TestEditEvent:
    def test_override_on_allows_when_default_off(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, other_event: Event
    ) -> None:
        client = _client(organization, organization_staff_user, {"edit_event": False}, {event.id: {"edit_event": True}})
        assert _edit(client, event) == 200
        assert _edit(client, other_event) == 403

    def test_override_off_denies_when_default_on(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, other_event: Event
    ) -> None:
        client = _client(organization, organization_staff_user, {"edit_event": True}, {event.id: {"edit_event": False}})
        assert _edit(client, other_event) == 200  # the same request is accepted by the default map
        assert _edit(client, event) == 403

    @pytest.mark.parametrize("default", [True, False])
    def test_left_out_follows_the_default(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, default: bool
    ) -> None:
        overrides = {event.id: {"check_in_attendees": True}}
        client = _client(organization, organization_staff_user, {"edit_event": default}, overrides)
        assert _edit(client, event) == (200 if default else 403)

    def test_owner_unaffected(self, organization_owner_client: Client, event: Event) -> None:
        assert _edit(organization_owner_client, event) == 200


class TestManageTickets:
    def test_override_on_allows_when_default_off(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, other_event: Event
    ) -> None:
        client = _client(
            organization, organization_staff_user, {"manage_tickets": False}, {event.id: {"manage_tickets": True}}
        )
        assert _list_tickets(client, event) == 200
        assert _list_tickets(client, other_event) == 403

    def test_override_off_denies_when_default_on(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, other_event: Event
    ) -> None:
        client = _client(
            organization, organization_staff_user, {"manage_tickets": True}, {event.id: {"manage_tickets": False}}
        )
        assert _list_tickets(client, other_event) == 200  # the same request is accepted by the default map
        assert _list_tickets(client, event) == 403

    def test_owner_unaffected(self, organization_owner_client: Client, event: Event) -> None:
        assert _list_tickets(organization_owner_client, event) == 200


class TestRefundGateOnCancel:
    """Cancel with refunds: the inline ``manage_tickets`` check follows the event override."""

    def _cancel(self, client: Client, event: Event) -> int:
        url = reverse("api:update_event_status", kwargs={"event_id": event.pk, "status": Event.EventStatus.CANCELLED})
        with patch("events.tasks.refunds.refund_cancelled_event_tickets.delay"):
            response = client.post(url, data={"refund_tickets": True}, content_type="application/json")
        return int(response.status_code)

    def test_override_revokes_manage_tickets(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, other_event: Event
    ) -> None:
        client = _client(
            organization,
            organization_staff_user,
            {"manage_event": True, "manage_tickets": True},
            {event.id: {"manage_event": True, "manage_tickets": False}},
        )
        assert self._cancel(client, other_event) == 200  # the same request is accepted by the default map
        assert self._cancel(client, event) == 403

    def test_override_grants_manage_tickets(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, other_event: Event
    ) -> None:
        client = _client(
            organization,
            organization_staff_user,
            {"manage_event": True, "manage_tickets": False},
            {event.id: {"manage_event": True, "manage_tickets": True}},
        )
        assert self._cancel(client, other_event) == 403
        assert self._cancel(client, event) == 200


class TestPrivateNoteAnnotation:
    @pytest.fixture
    def ticket(self, event: Event, event_ticket_tier: TicketTier, public_user: RevelUser) -> Ticket:
        OrganizationUserNote.objects.create(organization=event.organization, user=public_user, body=NOTE)
        return Ticket.objects.create(
            guest_name="Guest", user=public_user, event=event, tier=event_ticket_tier, status=Ticket.TicketStatus.ACTIVE
        )

    def _note(self, client: Client, event: Event, ticket: Ticket) -> t.Any:
        response = client.get(reverse("api:get_ticket", kwargs={"event_id": event.pk, "ticket_id": ticket.pk}))
        assert response.status_code == 200, response.content
        return response.json()["private_note"]

    def test_override_grants_check_in(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, ticket: Ticket
    ) -> None:
        client = _client(
            organization,
            organization_staff_user,
            {"manage_tickets": True, "check_in_attendees": False},
            {event.id: {"manage_tickets": True, "check_in_attendees": True}},
        )
        assert self._note(client, event, ticket) == NOTE

    def test_override_revokes_check_in(
        self, organization: Organization, organization_staff_user: RevelUser, event: Event, ticket: Ticket
    ) -> None:
        client = _client(
            organization,
            organization_staff_user,
            {"manage_tickets": True, "check_in_attendees": True},
            {event.id: {"manage_tickets": True, "check_in_attendees": False}},
        )
        assert self._note(client, event, ticket) is None
