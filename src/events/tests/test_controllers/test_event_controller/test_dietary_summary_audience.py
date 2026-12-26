"""Who gets which rows from ``GET /events/{event_id}/dietary-summary``."""

import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import DietaryPreference, DietaryRestriction, FoodItem, RevelUser, UserDietaryPreference
from conftest import RevelUserFactory
from events.models import Event, EventInvitation, EventRSVP, EventWaitList, Ticket, TicketTier

pytestmark = pytest.mark.django_db

PUBLIC_ONLY = {"foods": {"Peanuts": ["public note"]}, "preferences": {"Vegan": ["public comment"]}}
EVERYTHING = {
    "foods": {"Peanuts": ["public note"], "Gluten": ["private note"]},
    "preferences": {"Vegan": ["public comment"], "Vegetarian": ["private comment"]},
}
NOTHING: dict[str, dict[str, list[str]]] = {"foods": {}, "preferences": {}}


def _ticket(event: Event, user: RevelUser, status: Ticket.TicketStatus) -> Ticket:
    tier = TicketTier.objects.filter(event=event).first()
    assert tier is not None
    return Ticket.objects.create(guest_name="Guest", event=event, user=user, tier=tier, status=status)


@pytest.fixture
def dietary_event(event: Event, revel_user_factory: RevelUserFactory) -> Event:
    """``event`` with one attendee who has a public and a private entry of each kind, and one YES RSVP."""
    EventRSVP.objects.create(event=event, user=revel_user_factory(), status=EventRSVP.RsvpStatus.YES)
    attendee = revel_user_factory()
    _ticket(event, attendee, Ticket.TicketStatus.ACTIVE)
    for food, note, is_public in (("Peanuts", "public note", True), ("Gluten", "private note", False)):
        DietaryRestriction.objects.create(
            user=attendee,
            food_item=FoodItem.objects.get_or_create(name=food)[0],
            restriction_type=DietaryRestriction.RestrictionType.ALLERGY,
            notes=note,
            is_public=is_public,
        )
    for name, comment, is_public in (("Vegan", "public comment", True), ("Vegetarian", "private comment", False)):
        UserDietaryPreference.objects.create(
            user=attendee,
            preference=DietaryPreference.objects.get_or_create(name=name)[0],
            comment=comment,
            is_public=is_public,
        )
    return event


def _summary(client: Client, event: Event) -> dict[str, dict[str, list[str]]]:
    """The visible texts per food item and per preference."""
    response = client.get(reverse("api:event_dietary_summary", args=[event.id]))
    assert response.status_code == 200, response.content
    data: dict[str, t.Any] = response.json()
    return {
        "foods": {row["food_item"]: row["notes"] for row in data["restrictions"]},
        "preferences": {row["name"]: row["comments"] for row in data["preferences"]},
    }


@pytest.mark.parametrize("status", [Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.CHECKED_IN])
def test_ticket_holder_who_attends_sees_public_rows(
    nonmember_client: Client, nonmember_user: RevelUser, dietary_event: Event, status: Ticket.TicketStatus
) -> None:
    _ticket(dietary_event, nonmember_user, status)
    assert _summary(nonmember_client, dietary_event) == PUBLIC_ONLY


def test_yes_rsvp_sees_public_rows(nonmember_client: Client, nonmember_user: RevelUser, dietary_event: Event) -> None:
    EventRSVP.objects.create(event=dietary_event, user=nonmember_user, status=EventRSVP.RsvpStatus.YES)
    assert _summary(nonmember_client, dietary_event) == PUBLIC_ONLY


@pytest.mark.parametrize("status", [Ticket.TicketStatus.PENDING, Ticket.TicketStatus.CANCELLED])
def test_ticket_that_does_not_attend_sees_nothing(
    nonmember_client: Client, nonmember_user: RevelUser, dietary_event: Event, status: Ticket.TicketStatus
) -> None:
    _ticket(dietary_event, nonmember_user, status)
    assert _summary(nonmember_client, dietary_event) == NOTHING


@pytest.mark.parametrize("status", [EventRSVP.RsvpStatus.MAYBE, EventRSVP.RsvpStatus.NO])
def test_other_rsvp_sees_nothing(
    nonmember_client: Client, nonmember_user: RevelUser, dietary_event: Event, status: EventRSVP.RsvpStatus
) -> None:
    EventRSVP.objects.create(event=dietary_event, user=nonmember_user, status=status)
    assert _summary(nonmember_client, dietary_event) == NOTHING


def test_waitlist_and_invitation_see_nothing(
    nonmember_client: Client, nonmember_user: RevelUser, dietary_event: Event
) -> None:
    EventWaitList.objects.create(event=dietary_event, user=nonmember_user)
    EventInvitation.objects.create(event=dietary_event, user=nonmember_user)
    assert _summary(nonmember_client, dietary_event) == NOTHING


@pytest.mark.parametrize("with_ticket", [True, False])
def test_attendee_of_another_event_sees_nothing(
    nonmember_client: Client, nonmember_user: RevelUser, dietary_event: Event, public_event: Event, with_ticket: bool
) -> None:
    if with_ticket:
        tier = TicketTier.objects.create(event=public_event, name="Other")
        Ticket.objects.create(
            guest_name="Guest", event=public_event, user=nonmember_user, tier=tier, status=Ticket.TicketStatus.ACTIVE
        )
    else:
        EventRSVP.objects.create(event=public_event, user=nonmember_user, status=EventRSVP.RsvpStatus.YES)
    assert _summary(nonmember_client, dietary_event) == NOTHING


def test_stranger_sees_nothing(nonmember_client: Client, dietary_event: Event) -> None:
    assert _summary(nonmember_client, dietary_event) == NOTHING


def test_member_who_does_not_attend_sees_nothing(member_client: Client, dietary_event: Event) -> None:
    assert _summary(member_client, dietary_event) == NOTHING


def test_anonymous_is_refused(client: Client, dietary_event: Event) -> None:
    assert client.get(reverse("api:event_dietary_summary", args=[dietary_event.id])).status_code == 401


@pytest.mark.parametrize(
    "client_fixture", ["organization_owner_client", "organization_staff_client", "superuser_client"]
)
def test_staff_see_every_row(request: pytest.FixtureRequest, dietary_event: Event, client_fixture: str) -> None:
    assert _summary(request.getfixturevalue(client_fixture), dietary_event) == EVERYTHING
