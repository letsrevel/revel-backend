"""The pages behind the day member links, and the change of person (#2072)."""

import json
import types
import typing as t
from datetime import timedelta
from unittest import mock
from uuid import uuid4

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import GlobalBan, RevelUser
from common.models import SiteSettings
from events.models import Blacklist, Event, Organization, Ticket, TicketDayMember, TicketTier
from events.service import day_member_buyer_token, day_member_email, day_member_service
from oauth.models import OAuthApplication
from oauth.scopes import SCOPES
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)
from oauth.tests.test_auth_class import make_access_token

pytestmark = pytest.mark.django_db

NAME = "Zoraide Quaglia"
EMAIL = "zoraide@example.org"
State = TicketDayMember.State


@pytest.fixture
def emails() -> t.Iterator[types.SimpleNamespace]:
    """The queue functions are mocked: these tests cover what calls them."""
    with (
        mock.patch.object(day_member_email, "queue_for_tickets") as queue,
        mock.patch.object(day_member_email, "queue_guest_buyer_link") as buyer_link,
    ):
        yield types.SimpleNamespace(queue=queue, buyer_link=buyer_link)


@pytest.fixture
def buyer(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="buyer", email="buyer@example.com", password="pass", email_verified=True
    )


@pytest.fixture
def buyer_client(buyer: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(buyer).access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def future_event(event: Event) -> Event:
    Event.objects.filter(pk=event.pk).update(
        start=timezone.now() + timedelta(days=2), end=timezone.now() + timedelta(days=3), address="Secret Lane 1"
    )
    event.refresh_from_db()
    return event


def _ticket(event: Event, user: RevelUser, tier: TicketTier, **kwargs: t.Any) -> Ticket:
    kwargs.setdefault("status", Ticket.TicketStatus.ACTIVE)
    return Ticket.objects.create(event=event, user=user, tier=tier, **kwargs)


@pytest.fixture
def held(future_event: Event, buyer: RevelUser, event_ticket_tier: TicketTier) -> Ticket:
    return _ticket(future_event, buyer, event_ticket_tier)


@pytest.fixture
def row(held: Ticket) -> TicketDayMember:
    return day_member_service.set_person(held, NAME, EMAIL)[0]


def _pass_url(token: str) -> str:
    return f"{reverse('api:get_day_member_pass')}?token={token}"


def _token(row: TicketDayMember) -> str:
    row.refresh_from_db()
    return day_member_service.make_token(row)


def _put(client: Client, url: str, full_name: str = "Nuova Persona", email: str = "nuova@example.org") -> t.Any:
    body = json.dumps({"full_name": full_name, "email": email})
    return client.put(url, data=body, content_type="application/json")


def _owner_url(ticket: Ticket) -> str:
    return reverse("api:dashboard_set_ticket_day_member", kwargs={"ticket_id": ticket.pk})


def _link_url(ticket: Ticket, token: str) -> str:
    return f"{reverse('api:set_day_member_by_token', kwargs={'ticket_id': ticket.pk})}?token={token}"


# --- The person's page ---


def test_waiting_page(client: Client, row: TicketDayMember, future_event: Event) -> None:
    Organization.objects.filter(pk=future_event.organization_id).update(
        contact_email="org@example.org", contact_email_verified=True
    )

    response = client.get(_pass_url(_token(row)))

    assert response.status_code == 200, response.content
    body = response.json()
    assert response.headers["Cache-Control"] == "no-store"
    assert body["state"] == "waiting"
    assert (body["full_name"], body["email"], body["code"]) == (NAME, EMAIL, f"guest:{row.code}")
    assert "**" in body["data_notice"] and "org@example.org" in body["data_notice"]
    assert body["organization_contact_email"] == "org@example.org"
    assert body["tier_name"] == "General" and body["organization_slug"] == "org"
    assert body["event_location"] == "Secret Lane 1"
    assert body["texts"] == []


def test_delete_after_follows_the_later_of_event_end_and_check_in(
    client: Client, row: TicketDayMember, future_event: Event, emails: types.SimpleNamespace, settings: t.Any
) -> None:
    closes = future_event.end + timedelta(hours=5)
    Event.objects.filter(pk=future_event.pk).update(check_in_ends_at=closes)

    body = client.get(_pass_url(_token(row))).json()

    expected = closes + timedelta(hours=settings.DAY_MEMBER_RETENTION_HOURS)
    assert timezone.datetime.fromisoformat(body["delete_after"]) == expected.replace(  # type: ignore[attr-defined]
        microsecond=expected.microsecond // 1000 * 1000
    )


@pytest.mark.parametrize(
    "visibility,shown",
    [
        ("public", True),
        ("unlisted", True),
        ("private", True),
        ("attendees-only", True),
        ("members-only", False),
        ("staff-only", False),
    ],
)
def test_address_rule(
    client: Client,
    row: TicketDayMember,
    future_event: Event,
    emails: types.SimpleNamespace,
    visibility: str,
    shown: bool,
) -> None:
    Event.objects.filter(pk=future_event.pk).update(
        visibility_settings={"address_visibility": visibility}, location_maps_url="https://maps.example/x"
    )

    body = client.get(_pass_url(_token(row))).json()

    assert (body["event_location"] == "Secret Lane 1") is shown
    assert (body["event_location_url"] == "https://maps.example/x") is shown


def _assert_no_personal_data(body: dict[str, t.Any], state: str) -> None:
    assert body["state"] == state
    for field in ("full_name", "email", "code", "data_notice", "organization_contact_email", "delete_after"):
        assert body[field] is None, field
    assert body["event_location"] is None and body["texts"] == []


@pytest.mark.parametrize(
    "ticket_fields,row_fields,state",
    [
        ({"status": Ticket.TicketStatus.CANCELLED}, {}, "cancelled"),
        ({"status": Ticket.TicketStatus.CANCELLED}, {"state": State.ERASED}, "cancelled"),
        ({}, {"state": State.ERASED, "erased_reason": "cancelled"}, "cancelled"),
        ({}, {"state": State.ERASED, "erased_reason": "person"}, "deleted"),
        ({}, {"state": State.CONFIRMED}, "confirmed"),
    ],
)
def test_other_states_show_no_personal_data(
    client: Client,
    held: Ticket,
    row: TicketDayMember,
    emails: types.SimpleNamespace,
    ticket_fields: dict[str, t.Any],
    row_fields: dict[str, t.Any],
    state: str,
) -> None:
    token = _token(row)
    Ticket.objects.filter(pk=held.pk).update(**(ticket_fields or {"status": held.status}))
    if row_fields:
        TicketDayMember.objects.filter(pk=row.pk).update(full_name="", email="", code=None, **row_fields)

    _assert_no_personal_data(client.get(_pass_url(token)).json(), state)


def test_cancelled_event_shows_cancelled(
    client: Client, row: TicketDayMember, future_event: Event, emails: types.SimpleNamespace
) -> None:
    Event.objects.filter(pk=future_event.pk).update(status=Event.EventStatus.CANCELLED)

    _assert_no_personal_data(client.get(_pass_url(_token(row))).json(), "cancelled")


def test_pending_ticket_with_a_link_shows_waiting(
    client: Client, held: Ticket, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.PENDING)

    assert client.get(_pass_url(_token(row))).json()["state"] == "waiting"


def test_get_writes_nothing(client: Client, row: TicketDayMember, emails: types.SimpleNamespace) -> None:
    url = _pass_url(_token(row))
    SiteSettings.get_solo()  # creates the singleton on the first read; production has it

    with CaptureQueriesContext(connection) as queries:
        assert client.get(url).status_code == 200

    writes = [q["sql"] for q in queries.captured_queries if q["sql"].split()[0] in ("INSERT", "UPDATE", "DELETE")]
    assert writes == []


def test_bad_and_old_links_are_404(client: Client, held: Ticket, row: TicketDayMember) -> None:
    old = _token(row)
    day_member_service.set_person(held, "Other Person", "other@example.org")

    for token in (old, "nonsense", ""):
        for method in (client.get, client.delete):
            response = method(_pass_url(token))
            assert response.status_code == 404, (token, response.content)
            assert response.headers["Cache-Control"] == "no-store"
    row.refresh_from_db()
    assert row.full_name == "Other Person"


# --- Delete ---


def test_delete_erases_once_and_tells_a_guest_buyer_once(
    client: Client, buyer: RevelUser, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    RevelUser.objects.filter(pk=buyer.pk).update(guest=True)
    url = _pass_url(_token(row))

    first, second = client.delete(url), client.delete(url)

    assert (first.status_code, second.status_code) == (204, 204)
    assert first.headers["Cache-Control"] == "no-store"
    row.refresh_from_db()
    assert (row.full_name, row.email, row.code, row.state) == ("", "", None, State.ERASED)
    emails.buyer_link.assert_called_once()
    assert emails.buyer_link.call_args.args[0].pk == row.pk


def test_delete_by_the_person_of_a_full_account_buyer_sends_no_link(
    client: Client, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    assert client.delete(_pass_url(_token(row))).status_code == 204

    emails.buyer_link.assert_not_called()


def test_delete_on_a_cancelled_ticket_is_204_without_email(
    client: Client, buyer: RevelUser, held: Ticket, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    RevelUser.objects.filter(pk=buyer.pk).update(guest=True)
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.CANCELLED)

    assert client.delete(_pass_url(_token(row))).status_code == 204

    emails.buyer_link.assert_not_called()


def test_delete_after_check_in_is_409(client: Client, row: TicketDayMember, emails: types.SimpleNamespace) -> None:
    token = _token(row)
    TicketDayMember.objects.filter(pk=row.pk).update(state=State.CONFIRMED, full_name="", email="", code=None)

    response = client.delete(_pass_url(token))

    assert response.status_code == 409
    assert response.json()["code"] == "day_member_confirmed"
    assert response.headers["Cache-Control"] == "no-store"


def test_read_throttle_is_by_ip(client: Client, settings: t.Any) -> None:
    settings.DISABLE_THROTTLING = False
    url = _pass_url("x")

    statuses = [client.get(url).status_code for _ in range(60)]
    refused = client.get(url)

    assert set(statuses) == {404} and refused.status_code == 429
    assert refused.headers["Cache-Control"] == "no-store"


# --- Change of person: the dashboard ---


def test_owner_changes_the_person(
    buyer_client: Client, held: Ticket, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    response = _put(buyer_client, _owner_url(held), "  New   Person ", "New@Example.ORG")

    assert response.status_code == 200, response.content
    day_member = response.json()["day_member"]
    assert (day_member["full_name"], day_member["email"]) == ("New Person", "new@example.org")
    assert (day_member["state"], day_member["changes_left"]) == ("waiting", 2)
    emails.queue.assert_called_once()
    assert [ticket.pk for ticket in emails.queue.call_args.args[0]] == [held.pk]


def test_same_person_changes_nothing_and_sends_nothing(
    buyer_client: Client, held: Ticket, row: TicketDayMember, emails: types.SimpleNamespace, settings: t.Any
) -> None:
    settings.DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY = 0  # a no-op must not hit a limit

    response = _put(buyer_client, _owner_url(held), NAME, EMAIL.upper())

    assert response.status_code == 200, response.content
    assert response.json()["day_member"]["changes_left"] == 3
    emails.queue.assert_not_called()


def test_pending_ticket_changes_without_email(
    buyer_client: Client, held: Ticket, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.PENDING)

    assert _put(buyer_client, _owner_url(held)).status_code == 200

    emails.queue.assert_not_called()


@pytest.mark.parametrize(
    "status,code,http",
    [
        (Ticket.TicketStatus.CHECKED_IN, "day_member_confirmed", 409),
        (Ticket.TicketStatus.CANCELLED, "day_member_not_allowed", 400),
    ],
)
def test_change_refused_by_ticket_status(
    buyer_client: Client,
    held: Ticket,
    row: TicketDayMember,
    emails: types.SimpleNamespace,
    status: str,
    code: str,
    http: int,
) -> None:
    Ticket.objects.filter(pk=held.pk).update(status=status)

    response = _put(buyer_client, _owner_url(held))

    assert (response.status_code, response.json()["code"]) == (http, code)
    row.refresh_from_db()
    assert row.full_name == NAME


def test_change_refused_after_the_event(
    buyer_client: Client, held: Ticket, row: TicketDayMember, future_event: Event, emails: types.SimpleNamespace
) -> None:
    Event.objects.filter(pk=future_event.pk).update(
        start=timezone.now() - timedelta(days=2), end=timezone.now() - timedelta(days=1)
    )

    assert _put(buyer_client, _owner_url(held)).json()["code"] == "day_member_not_allowed"


def test_own_ticket_without_a_person_is_refused(
    buyer_client: Client, held: Ticket, emails: types.SimpleNamespace
) -> None:
    response = _put(buyer_client, _owner_url(held))

    assert (response.status_code, response.json()["code"]) == (400, "day_member_not_allowed")
    assert not TicketDayMember.objects.exists()


def test_rule_errors_have_codes(
    buyer_client: Client, held: Ticket, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    response = _put(buyer_client, _owner_url(held), email="buyer@example.com")

    assert response.status_code == 400
    assert response.json() == {
        "detail": mock.ANY,
        "code": "day_member_is_buyer",
        "tier_id": None,
        "index": None,
    }


def test_no_changes_left_is_429(
    buyer_client: Client, held: Ticket, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    TicketDayMember.objects.filter(pk=row.pk).update(changes=3)

    response = _put(buyer_client, _owner_url(held))

    assert (response.status_code, response.json()["code"]) == (429, "day_member_limit")


@pytest.mark.parametrize("name", ["x.com", "R2D2", " "])
def test_bad_name_is_422(buyer_client: Client, held: Ticket, row: TicketDayMember, name: str) -> None:
    assert _put(buyer_client, _owner_url(held), full_name=name).status_code == 422


def test_other_users_ticket_is_404(
    nonmember_client: Client, held: Ticket, row: TicketDayMember, emails: types.SimpleNamespace
) -> None:
    assert _put(nonmember_client, _owner_url(held)).status_code == 404
    row.refresh_from_db()
    assert row.full_name == NAME
    assert _put(Client(), _owner_url(held)).status_code == 401


def test_app_token_is_refused(
    held: Ticket,
    row: TicketDayMember,
    buyer: RevelUser,
    oauth_app: OAuthApplication,  # noqa: F811
) -> None:
    client = Client(HTTP_AUTHORIZATION=f"Bearer {make_access_token(buyer, oauth_app, ' '.join(sorted(SCOPES)))}")

    assert _put(client, _owner_url(held)).status_code == 401
    row.refresh_from_db()
    assert row.full_name == NAME


def test_the_answer_shows_no_account_and_no_ban(
    buyer_client: Client,
    held: Ticket,
    row: TicketDayMember,
    emails: types.SimpleNamespace,
    django_user_model: type[RevelUser],
    organization_owner_user: RevelUser,
) -> None:
    django_user_model.objects.create_user(username="acc", email="account@example.org", password="p")
    Blacklist.objects.create(
        organization=held.event.organization, email="banned@example.org", created_by=organization_owner_user
    )
    GlobalBan.objects.create(ban_type=GlobalBan.BanType.EMAIL, value="banned@example.org")
    bodies = []
    for address in ("unknown@example.org", "account@example.org", "banned@example.org"):
        TicketDayMember.objects.filter(pk=row.pk).update(changes=0)
        response = _put(buyer_client, _owner_url(held), email=address)
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["day_member"].pop("email") == address
        bodies.append(body)

    assert bodies[0] == bodies[1] == bodies[2]


# --- Change of person and list: the buyer link ---


def test_buyer_page_lists_only_tickets_with_a_person(
    client: Client,
    held: Ticket,
    row: TicketDayMember,
    buyer: RevelUser,
    future_event: Event,
    event_ticket_tier: TicketTier,
    nonmember_user: RevelUser,
) -> None:
    cancelled = _ticket(future_event, buyer, event_ticket_tier)
    day_member_service.set_person(cancelled, "Gone Person", "gone@example.org")
    Ticket.objects.filter(pk=cancelled.pk).update(status=Ticket.TicketStatus.CANCELLED)
    _ticket(future_event, buyer, event_ticket_tier)  # the buyer's own
    other = _ticket(future_event, nonmember_user, event_ticket_tier)
    day_member_service.set_person(other, "Not Yours", "ny@example.org")
    token = day_member_buyer_token.make_buyer_token(buyer.pk, future_event.pk)

    response = client.get(f"{reverse('api:get_day_member_tickets')}?token={token}")

    assert response.status_code == 200, response.content
    assert response.headers["Cache-Control"] == "no-store"
    tickets = response.json()["tickets"]
    assert [(x["ticket_id"], x["day_member"]["state"]) for x in tickets] == [
        (str(held.pk), "waiting"),
        (str(cancelled.pk), "cancelled"),
    ]


def test_buyer_page_query_count_does_not_grow(
    client: Client,
    row: TicketDayMember,
    buyer: RevelUser,
    future_event: Event,
    event_ticket_tier: TicketTier,
) -> None:
    token = day_member_buyer_token.make_buyer_token(buyer.pk, future_event.pk)
    url = f"{reverse('api:get_day_member_tickets')}?token={token}"
    with CaptureQueriesContext(connection) as one:
        client.get(url)
    for i in range(9):
        ticket = _ticket(future_event, buyer, event_ticket_tier)
        day_member_service.set_person(ticket, "Some Person", f"p{i}@example.org")

    with CaptureQueriesContext(connection) as ten:
        response = client.get(url)

    assert len(response.json()["tickets"]) == 10
    assert len(ten.captured_queries) == len(one.captured_queries)


def test_link_changes_the_person(
    client: Client,
    held: Ticket,
    row: TicketDayMember,
    buyer: RevelUser,
    future_event: Event,
    emails: types.SimpleNamespace,
) -> None:
    token = day_member_buyer_token.make_buyer_token(buyer.pk, future_event.pk)

    response = _put(client, _link_url(held, token))

    assert response.status_code == 200, response.content
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["ticket_id"] == str(held.pk)
    assert response.json()["day_member"]["full_name"] == "Nuova Persona"
    emails.queue.assert_called_once()


def test_link_is_bound_to_its_buyer_and_event(
    client: Client,
    held: Ticket,
    row: TicketDayMember,
    buyer: RevelUser,
    future_event: Event,
    nonmember_user: RevelUser,
    emails: types.SimpleNamespace,
) -> None:
    make = day_member_buyer_token.make_buyer_token

    for token in (make(buyer.pk, uuid4()), make(nonmember_user.pk, future_event.pk), "bad"):
        response = _put(client, _link_url(held, token))
        assert response.status_code == 404, (token, response.content)
        assert response.headers["Cache-Control"] == "no-store"
    assert client.get(f"{reverse('api:get_day_member_tickets')}?token=bad").status_code == 404
    row.refresh_from_db()
    assert row.full_name == NAME
    emails.queue.assert_not_called()


# --- With the real queue functions ---


def test_new_person_of_an_active_ticket_gets_the_email(
    buyer_client: Client, held: Ticket, row: TicketDayMember, django_capture_on_commit_callbacks: t.Any
) -> None:
    with (
        mock.patch("events.tasks.day_members.send_day_member_email.delay") as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert _put(buyer_client, _owner_url(held)).status_code == 200

    row.refresh_from_db()
    delay.assert_called_once_with(str(row.pk), row.generation)


def test_deletion_queues_the_link_of_a_guest_buyer(
    client: Client, buyer: RevelUser, row: TicketDayMember, django_capture_on_commit_callbacks: t.Any
) -> None:
    RevelUser.objects.filter(pk=buyer.pk).update(guest=True)
    url = _pass_url(_token(row))

    with (
        mock.patch("events.tasks.day_members.send_day_member_buyer_link.delay") as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        client.delete(url)
        client.delete(url)

    delay.assert_called_once_with(str(buyer.pk), str(row.ticket.event_id), True)
