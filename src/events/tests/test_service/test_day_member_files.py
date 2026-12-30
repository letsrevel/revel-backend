"""The ticket files of the person of a ticket (#2072): what they show, and that nothing is kept."""

import io
import json
import re
import typing as t
import zipfile
from contextlib import AbstractContextManager
from datetime import timedelta
from pathlib import Path
from unittest import mock

import jwt
import pytest
import structlog
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core import mail
from django.template.loader import render_to_string
from django.utils import timezone

from accounts.models import RevelUser
from common.models import EmailLog, SiteSettings
from events.models import Event, Ticket, TicketDayMember, TicketTier
from events.service import day_member_email, day_member_files, day_member_service, ticket_file_service
from events.tasks import send_day_member_email
from events.utils import create_ticket_pdf
from events.utils.pass_identity import person_sees_address
from wallet.apple.generator import ApplePassGenerator
from wallet.apple.signer import ApplePassSigner
from wallet.google.builder import build_ticket_payload

pytestmark = pytest.mark.django_db

NAME = "Zoraide Quaglia"
EMAIL = "zoraide.quaglia@example.org"

Capture = t.Callable[..., AbstractContextManager[list[t.Any]]]


@pytest.fixture(autouse=True)
def site() -> SiteSettings:
    site = SiteSettings.get_solo()
    site.live_emails = True
    site.frontend_base_url = "https://revel.example.test"
    site.save()
    return site


@pytest.fixture
def buyer(member_user: RevelUser) -> RevelUser:
    member_user.first_name, member_user.last_name = "Bruno", "Baker"
    member_user.save()
    return member_user


@pytest.fixture
def party(event: Event) -> Event:
    Event.objects.filter(pk=event.pk).update(
        start=timezone.now() + timedelta(days=2),
        end=timezone.now() + timedelta(days=3),
        address="Teststrasse 1",
    )
    event.refresh_from_db()
    return event


@pytest.fixture
def held(party: Event, event_ticket_tier: TicketTier, buyer: RevelUser) -> Ticket:
    return Ticket.objects.create(event=party, user=buyer, tier=event_ticket_tier, status=Ticket.TicketStatus.ACTIVE)


@pytest.fixture
def row(held: Ticket) -> TicketDayMember:
    return day_member_service.add_person(held, NAME, EMAIL)


@pytest.fixture
def apple(settings: t.Any) -> t.Iterator[None]:
    """Apple Wallet set up, with a signer that signs nothing."""
    settings.APPLE_WALLET_PASS_TYPE_ID = "pass.com.example.test"
    settings.APPLE_WALLET_TEAM_ID = "TEAM123"
    settings.APPLE_WALLET_CERT_PATH = "/path/cert.pem"
    settings.APPLE_WALLET_KEY_PATH = "/path/key.pem"
    settings.APPLE_WALLET_WWDR_CERT_PATH = "/path/wwdr.pem"
    signer = mock.MagicMock(spec=ApplePassSigner)
    signer.create_manifest.side_effect = lambda files: json.dumps(sorted(files)).encode()
    signer.sign_manifest.return_value = b"signature"
    generator = ApplePassGenerator(signer=signer)
    with (
        mock.patch.object(day_member_files, "get_apple_pass_generator", return_value=generator),
        mock.patch.object(ticket_file_service, "get_apple_pass_generator", return_value=generator),
    ):
        yield


@pytest.fixture
def google(settings: t.Any, tmp_path: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    path = tmp_path / "sa.json"
    path.write_text(json.dumps({"client_email": "w@example.test", "private_key": key.decode()}))
    settings.GOOGLE_WALLET_ISSUER_ID = "3388"
    settings.GOOGLE_WALLET_SERVICE_ACCOUNT_KEY_PATH = str(path)


def _ticket(ticket_id: t.Any) -> Ticket:
    return Ticket.objects.full().get(pk=ticket_id)


def _pkpass(content: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _jwt_payload(url: str) -> dict[str, t.Any]:
    claims = jwt.decode(url.rsplit("/", 1)[1], options={"verify_signature": False})
    return t.cast(dict[str, t.Any], claims["payload"])


class _Rendered(t.NamedTuple):
    qr: list[str]
    html: list[str]


def _pdf_spy(make: t.Callable[[], bytes]) -> tuple[bytes, _Rendered]:
    """Make a PDF and record the QR content and the HTML without its embedded images and fonts."""
    import events.utils as utils

    seen = _Rendered([], [])
    qr = utils._qr_code_base64

    def spy_render(*args: t.Any, **kwargs: t.Any) -> str:
        html = render_to_string(*args, **kwargs)
        seen.html.append(re.sub(r"data:[^\"')]+", "", html))
        return html

    def spy_qr(payload: str) -> str:
        seen.qr.append(payload)
        return qr(payload)

    with mock.patch.object(utils, "render_to_string", spy_render), mock.patch.object(utils, "_qr_code_base64", spy_qr):
        return make(), seen


def _ticket_id_forms(ticket: Ticket) -> list[str]:
    return [str(ticket.id), ticket.id.hex, str(ticket.id)[:8]]


def _assert_none_of(values: list[str], text: str) -> None:
    for value in values:
        assert value.casefold() not in text.casefold(), value


def test_person_pdf(row: TicketDayMember, held: Ticket, buyer: RevelUser) -> None:
    content, seen = _pdf_spy(lambda: day_member_files.pdf(row))

    assert content.startswith(b"%PDF")
    assert seen.qr == [f"guest:{row.code}"]
    (html,) = seen.html
    assert NAME in html and str(row.pk) in html and str(row.pk)[:8].upper() in html
    assert "Teststrasse 1" in html and "Purchased by" not in html
    _assert_none_of([*_ticket_id_forms(held), "Bruno", "Baker", buyer.email, buyer.username], html)


def test_person_apple_pass(row: TicketDayMember, held: Ticket, buyer: RevelUser, apple: None) -> None:
    content = day_member_files.apple_pass(row)

    assert content is not None
    files = _pkpass(content)
    data = json.loads(files["pass.json"])
    assert data["serialNumber"] == str(row.pk)
    assert [code["message"] for code in data["barcodes"]] == [f"guest:{row.code}"]
    back = {field["key"]: field["value"] for field in data["eventTicket"]["backFields"]}
    assert (back["ticket_id"], back["guest_name"], back["full_address"]) == (str(row.pk), NAME, "Teststrasse 1")
    dumped = " ".join(content.decode("latin-1") for content in files.values())
    _assert_none_of([*_ticket_id_forms(held), "Bruno", "Baker", buyer.email, buyer.username], dumped)


def test_person_google_link(row: TicketDayMember, held: Ticket, buyer: RevelUser, google: None) -> None:
    url = day_member_files.google_url(row)

    assert url is not None
    payload = _jwt_payload(url)
    (obj,) = payload["eventTicketObjects"]
    assert obj["barcode"] == {"type": "QR_CODE", "value": f"guest:{row.code}"}
    assert obj["ticketHolderName"] == NAME and str(row.pk) in obj["id"]
    own = build_ticket_payload(_ticket(held.pk))["eventTicketObjects"][0]
    assert own["id"] != obj["id"]
    _assert_none_of([*_ticket_id_forms(held), "Bruno", "Baker", buyer.email, buyer.username], json.dumps(payload))


@pytest.mark.parametrize(
    "visibility,status,shown",
    [
        ("private", "active", True),
        ("attendees-only", "active", True),
        ("members-only", "active", False),
        ("staff-only", "active", False),
        ("public", "pending", True),
        ("private", "pending", False),
        ("attendees-only", "pending", False),
    ],
)
def test_address_follows_the_page_rule(
    row: TicketDayMember, party: Event, apple: None, google: None, visibility: str, status: str, shown: bool
) -> None:
    """The buyer holds the ticket and can see more than the person: the person's rule counts."""
    Ticket.objects.filter(pk=row.ticket_id).update(status=status)
    row = TicketDayMember.objects.get(pk=row.pk)
    Event.objects.filter(pk=party.pk).update(visibility_settings={"address_visibility": visibility})
    party.organization.owner = row.ticket.user  # the buyer sees every address
    party.organization.save()

    _content, seen = _pdf_spy(lambda: day_member_files.pdf(row))
    pkpass = day_member_files.apple_pass(row)
    url = day_member_files.google_url(row)

    assert pkpass is not None and url is not None
    assert ("Teststrasse" in seen.html[0]) is shown
    assert ("Teststrasse" in _pkpass(pkpass)["pass.json"].decode()) is shown
    assert ("Teststrasse" in json.dumps(_jwt_payload(url))) is shown


def test_buyer_files_stay_and_nothing_is_cached(row: TicketDayMember, held: Ticket, apple: None) -> None:
    day_member_files.pdf(row)
    day_member_files.apple_pass(row)
    ticket = _ticket(held.pk)
    assert not ticket.pdf_file and not ticket.pkpass_file and not ticket.file_content_hash

    # The buyer's own files, cached: they keep the ticket id, and the person does not get them.
    _content, seen = _pdf_spy(lambda: ticket_file_service.get_or_generate_pdf(ticket))
    own_pkpass = ticket_file_service.get_or_generate_pkpass(ticket)
    assert seen.qr == [str(held.pk)]
    own_pass_json = _pkpass(own_pkpass)["pass.json"].decode()
    for text in (seen.html[0], own_pass_json):
        assert str(held.pk) in text
        _assert_none_of([NAME, "guest:", str(row.pk)], text)
    ticket = _ticket(held.pk)
    cached = (ticket.pdf_file.name, ticket.pkpass_file.name, ticket.file_content_hash)

    _content, seen = _pdf_spy(lambda: day_member_files.pdf(row))
    pkpass = day_member_files.apple_pass(row)

    assert seen.qr == [f"guest:{row.code}"] and pkpass != own_pkpass
    ticket = _ticket(held.pk)
    assert (ticket.pdf_file.name, ticket.pkpass_file.name, ticket.file_content_hash) == cached
    _content, seen = _pdf_spy(lambda: create_ticket_pdf(ticket))
    assert seen.qr == [str(held.pk)]


def _send(capture: Capture, ticket: Ticket) -> mail.EmailMultiAlternatives:
    mail.outbox.clear()
    with capture(execute=True):
        day_member_email.queue_for_tickets([ticket])
    assert len(mail.outbox) == 1
    return t.cast(mail.EmailMultiAlternatives, mail.outbox[0])


def test_email_attaches_the_files_and_shows_the_badges(
    row: TicketDayMember,
    held: Ticket,
    buyer: RevelUser,
    apple: None,
    google: None,
    django_capture_on_commit_callbacks: Capture,
) -> None:
    with structlog.testing.capture_logs() as logs:
        message = _send(django_capture_on_commit_callbacks, held)

    attachments = {name: (content, mimetype) for name, content, mimetype in message.attachments}
    assert [(name, kind) for name, (_, kind) in attachments.items()] == [
        ("ticket.pdf", "application/pdf"),
        ("ticket.pkpass", "application/vnd.apple.pkpass"),
    ]
    assert attachments["ticket.pdf"][0].startswith(b"%PDF")
    assert json.loads(_pkpass(attachments["ticket.pkpass"][0])["pass.json"])["serialNumber"] == str(row.pk)

    # The token holds the time of the signature, so the link is read from the email, not made again.
    (apple_url,) = re.findall(r"Add to Apple Wallet: (\S+)", str(message.body))
    assert "/day-member-pass/wallet/apple?token=" in apple_url
    html = str(message.alternatives[0][0])
    assert f'href="{apple_url}"' in html
    assert "/images/wallet/apple/en.png" in html and "/images/wallet/google/en.png" in html
    google_links = re.findall(r"https://pay\.google\.com/gp/v/save/[\w.-]+", str(message.body))
    assert len(google_links) == 1 and "https://pay.google.com/gp/v/save/" in html
    for part in (message.body, html):
        assert "A ticket that you downloaded or added to a wallet stays there." in part
        _assert_none_of([*_ticket_id_forms(held), buyer.email], str(part))
    _assert_none_of([*_ticket_id_forms(held), buyer.email], json.dumps(_jwt_payload(google_links[0])))

    assert not EmailLog.objects.exists()
    _assert_none_of([NAME, EMAIL, "zoraide"], repr(logs))
    ticket = _ticket(held.pk)
    assert not ticket.pdf_file and not ticket.pkpass_file and not ticket.file_content_hash


def test_email_without_wallets(
    row: TicketDayMember, held: Ticket, settings: t.Any, django_capture_on_commit_callbacks: Capture
) -> None:
    settings.APPLE_WALLET_PASS_TYPE_ID = settings.GOOGLE_WALLET_ISSUER_ID = ""

    message = _send(django_capture_on_commit_callbacks, held)

    assert [name for name, _, _ in message.attachments] == ["ticket.pdf"]
    html = str(message.alternatives[0][0])
    assert "/images/wallet/" not in html and "Wallet:" not in message.body


@pytest.mark.parametrize(
    "broken,left",
    [("create_ticket_pdf", ["ticket.pkpass"]), ("get_apple_pass_generator", ["ticket.pdf"])],
)
def test_a_file_that_fails_is_left_out(
    row: TicketDayMember,
    held: Ticket,
    apple: None,
    broken: str,
    left: list[str],
    django_capture_on_commit_callbacks: Capture,
) -> None:
    with (
        mock.patch.object(day_member_files, broken, side_effect=ValueError(f"bad {NAME}")),
        structlog.testing.capture_logs() as logs,
    ):
        message = _send(django_capture_on_commit_callbacks, held)

    assert [name for name, _, _ in message.attachments] == left
    (failure,) = [log for log in logs if log["event"] == "day_member_file_failed"]
    assert failure["row_id"] == str(row.pk)
    _assert_none_of([NAME, "zoraide"], repr(logs))
    row.refresh_from_db()
    assert row.emailed_at is not None


def test_the_task_gets_the_row_id_only_and_its_queries_do_not_grow(
    row: TicketDayMember,
    held: Ticket,
    party: Event,
    buyer: RevelUser,
    apple: None,
    google: None,
    django_capture_on_commit_callbacks: Capture,
    django_assert_num_queries: t.Any,
    django_assert_max_num_queries: t.Any,
) -> None:
    with mock.patch.object(send_day_member_email, "delay") as delay:
        with django_capture_on_commit_callbacks(execute=True):
            day_member_email.queue_for_tickets([held])
    delay.assert_called_once_with(str(row.pk))

    with django_assert_max_num_queries(60) as first:
        send_day_member_email.delay(str(row.pk))
    for number in range(5):
        ticket = Ticket.objects.create(event=party, user=buyer, tier=held.tier, status=Ticket.TicketStatus.ACTIVE)
        other = day_member_service.add_person(ticket, "Other Person", f"other{number}@example.org")
    TicketDayMember.objects.filter(pk=other.pk).update(shown_texts=TicketDayMember.objects.get(pk=row.pk).shown_texts)
    with django_assert_num_queries(len(first.captured_queries)):
        send_day_member_email.delay(str(other.pk))
    assert len(mail.outbox) == 2


@pytest.mark.parametrize(
    "status,shown",
    [("active", True), ("checked_in", True), ("pending", False), ("cancelled", False)],
)
def test_an_address_for_attendees_needs_an_attending_ticket(
    held: Ticket, party: Event, status: str, shown: bool
) -> None:
    party.visibility_settings = {"address_visibility": "attendees-only"}
    held.event, held.status = party, status

    assert person_sees_address(held) is shown
