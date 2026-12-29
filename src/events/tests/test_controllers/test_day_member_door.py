"""The door routes for a ticket for another person (#2072)."""

# ruff: noqa: F811  (the imported fixtures are the test parameters)

import json
import typing as t

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Blacklist, Event, OrganizationUserNote, Ticket, TicketDayMember
from events.service import day_member_service
from events.tests.day_member_door_helpers import (  # noqa: F401  (fixtures)
    EMAIL,
    EVENT_RULE,
    NAME,
    TIER_RULE,
    buyer,
    day_member_tier,
    door_event,
    make_ticket,
    own_code,
    person_ticket,
    row_of,
    tier,
)
from mcp_server.tests.conftest import make_token
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db

Make = t.Callable[..., Ticket]


@pytest.fixture
def app_client(
    organization_owner_user: RevelUser,
    oauth_app: OAuthApplication,  # noqa: F811
    oauth_provider: None,  # noqa: F811
) -> Client:
    token = make_token(organization_owner_user, oauth_app, "org:read org:checkin org:tickets", resource=[])
    return Client(HTTP_AUTHORIZATION=f"Bearer {token}")


def _check_in(client: Client, event: Event, code: str, payload: dict[str, t.Any] | None = None) -> t.Any:
    url = reverse("api:check_in_ticket", kwargs={"event_id": event.pk, "code": code})
    return client.post(url, data=json.dumps(payload or {}), content_type="application/json")


def _detail(client: Client, event: Event, code: object) -> t.Any:
    return client.get(reverse("api:get_ticket", kwargs={"event_id": event.pk, "ticket_id": code}))


def _search(client: Client, event: Event, term: str) -> list[str]:
    url = reverse("api:list_tickets", kwargs={"event_id": event.pk})
    response = client.get(url, {"search": term})
    assert response.status_code == 200, response.content
    return [row["id"] for row in response.json()["results"]]


def test_buyers_copy_answers_409_then_checks_in(
    organization_owner_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket()

    refused = _check_in(organization_owner_client, door_event, str(ticket.pk))
    assert refused.status_code == 409, refused.content
    body = refused.json()
    assert (body["code"], body["full_name"], body["organization_name"]) == ("day_member_confirm_person", NAME, "Org")
    assert body["texts"] == [EVENT_RULE, TIER_RULE]

    done = _check_in(organization_owner_client, door_event, str(ticket.pk), {"confirm_person": True})
    assert done.status_code == 200, done.content
    assert done.json()["day_member"] == {
        "state": "confirmed",
        "full_name": NAME,
        "informed": True,
        "banned": False,
        "name_check": False,
    }
    assert done.json()["membership"]["tier_name"] == "Day Member"


def test_own_code_needs_no_confirmation(
    organization_owner_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket()

    scanned = own_code(ticket)

    done = _check_in(organization_owner_client, door_event, scanned)

    assert done.status_code == 200, done.content
    assert done.json()["day_member"]["state"] == "confirmed"

    again = _check_in(organization_owner_client, door_event, scanned)
    assert (again.status_code, again.json()["detail"]) == (400, "This ticket has already been checked in.")


def test_the_refusal_tells_that_the_person_is_banned(
    organization_owner_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket()
    free = _check_in(organization_owner_client, door_event, str(ticket.pk)).json()
    Blacklist.objects.create(organization=door_event.organization, email=EMAIL)

    banned = _check_in(organization_owner_client, door_event, str(ticket.pk)).json()

    assert (free["banned"], banned["banned"]) == (False, True)


@pytest.mark.parametrize("by_staff", [True, False])
def test_the_ticket_cannot_be_renamed(
    organization_owner_client: Client, door_event: Event, person_ticket: Make, buyer: RevelUser, by_staff: bool
) -> None:
    ticket = person_ticket()
    if by_staff:
        client = organization_owner_client
        url = reverse("api:admin_update_ticket_guest_name", kwargs={"event_id": door_event.pk, "ticket_id": ticket.pk})
    else:
        client = Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(buyer).access_token}")  # type: ignore[attr-defined]
        url = reverse("api:dashboard_update_ticket_guest_name", kwargs={"ticket_id": ticket.pk})

    response = client.patch(url, {"guest_name": "Someone Else"}, content_type="application/json")

    assert response.status_code == 409, response.content
    ticket.refresh_from_db()
    assert ticket.guest_name == ""


def test_without_membership_from_the_payload(
    organization_owner_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket(emailed=False)

    refused = _check_in(organization_owner_client, door_event, str(ticket.pk))
    assert (refused.status_code, refused.json()["code"]) == (409, "day_member_not_informed")

    done = _check_in(organization_owner_client, door_event, str(ticket.pk), {"without_membership": True})
    assert done.status_code == 200, done.content
    assert done.json()["membership"] is None


def test_detail_shows_the_person_and_no_note_about_the_buyer(
    organization_owner_client: Client, door_event: Event, person_ticket: Make, buyer: RevelUser
) -> None:
    ticket = person_ticket()
    OrganizationUserNote.objects.create(organization=door_event.organization, user=buyer, body="About the buyer")

    response = _detail(organization_owner_client, door_event, own_code(ticket))

    assert response.status_code == 200, response.content
    assert response.json()["day_member"] == {
        "state": "waiting",
        "full_name": NAME,
        "informed": True,
        "banned": False,
        "name_check": False,
    }
    assert response.json()["private_note"] is None

    _check_in(organization_owner_client, door_event, str(ticket.pk), {"confirm_person": True})
    after = _detail(organization_owner_client, door_event, ticket.pk).json()["day_member"]
    assert (after["state"], after["full_name"]) == ("confirmed", NAME)


def test_app_token_gets_the_refusal_and_answers_without_the_person(
    app_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket()

    refused = _check_in(app_client, door_event, str(ticket.pk))
    assert refused.status_code == 409, refused.content
    assert refused.json()["code"] == "day_member_confirm_person"
    assert NAME not in refused.content.decode()
    assert not refused.json()["texts"]

    detail = _detail(app_client, door_event, ticket.pk)
    assert detail.status_code == 200, detail.content
    assert detail.json()["day_member"] is None
    assert NAME not in detail.content.decode()

    done = _check_in(app_client, door_event, str(ticket.pk), {"confirm_person": True})
    assert done.status_code == 200, done.content
    assert done.json()["day_member"] is None
    assert NAME not in done.content.decode()


def test_search_finds_the_person_for_a_session_only(
    organization_owner_client: Client,
    app_client: Client,
    door_event: Event,
    person_ticket: Make,
    make_ticket: Make,
) -> None:
    ticket = person_ticket()
    make_ticket()

    assert _search(organization_owner_client, door_event, "ada pers") == [str(ticket.pk)]
    assert _search(app_client, door_event, "ada") == []

    # Waiting for the cancellation email: the name is stored, but nobody sees it.
    TicketDayMember.objects.update(state=TicketDayMember.State.CANCELLED, code=None)
    assert _search(organization_owner_client, door_event, "ada pers") == []


def test_search_finds_the_person_by_email_for_a_session_only(
    organization_owner_client: Client, app_client: Client, door_event: Event, person_ticket: Make, make_ticket: Make
) -> None:
    ticket = person_ticket()
    make_ticket()
    url = reverse("api:list_tickets", kwargs={"event_id": door_event.pk})

    assert _search(organization_owner_client, door_event, EMAIL.upper()) == [str(ticket.pk)]
    answer = organization_owner_client.get(url, {"search": EMAIL}).content.decode()
    assert NAME in answer and EMAIL not in answer  # staff find it, but do not see the address
    assert _search(app_client, door_event, EMAIL) == []

    TicketDayMember.objects.update(state=TicketDayMember.State.CANCELLED, code=None)
    assert _search(organization_owner_client, door_event, EMAIL) == []


def test_search_by_email_needs_the_full_address(
    organization_owner_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket()
    local, domain = EMAIL.split("@")

    assert _search(organization_owner_client, door_event, EMAIL) == [str(ticket.pk)]
    for part in (f"{local}@", f"@{domain}", domain, EMAIL[:-1], EMAIL[1:]):
        assert _search(organization_owner_client, door_event, part) == [], part


def test_search_by_email_finds_nothing_after_the_deletion(
    organization_owner_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket()
    day_member_service.erase_by_token(day_member_service.make_token(row_of(ticket)))

    assert _search(organization_owner_client, door_event, EMAIL) == []


def test_normal_check_in_runs_no_day_member_query(
    organization_owner_client: Client, door_event: Event, make_ticket: Make
) -> None:
    ticket = make_ticket()

    with CaptureQueriesContext(connection) as ctx:
        response = _check_in(organization_owner_client, door_event, str(ticket.pk))

    assert response.status_code == 200, response.content
    assert response.json()["day_member"] is None
    table = f'FROM "{TicketDayMember._meta.db_table}"'
    assert not [q["sql"] for q in ctx.captured_queries if table in q["sql"]]
