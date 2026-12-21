"""The attendee potluck twins (``me:potluck``, #1911) and the 400 for an already-claimed item (#1829).

The twins sit behind ``RequireScope("me:potluck")``, which a session token passes, so the rules under test
(entitlement, ``potluck_open`` with no staff shortcut, the holder check) are exercised through session clients.
The scope gate itself is pinned in ``oauth/tests/test_scope_enforcement.py``.
"""

import json
import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, EventRSVP, PotluckItem, Ticket

pytestmark = pytest.mark.django_db

ALREADY_CLAIMED = "This item is already claimed."


def _rsvp(event: Event, user: RevelUser) -> None:
    EventRSVP.objects.create(event=event, user=user, status=EventRSVP.RsvpStatus.YES)


def _post(client: Client, url: str, payload: dict[str, t.Any] | None = None) -> t.Any:
    return client.post(url, data=json.dumps(payload or {}), content_type="application/json")


def _items_url(event: Event) -> str:
    return reverse("api:list_potluck_items_as_attendee", kwargs={"event_id": event.id})


def _create_url(event: Event) -> str:
    return reverse("api:create_potluck_item_as_attendee", kwargs={"event_id": event.id})


def _item_url(name: str, event: Event, item: PotluckItem) -> str:
    return reverse(f"api:{name}", kwargs={"event_id": event.id, "item_id": item.id})


class TestListTwin:
    def test_list_returns_flags_and_no_assignee(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser, revel_user_factory: t.Any
    ) -> None:
        _rsvp(event, nonmember_user)
        other = revel_user_factory(first_name="Hidden", last_name="Holder")
        PotluckItem.objects.create(event=event, name="Mine", item_type="food", assignee=nonmember_user)
        PotluckItem.objects.create(event=event, name="Theirs", item_type="food", assignee=other)
        PotluckItem.objects.create(event=event, name="Free", item_type="food")

        response = nonmember_client.get(_items_url(event))

        assert response.status_code == 200, response.content
        rows = {row["name"]: row for row in response.json()}
        assert (rows["Mine"]["is_assigned"], rows["Mine"]["is_owned"]) == (True, True)
        assert (rows["Theirs"]["is_assigned"], rows["Theirs"]["is_owned"]) == (True, False)
        assert (rows["Free"]["is_assigned"], rows["Free"]["is_owned"]) == (False, False)
        assert all("assignee" not in row and "assignee_name" not in row for row in rows.values())
        assert "Hidden" not in response.content.decode() and other.email not in response.content.decode()


class TestCreateTwin:
    def test_create_with_claim_assigns_the_caller(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser
    ) -> None:
        _rsvp(event, nonmember_user)
        Event.objects.filter(pk=event.pk).update(potluck_open=True)

        response = _post(nonmember_client, _create_url(event), {"name": "Salad", "item_type": "food", "claim": True})

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["is_assigned"] is True and body["is_owned"] is True
        item = PotluckItem.objects.get(event=event, name="Salad")
        assert item.assignee_id == nonmember_user.id and item.created_by_id == nonmember_user.id

    def test_create_without_claim_leaves_the_item_free(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser
    ) -> None:
        _rsvp(event, nonmember_user)
        Event.objects.filter(pk=event.pk).update(potluck_open=True)
        response = _post(nonmember_client, _create_url(event), {"name": "Salad", "item_type": "food"})
        assert response.status_code == 200, response.content
        assert PotluckItem.objects.get(event=event, name="Salad").assignee_id is None

    def test_closed_potluck_refuses_an_attendee(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser
    ) -> None:
        _rsvp(event, nonmember_user)
        assert event.potluck_open is False
        response = _post(nonmember_client, _create_url(event), {"name": "Salad", "item_type": "food", "claim": True})
        assert response.status_code == 403
        assert not PotluckItem.objects.filter(event=event).exists()

    def test_closed_potluck_refuses_the_owner_on_the_twin_but_not_on_the_session_route(
        self, organization_owner_client: Client, event: Event
    ) -> None:
        """No staff shortcut on the twin: an attendee scope never buys organizer powers."""
        payload = {"name": "Salad", "item_type": "food"}
        twin = _post(organization_owner_client, _create_url(event), payload)
        assert twin.status_code == 403
        assert not PotluckItem.objects.filter(event=event).exists()

        session = _post(
            organization_owner_client, reverse("api:create_potluck_item", kwargs={"event_id": event.id}), payload
        )
        assert session.status_code == 200, session.content

    def test_closed_potluck_refuses_staff_on_the_twin_but_not_on_the_session_route(
        self, organization_staff_client: Client, event: Event
    ) -> None:
        payload = {"name": "Salad", "item_type": "food"}
        twin = _post(organization_staff_client, _create_url(event), payload)
        assert twin.status_code == 403
        assert not PotluckItem.objects.filter(event=event).exists()

        session = _post(
            organization_staff_client, reverse("api:create_potluck_item", kwargs={"event_id": event.id}), payload
        )
        assert session.status_code == 200, session.content

    def test_open_potluck_lets_staff_create_on_the_twin(self, organization_staff_client: Client, event: Event) -> None:
        Event.objects.filter(pk=event.pk).update(potluck_open=True)
        response = _post(organization_staff_client, _create_url(event), {"name": "Salad", "item_type": "food"})
        assert response.status_code == 200, response.content

    def test_a_user_without_ticket_or_rsvp_is_refused(self, nonmember_client: Client, event: Event) -> None:
        Event.objects.filter(pk=event.pk).update(potluck_open=True)
        response = _post(nonmember_client, _create_url(event), {"name": "Salad", "item_type": "food"})
        assert response.status_code == 403


class TestClaimTwin:
    def test_claim_by_an_attendee(self, nonmember_client: Client, event: Event, nonmember_user: RevelUser) -> None:
        _rsvp(event, nonmember_user)
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies")
        response = _post(nonmember_client, _item_url("claim_potluck_item_as_attendee", event, item))
        assert response.status_code == 200, response.content
        assert response.json()["is_owned"] is True
        item.refresh_from_db()
        assert item.assignee_id == nonmember_user.id

    def test_claim_by_a_ticket_holder(self, nonmember_client: Client, event: Event, nonmember_user: RevelUser) -> None:
        tier = event.ticket_tiers.first()
        assert tier is not None
        Ticket.objects.create(guest_name="Guest", event=event, user=nonmember_user, tier=tier)
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies")
        response = _post(nonmember_client, _item_url("claim_potluck_item_as_attendee", event, item))
        assert response.status_code == 200, response.content

    def test_claim_works_while_the_potluck_is_closed(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser
    ) -> None:
        _rsvp(event, nonmember_user)
        assert event.potluck_open is False
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies")
        response = _post(nonmember_client, _item_url("claim_potluck_item_as_attendee", event, item))
        assert response.status_code == 200, response.content

    def test_claim_by_an_ineligible_user_is_forbidden(self, nonmember_client: Client, event: Event) -> None:
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies")
        response = _post(nonmember_client, _item_url("claim_potluck_item_as_attendee", event, item))
        assert response.status_code == 403
        item.refresh_from_db()
        assert item.assignee_id is None

    def test_a_maybe_rsvp_is_not_enough(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser
    ) -> None:
        EventRSVP.objects.create(event=event, user=nonmember_user, status=EventRSVP.RsvpStatus.MAYBE)
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies")
        response = _post(nonmember_client, _item_url("claim_potluck_item_as_attendee", event, item))
        assert response.status_code == 403

    def test_an_item_held_by_someone_else_is_400_and_names_nobody(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser, revel_user_factory: t.Any
    ) -> None:
        _rsvp(event, nonmember_user)
        holder = revel_user_factory(first_name="Hidden", last_name="Holder")
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies", assignee=holder)

        response = _post(nonmember_client, _item_url("claim_potluck_item_as_attendee", event, item))

        assert response.status_code == 400, response.content
        assert response.json() == {"detail": ALREADY_CLAIMED}
        text = response.content.decode()
        for secret in (holder.email, holder.username, str(holder.id), "Hidden", "Holder"):
            assert secret not in text
        item.refresh_from_db()
        assert item.assignee_id == holder.id

    def test_reclaiming_your_own_item_is_idempotent(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser
    ) -> None:
        _rsvp(event, nonmember_user)
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies", assignee=nonmember_user)
        response = _post(nonmember_client, _item_url("claim_potluck_item_as_attendee", event, item))
        assert response.status_code == 200, response.content


class TestUnclaimTwin:
    def test_unclaim_by_the_holder(self, nonmember_client: Client, event: Event, nonmember_user: RevelUser) -> None:
        _rsvp(event, nonmember_user)
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies", assignee=nonmember_user)
        response = _post(nonmember_client, _item_url("unclaim_potluck_item_as_attendee", event, item))
        assert response.status_code == 200, response.content
        assert response.json()["is_assigned"] is False
        item.refresh_from_db()
        assert item.assignee_id is None

    def test_unclaim_accepts_a_cancelled_ticket(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser
    ) -> None:
        tier = event.ticket_tiers.first()
        assert tier is not None
        Ticket.objects.create(
            guest_name="Guest", event=event, user=nonmember_user, tier=tier, status=Ticket.TicketStatus.CANCELLED
        )
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies", assignee=nonmember_user)
        response = _post(nonmember_client, _item_url("unclaim_potluck_item_as_attendee", event, item))
        assert response.status_code == 200, response.content

    def test_unclaim_by_a_non_holder_is_404(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser, revel_user_factory: t.Any
    ) -> None:
        _rsvp(event, nonmember_user)
        holder = revel_user_factory()
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies", assignee=holder)
        response = _post(nonmember_client, _item_url("unclaim_potluck_item_as_attendee", event, item))
        assert response.status_code == 404
        item.refresh_from_db()
        assert item.assignee_id == holder.id


class TestSessionClaimAlreadyClaimed:
    def test_the_session_claim_route_answers_400_not_500(
        self, nonmember_client: Client, event: Event, nonmember_user: RevelUser, revel_user_factory: t.Any
    ) -> None:
        """Regression (#1829): a service ``ValueError`` used to surface as a 500."""
        _rsvp(event, nonmember_user)
        holder = revel_user_factory()
        item = PotluckItem.objects.create(event=event, name="Napkins", item_type="supplies", assignee=holder)
        response = _post(nonmember_client, _item_url("claim_potluck_item", event, item))
        assert response.status_code == 400, response.content
        assert response.json() == {"detail": ALREADY_CLAIMED}


class TestOrganizerAndVisibility:
    def test_the_owner_claims_on_the_twin_without_a_ticket_or_rsvp(
        self, organization_owner_client: Client, event: Event
    ) -> None:
        """App parity: owner and staff count as entitled (``user_may_hold_potluck_claims``), as the label says."""
        item = PotluckItem.objects.create(event=event, name="Bread", item_type="food")
        owner_id = event.organization.owner_id
        assert not Ticket.objects.filter(event=event, user_id=owner_id).exists()
        assert not EventRSVP.objects.filter(event=event, user_id=owner_id).exists()

        response = _post(organization_owner_client, _item_url("claim_potluck_item_as_attendee", event, item))

        assert response.status_code == 200, response.content
        item.refresh_from_db()
        assert item.assignee_id == owner_id

    def test_a_twin_claim_on_an_event_the_user_cannot_see_is_404(self, nonmember_client: Client, event: Event) -> None:
        """The event lookup runs first, so an invisible event answers 404, not 403, and the item stays free."""
        Event.objects.filter(pk=event.pk).update(status=Event.EventStatus.DRAFT)
        item = PotluckItem.objects.create(event=event, name="Hidden dish", item_type="food")

        response = _post(nonmember_client, _item_url("claim_potluck_item_as_attendee", event, item))

        assert response.status_code == 404, response.content
        item.refresh_from_db()
        assert item.assignee_id is None
