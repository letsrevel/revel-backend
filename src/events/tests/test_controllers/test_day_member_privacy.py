"""Who sees the person of a ticket for another person, and what stays about them (#2072)."""

# ruff: noqa: F811  (the imported fixtures are the test parameters)

import json
import typing as t
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Blacklist, Event, MembershipRecord, MembershipTier, Ticket, TicketDayMember, TicketTier
from events.service import check_in_service, day_member_page, day_member_service, day_member_view
from events.tests.day_member_door_helpers import (  # noqa: F401  (fixtures)
    EMAIL,
    NAME,
    buyer,
    day_member_tier,
    door_event,
    make_ticket,
    person_ticket,
    row_of,
    tier,
)
from mcp_server.tests.conftest import make_token
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db

Make = t.Callable[..., Ticket]
AppClient = t.Callable[[RevelUser, str], Client]


@pytest.fixture
def app_client_of(
    oauth_app: OAuthApplication,  # noqa: F811
    oauth_provider: None,  # noqa: F811
) -> AppClient:
    def _client(user: RevelUser, scopes: str) -> Client:
        token = make_token(user, oauth_app, scopes, resource=[])
        return Client(HTTP_AUTHORIZATION=f"Bearer {token}")

    return _client


def _session_client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def _only_row(client: Client, url: str, ticket: Ticket) -> tuple[dict[str, t.Any], str]:
    response = client.get(url)
    assert response.status_code == 200, response.content
    (row,) = response.json()["results"]
    assert row["id"] == str(ticket.pk)
    return row, response.content.decode()


# --- App tokens and persons ---


def test_app_token_of_the_buyer_gets_no_person(app_client_of: AppClient, person_ticket: Make, buyer: RevelUser) -> None:
    buyer.email_verified = True  # app tokens are refused for unverified accounts
    buyer.save(update_fields=["email_verified"])
    ticket = person_ticket()

    row, body = _only_row(app_client_of(buyer, "me:read"), reverse("api:dashboard_tickets"), ticket)

    assert row["day_member"] is None
    assert NAME not in body
    assert EMAIL not in body


def test_session_of_the_buyer_gets_the_person(person_ticket: Make, buyer: RevelUser) -> None:
    ticket = person_ticket()

    row, _body = _only_row(_session_client(buyer), reverse("api:dashboard_tickets"), ticket)

    person = row["day_member"]
    assert (person["full_name"], person["email"], person["state"]) == (NAME, EMAIL, "waiting")


def test_app_token_of_the_organizer_gets_a_list_row_without_the_person(
    app_client_of: AppClient, door_event: Event, person_ticket: Make, organization_owner_user: RevelUser
) -> None:
    ticket = person_ticket()
    client = app_client_of(organization_owner_user, "org:read org:tickets")

    row, body = _only_row(client, reverse("api:list_tickets", kwargs={"event_id": door_event.pk}), ticket)

    assert row["day_member"] is None
    assert NAME not in body


@pytest.mark.parametrize(
    "route,status", [("confirm_ticket_payment", "pending"), ("unconfirm_ticket_payment", "active")]
)
def test_app_token_gets_no_person_in_the_payment_answers(
    app_client_of: AppClient, person_ticket: Make, organization_owner_user: RevelUser, route: str, status: str
) -> None:
    ticket = person_ticket(status)
    TicketTier.objects.filter(pk=ticket.tier_id).update(payment_method=TicketTier.PaymentMethod.OFFLINE)
    client = app_client_of(organization_owner_user, "org:read org:tickets")
    url = reverse(f"api:{route}", kwargs={"event_id": ticket.event_id, "ticket_id": ticket.pk})

    response = client.post(url, data={}, content_type="application/json")

    assert response.status_code == 200, response.content
    assert response.json()["day_member"] is None
    assert NAME not in response.content.decode()


def test_staff_session_gets_the_person_in_the_list_row(
    organization_owner_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket()
    url = reverse("api:list_tickets", kwargs={"event_id": door_event.pk})

    row, _body = _only_row(organization_owner_client, url, ticket)

    assert row["day_member"] == {"state": "waiting", "full_name": NAME}


# --- The register entry of a person ---


@pytest.mark.parametrize("earlier", ["another_event", "revoked", "another_tier"])
def test_an_earlier_record_does_not_stop_the_entry(
    door_event: Event,
    day_member_tier: MembershipTier,
    person_ticket: Make,
    organization_owner_user: RevelUser,
    earlier: str,
) -> None:
    event, granted, ended_reason = door_event, day_member_tier, None
    if earlier == "another_event":
        event = Event.objects.create(
            organization=door_event.organization,
            name="Other Event",
            slug="other-event",
            start=door_event.start,
            end=door_event.end,
        )
    elif earlier == "revoked":
        ended_reason = MembershipRecord.EndedReason.REVOKED
    else:
        granted = MembershipTier.objects.create(
            organization=door_event.organization, name="Other Day", kind=MembershipTier.Kind.TEMPORARY
        )
    old = MembershipRecord.objects.create(
        organization=door_event.organization,
        full_name=NAME,
        email=EMAIL,
        kind=MembershipRecord.Kind.TEMPORARY,
        tier=granted,
        tier_name=granted.name,
        valid_from=door_event.start,
        valid_until=door_event.end,
        source=MembershipRecord.Source.TICKET,
        event=event,
        ended_reason=ended_reason,
        acceptance_method=MembershipRecord.AcceptanceMethod.CHECK_IN,  # an entry that a check-in wrote
    )
    ticket = person_ticket()

    check_in_service.check_in_ticket(door_event, ticket.pk, organization_owner_user, confirm_person=True)

    new = MembershipRecord.objects.exclude(pk=old.pk).get()
    assert (new.ticket, new.event, new.tier) == (ticket, ticket.event, day_member_tier)


def test_cancel_of_the_persons_own_unused_ticket_keeps_the_entry_of_their_check_in(
    door_event: Event, person_ticket: Make, tier: TicketTier, organization_owner_user: RevelUser
) -> None:
    """The person has an account and an own ticket too: that ticket's entry is revoked with it, not the other one."""
    Event.objects.filter(pk=door_event.pk).update(start=timezone.now() + timedelta(hours=1))
    person = RevelUser.objects.create_user(username=EMAIL, email=EMAIL, email_verified=True)
    own = Ticket.objects.create(event=door_event, tier=tier, user=person, status=Ticket.TicketStatus.ACTIVE)
    assert MembershipRecord.objects.get().ticket == own
    used = person_ticket()

    check_in_service.check_in_ticket(
        Event.objects.get(pk=door_event.pk), used.pk, organization_owner_user, confirm_person=True, force=True
    )
    own.status = Ticket.TicketStatus.CANCELLED
    own.save()

    left = MembershipRecord.objects.exclude(ended_reason=MembershipRecord.EndedReason.REVOKED)
    assert [record.ticket for record in left] == [used]


# --- What the buyer sees ---


def _buyer_view(ticket: Ticket) -> dict[str, t.Any]:
    view = day_member_view.for_buyer(Ticket.objects.full().get(pk=ticket.pk))
    assert view is not None
    return view.model_dump(mode="json")


@pytest.mark.parametrize(
    ("stamp", "email_status"),
    [("emailed_at", "sent"), (None, "queued"), ("email_failed_at", "not_sent")],
)
def test_buyer_sees_the_email_status_of_a_waiting_person(
    person_ticket: Make, stamp: str | None, email_status: str
) -> None:
    ticket = person_ticket(emailed=False)
    if stamp:
        row = row_of(ticket)
        setattr(row, stamp, timezone.now())
        row.save()

    view = _buyer_view(ticket)

    assert (view["state"], view["email_status"]) == ("waiting", email_status)


def test_buyer_sees_that_the_person_deleted_their_data(person_ticket: Make) -> None:
    ticket = person_ticket()
    day_member_service.erase_by_token(day_member_service.make_token(row_of(ticket)))

    view = _buyer_view(ticket)

    assert view == {"state": "deleted", "full_name": None, "email": None, "email_status": None}


def test_buyer_sees_a_cancelled_ticket(person_ticket: Make) -> None:
    ticket = person_ticket(Ticket.TicketStatus.CANCELLED)
    day_member_service.cancel(row_of(ticket))

    view = _buyer_view(ticket)

    assert view == {"state": "cancelled", "full_name": None, "email": None, "email_status": None}


def test_buyer_cannot_tell_a_ban_from_a_check_in_without_membership(
    door_event: Event, person_ticket: Make, organization_owner_user: RevelUser
) -> None:
    banned = person_ticket()
    plain = person_ticket(name="Bo Other", email="bo.other@example.org")
    Blacklist.objects.create(organization=door_event.organization, email=EMAIL)

    check_in_service.check_in_ticket(door_event, banned.pk, organization_owner_user, confirm_person=True)
    check_in_service.check_in_ticket(door_event, plain.pk, organization_owner_user, without_membership=True)

    assert _buyer_view(banned) == _buyer_view(plain)
    assert _buyer_view(banned)["state"] == "checked_in"


# --- A banned person at the door ---


def _refusal(client: Client, event: Event, ticket: Ticket) -> tuple[dict[str, t.Any], str]:
    url = reverse("api:check_in_ticket", kwargs={"event_id": event.pk, "code": str(ticket.pk)})
    response = client.post(url, data=json.dumps({}), content_type="application/json")
    assert response.status_code == 409, response.content
    return response.json(), response.content.decode()


def test_app_token_is_not_told_that_the_person_is_banned(
    app_client_of: AppClient, door_event: Event, person_ticket: Make, organization_owner_user: RevelUser
) -> None:
    ticket = person_ticket()
    Blacklist.objects.create(organization=door_event.organization, email=EMAIL)

    body, raw = _refusal(app_client_of(organization_owner_user, "org:read org:checkin"), door_event, ticket)

    assert body["banned"] is False
    assert NAME not in raw


def test_staff_session_is_told_that_the_person_is_banned(
    organization_owner_client: Client, door_event: Event, person_ticket: Make
) -> None:
    ticket = person_ticket()
    Blacklist.objects.create(organization=door_event.organization, email=EMAIL)

    body, _raw = _refusal(organization_owner_client, door_event, ticket)

    assert body["banned"] is True


def test_page_of_a_cancelled_person_stays_cancelled_when_the_event_opens_again(person_ticket: Make) -> None:
    row = row_of(person_ticket())
    token = day_member_service.make_token(row)
    TicketDayMember.objects.filter(pk=row.pk).update(state=TicketDayMember.State.CANCELLED, code=None)

    page = day_member_page.person_page(token)

    assert page.state == "cancelled"
    assert NAME not in page.model_dump_json()
