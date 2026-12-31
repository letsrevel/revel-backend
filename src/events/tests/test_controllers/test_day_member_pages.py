"""The page behind the link of a day member (#2072)."""

import typing as t
from datetime import timedelta

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from common.models import SiteSettings
from events.models import Event, Organization, Ticket, TicketDayMember, TicketTier
from events.service import day_member_service
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db

NAME = "Zoraide Quaglia"
EMAIL = "zoraide@example.org"
State = TicketDayMember.State


@pytest.fixture
def buyer(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="buyer", email="buyer@example.com", password="pass", email_verified=True
    )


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
    return day_member_service.add_person(held, NAME, EMAIL)


def _pass_url(token: str) -> str:
    return f"{reverse('api:get_day_member_pass')}?token={token}"


def _token(row: TicketDayMember) -> str:
    row.refresh_from_db()
    return day_member_service.make_token(row)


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
    assert "A ticket that you downloaded or added to a wallet stays there." in body["data_notice"]
    assert body["organization_contact_email"] == "org@example.org"
    assert body["tier_name"] == "General" and body["organization_slug"] == "org"
    assert body["event_location"] == "Secret Lane 1"
    assert body["texts"] == []


def test_delete_after_follows_the_later_of_event_end_and_check_in(
    client: Client, row: TicketDayMember, future_event: Event, settings: t.Any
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
    visibility: str,
    shown: bool,
) -> None:
    Event.objects.filter(pk=future_event.pk).update(
        visibility_settings={"address_visibility": visibility}, location_maps_url="https://maps.example/x"
    )

    body = client.get(_pass_url(_token(row))).json()

    assert (body["event_location"] == "Secret Lane 1") is shown
    assert (body["event_location_url"] == "https://maps.example/x") is shown


@pytest.mark.parametrize(
    "visibility,shown",
    [("public", True), ("unlisted", True), ("private", False), ("attendees-only", False)],
)
def test_a_pending_ticket_does_not_show_an_address_for_attendees(
    client: Client, held: Ticket, row: TicketDayMember, future_event: Event, visibility: str, shown: bool
) -> None:
    """Staff can take back a payment after the email with the link. The page stays."""
    Event.objects.filter(pk=future_event.pk).update(
        visibility_settings={"address_visibility": visibility}, location_maps_url="https://maps.example/x"
    )
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.PENDING)

    body = client.get(_pass_url(_token(row))).json()

    assert body["state"] == "waiting" and body["full_name"]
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
    ticket_fields: dict[str, t.Any],
    row_fields: dict[str, t.Any],
    state: str,
) -> None:
    token = _token(row)
    Ticket.objects.filter(pk=held.pk).update(**(ticket_fields or {"status": held.status}))
    if row_fields:
        TicketDayMember.objects.filter(pk=row.pk).update(full_name="", email="", code=None, **row_fields)

    _assert_no_personal_data(client.get(_pass_url(token)).json(), state)


def test_cancelled_event_shows_cancelled(client: Client, row: TicketDayMember, future_event: Event) -> None:
    Event.objects.filter(pk=future_event.pk).update(status=Event.EventStatus.CANCELLED)

    _assert_no_personal_data(client.get(_pass_url(_token(row))).json(), "cancelled")


def test_pending_ticket_with_a_link_shows_waiting(client: Client, held: Ticket, row: TicketDayMember) -> None:
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.PENDING)

    assert client.get(_pass_url(_token(row))).json()["state"] == "waiting"


def test_get_writes_nothing(client: Client, row: TicketDayMember) -> None:
    url = _pass_url(_token(row))
    SiteSettings.get_solo()  # creates the singleton on the first read; production has it

    with CaptureQueriesContext(connection) as queries:
        assert client.get(url).status_code == 200

    writes = [q["sql"] for q in queries.captured_queries if q["sql"].split()[0] in ("INSERT", "UPDATE", "DELETE")]
    assert writes == []


def test_bad_links_and_links_of_a_deleted_ticket_are_404(client: Client, held: Ticket, row: TicketDayMember) -> None:
    gone = _token(row)
    held.delete()

    for token in (gone, "nonsense", ""):
        for method in (client.get, client.delete):
            response = method(_pass_url(token))
            assert response.status_code == 404, (token, response.content)
            assert response.headers["Cache-Control"] == "no-store"


# --- Delete ---


def test_delete_erases_and_can_be_repeated(client: Client, buyer: RevelUser, row: TicketDayMember) -> None:
    url = _pass_url(_token(row))

    first, second = client.delete(url), client.delete(url)

    assert (first.status_code, second.status_code) == (204, 204)
    assert first.headers["Cache-Control"] == "no-store"
    row.refresh_from_db()
    assert (row.full_name, row.email, row.code, row.state) == ("", "", None, State.ERASED)


def test_delete_after_check_in_is_409(client: Client, row: TicketDayMember) -> None:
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
