"""The file downloads of the person of a ticket (#2072)."""

import typing as t
from datetime import timedelta
from unittest import mock

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from accounts.models import RevelUser
from events.models import Event, Ticket, TicketDayMember, TicketTier
from events.service import day_member_files, day_member_service
from wallet.apple.generator import ApplePassGenerator

pytestmark = pytest.mark.django_db

ROUTES = ["api:download_day_member_pdf", "api:download_day_member_apple_pass"]


@pytest.fixture
def party(event: Event) -> Event:
    Event.objects.filter(pk=event.pk).update(
        start=timezone.now() + timedelta(days=2), end=timezone.now() + timedelta(days=3)
    )
    event.refresh_from_db()
    return event


@pytest.fixture
def held(party: Event, event_ticket_tier: TicketTier, member_user: RevelUser) -> Ticket:
    return Ticket.objects.create(
        event=party, user=member_user, tier=event_ticket_tier, status=Ticket.TicketStatus.ACTIVE
    )


@pytest.fixture
def row(held: Ticket) -> TicketDayMember:
    return day_member_service.add_person(held, "Zoraide Quaglia", "zoraide@example.org")


@pytest.fixture
def apple(settings: t.Any) -> t.Iterator[mock.MagicMock]:
    settings.APPLE_WALLET_PASS_TYPE_ID = "pass.com.example.test"
    settings.APPLE_WALLET_TEAM_ID = "TEAM123"
    settings.APPLE_WALLET_CERT_PATH = "/path/cert.pem"
    settings.APPLE_WALLET_KEY_PATH = "/path/key.pem"
    settings.APPLE_WALLET_WWDR_CERT_PATH = "/path/wwdr.pem"
    generator = mock.MagicMock(spec=ApplePassGenerator)
    generator.generate_pass.return_value = b"pkpass-bytes"
    with mock.patch.object(day_member_files, "get_apple_pass_generator", return_value=generator):
        yield generator


@pytest.fixture
def no_apple(settings: t.Any) -> None:
    settings.APPLE_WALLET_PASS_TYPE_ID = ""


def _url(route: str, row: TicketDayMember) -> str:
    return f"{reverse(route)}?token={day_member_service.make_token(row)}"


def _page(client: Client, row: TicketDayMember) -> dict[str, t.Any]:
    return t.cast(dict[str, t.Any], client.get(_url("api:get_day_member_pass", row)).json())


def test_pdf_download(client: Client, row: TicketDayMember) -> None:
    response = client.get(_url("api:download_day_member_pdf", row))

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/pdf"
    assert response.headers["Content-Disposition"] == 'attachment; filename="ticket.pdf"'
    assert response.headers["Cache-Control"] == "no-store"
    assert response.content.startswith(b"%PDF")


def test_apple_download(client: Client, row: TicketDayMember, apple: mock.MagicMock) -> None:
    response = client.get(_url("api:download_day_member_apple_pass", row))

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/vnd.apple.pkpass"
    assert response.headers["Content-Disposition"] == 'attachment; filename="ticket.pkpass"'
    assert response.headers["Cache-Control"] == "no-store"
    assert response.content == b"pkpass-bytes"
    assert apple.generate_pass.call_args.args[1].serial == str(row.pk)


def test_apple_not_set_up(client: Client, row: TicketDayMember, no_apple: None) -> None:
    response = client.get(_url("api:download_day_member_apple_pass", row))

    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"
    page = _page(client, row)
    assert page["apple_wallet_url"] is None and page["pdf_url"] is not None


@freeze_time("2027-01-01 12:00:00")
def test_page_links(client: Client, row: TicketDayMember, apple: mock.MagicMock, settings: t.Any) -> None:
    with mock.patch.object(day_member_files, "google_wallet_service") as google:
        settings.GOOGLE_WALLET_ISSUER_ID, settings.GOOGLE_WALLET_SERVICE_ACCOUNT_KEY_PATH = "1", "/sa.json"
        google.ticket_save_url.return_value = "https://pay.google.com/gp/v/save/x"
        page = _page(client, row)

    base = settings.BASE_URL.rstrip("/")
    assert page["pdf_url"] == base + _url("api:download_day_member_pdf", row)
    assert page["apple_wallet_url"] == base + _url("api:download_day_member_apple_pass", row)
    assert page["google_wallet_url"] == "https://pay.google.com/gp/v/save/x"
    assert google.ticket_save_url.call_args.args[1].serial == str(row.pk)


def test_pending_ticket_has_files(client: Client, held: Ticket, row: TicketDayMember) -> None:
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.PENDING)

    assert client.get(_url("api:download_day_member_pdf", row)).status_code == 200
    assert _page(client, row)["pdf_url"] is not None


@pytest.mark.parametrize("cause", ["deleted", "cancelled_ticket", "cancelled_event", "checked_in", "confirmed"])
def test_no_files_any_more(
    client: Client, held: Ticket, row: TicketDayMember, apple: mock.MagicMock, cause: str
) -> None:
    urls = [_url(route, row) for route in ROUTES]
    page_url = _url("api:get_day_member_pass", row)
    if cause == "deleted":
        day_member_service.erase(row, TicketDayMember.ErasedReason.PERSON)
    elif cause == "cancelled_ticket":
        Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.CANCELLED)
    elif cause == "cancelled_event":
        Event.objects.filter(pk=held.event_id).update(status=Event.EventStatus.CANCELLED)
    elif cause == "checked_in":
        Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.CHECKED_IN)
    else:
        day_member_service.confirm(row)

    for url in urls:
        response = client.get(url)
        assert response.status_code == 404, (url, response.content)
        assert response.headers["Cache-Control"] == "no-store"
    page = client.get(page_url).json()
    assert [page[key] for key in ("pdf_url", "apple_wallet_url", "google_wallet_url")] == [None, None, None]
    apple.generate_pass.assert_not_called()


@pytest.mark.parametrize("ended,status", [(timedelta(days=6), 200), (timedelta(days=8), 410)])
def test_link_lives_one_week_after_the_event(
    client: Client, party: Event, row: TicketDayMember, apple: mock.MagicMock, ended: timedelta, status: int
) -> None:
    end = timezone.now() - ended
    Event.objects.filter(pk=party.pk).update(start=end - timedelta(hours=1), end=end)

    for route in ROUTES:
        response = client.get(_url(route, row))
        assert response.status_code == status, response.content
        assert response.headers["Cache-Control"] == "no-store"
    assert (_page(client, row)["pdf_url"] is None) is (status == 410)


@pytest.mark.parametrize("route", ROUTES)
def test_bad_token(client: Client, route: str) -> None:
    assert client.get(f"{reverse(route)}?token=nonsense").status_code == 404
