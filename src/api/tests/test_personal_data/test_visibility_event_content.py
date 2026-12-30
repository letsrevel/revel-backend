"""Who sees what about a person in an event: exports, answers, polls, potluck, ticket files and calendar file."""

import dataclasses
import io
import json
import time
import typing as t
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from django.conf import settings as django_settings
from django.core import mail
from django.core.files.storage import default_storage
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from pypdf import PdfReader

from accounts.models import RevelUser
from api.tests.helpers.access import act, confirm_from_email, guest_details
from api.tests.helpers.http import export_file_text, send_mail_to_real_addresses
from api.tests.helpers.markers import Group, Markers, contains
from api.tests.helpers.viewers import person, staff_with, viewers
from api.tests.test_personal_data.test_visibility_event import (
    answer_yes,
    make_guest,
    owner_of,
    stored,
    submit_answers,
    take_ticket,
)
from common.signing import generate_signature
from events.models import Event, Organization, OrganizationMember, PotluckItem, Ticket
from events.models.mixins import ResourceVisibility
from events.tests.access_helpers import call, client_for, make_event, make_free_tier
from events.tests.cart_helpers import to_cart
from events.tests.payment_step_helpers import make_stripe_ready, make_tier, pay, session_step
from polls.models import Poll
from questionnaires.models import (
    FreeTextQuestion,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
)
from wallet.apple.signer import ApplePassSigner

pytestmark = pytest.mark.django_db


@pytest.fixture
def organization() -> Organization:
    """A public organization."""
    return Organization.objects.create(
        name="Harbour Society",
        slug="harbour-society",
        owner=person("owner"),
        visibility=Organization.Visibility.PUBLIC,
    )


# --- V7: the attendee spreadsheet ---


def test_v07_the_spreadsheet_has_legal_name_email_pronouns_ticket_and_payment(organization: Organization) -> None:
    event = make_event(organization, requires_ticket=True)
    guest = make_guest()
    take_ticket(event, make_free_tier(event), guest, guest_name="Friendqz")
    absent = stored(guest, "preferred_name", "phone_number")

    text = export_file_text(owner_of(organization), "export_attendees", event_id=event.pk)

    ticket_row = (
        f"('Firstqz Lastqz', '{guest.email}', 'xe/qzm', 'Ticket', None, 'Entry', 'Active', 'No', None, "
        "'Friendqz', None, 'free', "
    )
    assert ticket_row in text
    absent.assert_absent(text, Group.HIDDEN, where="the spreadsheet")


def test_v07_the_spreadsheet_shows_the_rsvp_note(organization: Organization) -> None:
    """Owner decision 2026-12-30: everyone who can export sees the notes (#2116)."""
    event = make_event(organization, accept_rsvp_notes=True)
    guest = make_guest()
    answer_yes(event, guest, note="Rsvpnoteqz")
    absent = stored(guest, "preferred_name", "phone_number")

    text = export_file_text(owner_of(organization), "export_attendees", event_id=event.pk)

    assert f"('Firstqz Lastqz', '{guest.email}', 'xe/qzm', 'RSVP', 'Yes', " in text
    assert "'Rsvpnoteqz'" in text
    absent.assert_absent(text, Group.HIDDEN, where="the spreadsheet")


def test_v07_the_spreadsheet_shows_the_ticket_note(organization: Organization) -> None:
    event = make_event(organization, requires_ticket=True, accept_rsvp_notes=True)
    guest = make_guest()
    take_ticket(event, make_free_tier(event), guest, note="Ticketnoteqz")
    absent = stored(guest, "preferred_name", "phone_number")

    text = export_file_text(owner_of(organization), "export_attendees", event_id=event.pk)

    assert "'Ticketnoteqz'" in text
    absent.assert_absent(text, Group.HIDDEN, where="the spreadsheet")


def test_v07_the_spreadsheet_shows_the_pronouns_that_a_guest_typed(organization: Organization) -> None:
    """The typed pronouns (#2117) stand in the row of the ticket, also when the account has other ones."""
    send_mail_to_real_addresses()
    event = make_event(organization, requires_ticket=True)
    guest = make_guest(guest=True)
    details = guest_details(guest.email, pronouns="typed/qz", tickets=[{"guest_name": "Gwen Guestwright"}])
    cart = to_cart(make_free_tier(event), details)
    assert act(None, "POST", "guest_multi_tier_checkout", cart, event_id=event.pk).status_code == 200
    assert confirm_from_email(guest.email).status_code == 200
    absent = stored(guest, "preferred_name", "phone_number")

    text = export_file_text(owner_of(organization), "export_attendees", event_id=event.pk)

    assert f"('Firstqz Lastqz', '{guest.email}', 'typed/qz', 'Ticket', " in text
    absent.assert_absent(text, Group.HIDDEN, where="the spreadsheet")


def test_v07_the_spreadsheet_shows_that_an_online_payment_succeeded(organization: Organization) -> None:
    make_stripe_ready(organization)
    event = make_event(organization, requires_ticket=True)
    guest = make_guest()
    reservation = take_ticket(event, make_tier(event), guest, guest_name="Friendqz")["reservation_id"]
    session = session_step(guest, reservation)
    assert session.status_code == 200, session.content
    assert pay(Ticket.objects.get(user=guest).payment.stripe_session_id, 1000).status_code == 200

    text = export_file_text(owner_of(organization), "export_attendees", event_id=event.pk)

    ticket_row = (
        f"('Firstqz Lastqz', '{guest.email}', 'xe/qzm', 'Ticket', None, 'General', 'Active', 'No', None, "
        "'Friendqz', None, 'succeeded', "
    )
    assert ticket_row in text


# --- V8: questionnaire answers ---


def test_v08_list_detail_and_spreadsheet_show_the_person_the_answer_and_the_comment(
    organization: Organization,
) -> None:
    guest = make_guest()
    submitted = submit_answers(organization, guest)
    ids = {"org_questionnaire_id": submitted.org_questionnaire_id, "submission_id": submitted.submission_id}
    owner = owner_of(organization)
    evaluated = call(
        owner, "POST", "evaluate_submission", {"status": "approved", "comments": "Reviewqz welcome"}, **ids
    )
    assert evaluated.status_code == 200, evaluated.content
    listing = {"org_questionnaire_id": submitted.org_questionnaire_id}

    listed = owner.get(reverse("api:list_submissions", kwargs=listing))
    detail = owner.get(reverse("api:get_submission_detail", kwargs=ids))
    sheet = export_file_text(owner, "export_submissions", **listing)

    assert listed.status_code == detail.status_code == 200, (listed.content, detail.content)
    [row] = listed.json()["results"]
    for user in (row["user"], detail.json()["user"]):
        assert (user["first_name"], user["last_name"], user["email"]) == ("Firstqz", "Lastqz", guest.email)
    [answer] = detail.json()["answers"]
    assert answer["answer_content"] == [{"answer": "Answerqz because"}]
    assert detail.json()["evaluation"]["comments"] == "Reviewqz welcome"
    for value in (guest.email, "Lastqz", "Answerqz because", "Reviewqz welcome"):
        assert contains(sheet, value), value


# --- V16: poll results ---


@dataclasses.dataclass
class Voted:
    """A closed poll with one vote and one written answer of one member."""

    poll: Poll
    voter: RevelUser


def _closed_poll(
    organization: Organization,
    *,
    staff_anonymous: bool = False,
    public_anonymous: bool = False,
    **voter_fields: object,
) -> Voted:
    questionnaire = Questionnaire.objects.create(name="Snacks")
    choice = MultipleChoiceQuestion.objects.create(questionnaire=questionnaire, question="Eggs?")
    option = MultipleChoiceOption.objects.create(question=choice, option="yes")
    text = FreeTextQuestion.objects.create(questionnaire=questionnaire, question="Why?")
    poll = Poll.objects.create(
        organization=organization,
        questionnaire=questionnaire,
        vote_visibility=ResourceVisibility.MEMBERS_ONLY,
        result_visibility=ResourceVisibility.MEMBERS_ONLY,
        result_timing=Poll.PollResultTiming.AFTER_CLOSE,
        status=Poll.PollStatus.OPEN,
        staff_anonymous=staff_anonymous,
        public_anonymous=public_anonymous,
    )
    voter = make_guest(**voter_fields)
    OrganizationMember.objects.create(organization=organization, user=voter)
    body = {
        "mc_answers": [{"question_id": str(choice.pk), "option_ids": [str(option.pk)]}],
        "free_text_answers": [{"question_id": str(text.pk), "answer": "Becauseqz"}],
    }
    vote = call(client_for(voter), "POST", "vote_poll", body, poll_id=poll.pk)
    assert vote.status_code == 200, vote.content
    closed = call(owner_of(organization), "POST", "close_poll", poll_id=poll.pk)
    assert closed.status_code == 200, closed.content
    return Voted(poll, voter)


def _voters(client: Client, poll: Poll) -> list[tuple[str | None, str | None]]:
    """``(name, email)`` of the choice voter and of the written answer, on the results and on the poll."""
    entries = []
    for url_name in ("get_poll_results", "get_poll"):
        response = client.get(reverse(f"api:{url_name}", kwargs={"poll_id": poll.pk}))
        assert response.status_code == 200, response.content
        results = response.json() if url_name == "get_poll_results" else response.json()["results"]
        [voter] = results["mc_question_stats"][0]["options"][0]["voters"]
        [written] = results["free_text_responses"]
        entries += [(row["user_display_name"], row["user_email"]) for row in (voter, written)]
    return entries


def test_v16_staff_get_name_and_email_and_members_get_the_name_only(organization: Organization) -> None:
    voted = _closed_poll(organization)
    who = viewers(organization)
    email = stored(voted.voter, "email")

    for client in (who.owner, who.staff):
        assert _voters(client, voted.poll) == [("Prefqz", voted.voter.email)] * 4
    assert _voters(who.member, voted.poll) == [("Prefqz", None)] * 4
    url = reverse("api:get_poll_results", kwargs={"poll_id": voted.poll.pk})
    email.assert_absent(who.member.get(url).content.decode(), Group.HIDDEN)


@pytest.mark.parametrize("preferred_name", ["", "Secretqz@example.com"])
def test_v16_members_get_no_name_when_it_looks_like_an_email(organization: Organization, preferred_name: str) -> None:
    voted = _closed_poll(organization, first_name="", last_name="", preferred_name=preferred_name)
    who = viewers(organization)

    assert _voters(who.member, voted.poll) == [(None, None)] * 4
    assert [email for _, email in _voters(who.owner, voted.poll)] == [voted.voter.email] * 4


def _assert_nobody_named(client: Client, voted: Voted) -> None:
    """The results and the poll count the vote and name no voter."""
    identity = stored(voted.voter, "email", "preferred_name", "last_name")
    for url_name in ("get_poll_results", "get_poll"):
        response = client.get(reverse(f"api:{url_name}", kwargs={"poll_id": voted.poll.pk}))
        assert response.status_code == 200, response.content
        results = response.json() if url_name == "get_poll_results" else response.json()["results"]
        assert results["total_voters"] == 1
        assert results["mc_question_stats"][0]["options"][0]["voters"] is None
        [written] = results["free_text_responses"]
        assert (written["answer"], written["user_display_name"], written["user_email"]) == ("Becauseqz", None, None)
        identity.assert_absent(response.content.decode(), Group.HIDDEN)


def test_v16_an_anonymous_poll_names_nobody(organization: Organization) -> None:
    voted = _closed_poll(organization, staff_anonymous=True, public_anonymous=True)
    who = viewers(organization)

    for client in (who.owner, who.staff, who.member):
        _assert_nobody_named(client, voted)


def test_v16_staff_see_names_while_members_do_not(organization: Organization) -> None:
    voted = _closed_poll(organization, public_anonymous=True)
    who = viewers(organization)

    for client in (who.owner, who.staff):
        assert _voters(client, voted.poll) == [("Prefqz", voted.voter.email)] * 4
    _assert_nobody_named(who.member, voted)


def test_v16_members_see_names_while_staff_do_not(organization: Organization) -> None:
    voted = _closed_poll(organization, staff_anonymous=True)
    who = viewers(organization)

    assert _voters(who.member, voted.poll) == [("Prefqz", None)] * 4
    for client in (who.owner, who.staff):
        _assert_nobody_named(client, voted)


# --- V17: the potluck list ---


@pytest.mark.parametrize("url_name", ["list_potluck_items", "list_potluck_items_as_attendee"])
def test_v17_the_potluck_list_shows_item_and_note_and_never_who_brings_it(
    organization: Organization, url_name: str
) -> None:
    event = make_event(organization, potluck_open=True)
    bringer, other = make_guest(), person("other")
    answer_yes(event, bringer)
    answer_yes(event, other)
    item = {"name": "Lentilqz", "item_type": "food", "quantity": "one pot", "note": "Spicyqz", "claim": True}
    created = call(client_for(bringer), "POST", "create_potluck_item_as_attendee", item, event_id=event.pk)
    assert created.status_code == 200, created.content
    assert PotluckItem.objects.get(event=event).assignee == bringer
    identity = stored(bringer, "email", "first_name", "last_name", "preferred_name", "phone_number")
    identity.add("id", Group.HIDDEN, bringer.pk)
    identity.confirm_stored("id", "events.PotluckItem", "assignee_id")
    url = reverse(f"api:{url_name}", kwargs={"event_id": event.pk})

    for client in (
        owner_of(organization),
        client_for(staff_with(organization)),
        client_for(other),
        client_for(bringer),
    ):
        response = client.get(url)
        assert response.status_code == 200, response.content
        [row] = response.json()
        assert (row["name"], row["note"], row["is_assigned"]) == ("Lentilqz", "Spicyqz", True)
        identity.assert_absent(response.content.decode(), Group.HIDDEN)
    assert Client().get(url).status_code == 401


# --- V21: ticket PDF and wallet passes ---


@dataclasses.dataclass
class Bought:
    """A ticket that a person bought for a friend."""

    ticket: Ticket
    buyer: RevelUser


def _ticket_for_a_friend(organization: Organization) -> Bought:
    event = make_event(organization, requires_ticket=True)
    buyer = make_guest(first_name="Legalfirstqz", last_name="Legallastqz", preferred_name="Nickqz")
    take_ticket(event, make_free_tier(event), buyer, guest_name="Friendqz")
    return Bought(Ticket.objects.get(user=buyer), buyer)


def _never_on_a_ticket(buyer: RevelUser) -> Markers:
    return stored(buyer, "first_name", "last_name", "email", "phone_number")


def _others_are_refused(organization: Organization, url_name: str, ticket: Ticket) -> None:
    who = viewers(organization, "manage_tickets", "check_in_attendees")
    url = reverse(f"api:{url_name}", kwargs={"ticket_id": ticket.pk})
    for client in (who.owner, who.allowed, who.staff, who.member, who.stranger):
        assert client.get(url).status_code == 404
    assert who.anonymous.get(url).status_code == 401


def test_v21_the_ticket_pdf_names_the_guest_and_the_buyers_preferred_name(organization: Organization) -> None:
    bought = _ticket_for_a_friend(organization)
    absent = _never_on_a_ticket(bought.buyer)
    url = reverse("api:ticket_pdf_download", kwargs={"ticket_id": bought.ticket.pk})

    response = client_for(bought.buyer).get(url)

    assert response.status_code == 302, response.content
    stored_name = urlsplit(response["Location"]).path.removeprefix(django_settings.MEDIA_URL)
    with default_storage.open(stored_name) as file:
        text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(file.read())).pages)
    assert "Friendqz" in text and "Nickqz" in text
    absent.assert_absent(text, Group.HIDDEN, where="the PDF")
    _others_are_refused(organization, "ticket_pdf_download", bought.ticket)


@pytest.fixture
def apple_wallet(settings: t.Any) -> t.Iterator[None]:
    """Apple Wallet with a self-signed certificate in place of Apple's."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test pass certificate")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    settings.APPLE_WALLET_PASS_TYPE_ID = "pass.com.example.test"
    settings.APPLE_WALLET_TEAM_ID = "TEAM123"
    settings.APPLE_WALLET_CERT_PATH = settings.APPLE_WALLET_KEY_PATH = "/nowhere.pem"
    settings.APPLE_WALLET_WWDR_CERT_PATH = "/nowhere.pem"
    with (
        patch.object(ApplePassSigner, "_load_certificate", return_value=certificate),
        patch.object(ApplePassSigner, "_load_private_key", return_value=key),
    ):
        yield


def _pass_json(content: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return json.dumps(json.loads(archive.read("pass.json")), ensure_ascii=False)


def test_v21_the_apple_pass_names_the_guest_only(organization: Organization, apple_wallet: None) -> None:
    bought = _ticket_for_a_friend(organization)
    absent = _never_on_a_ticket(bought.buyer)
    url = reverse("api:ticket_apple_wallet_pass", kwargs={"ticket_id": bought.ticket.pk})
    unsigned = reverse("api:ticket_apple_wallet_signed", kwargs={"ticket_id": bought.ticket.pk})
    expires = int(time.time()) + 60

    downloads = [client_for(bought.buyer).get(url)]
    # The link in the ticket mail: signed, no sign-in.
    downloads.append(Client().get(unsigned, {"exp": str(expires), "sig": generate_signature(unsigned, expires)}))

    for response in downloads:
        assert response.status_code == 200, response.content
        text = _pass_json(response.content)
        assert "Friendqz" in text
        absent.assert_absent(text, Group.HIDDEN, where="the Apple pass")
    _others_are_refused(organization, "ticket_apple_wallet_pass", bought.ticket)
    assert Client().get(unsigned, {"exp": "9999999999", "sig": "0" * 32}).status_code == 403


@pytest.fixture
def google_wallet(settings: t.Any, tmp_path: Path) -> None:
    """Google Wallet with a service account key made for the test."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    path = tmp_path / "google.json"
    path.write_text(json.dumps({"client_email": "wallet@example.com", "private_key": pem}))
    settings.GOOGLE_WALLET_ISSUER_ID = "3388000000012345678"
    settings.GOOGLE_WALLET_SERVICE_ACCOUNT_KEY_PATH = str(path)


def test_v21_the_google_pass_names_the_guest_only(organization: Organization, google_wallet: None) -> None:
    bought = _ticket_for_a_friend(organization)
    absent = _never_on_a_ticket(bought.buyer)
    url = reverse("api:ticket_google_wallet_pass", kwargs={"ticket_id": bought.ticket.pk})

    response = client_for(bought.buyer).get(url, {"format": "json"})

    assert response.status_code == 200, response.content
    token = response.json()["save_url"].rsplit("/", 1)[1]
    payload = jwt.decode(token, options={"verify_signature": False})["payload"]
    [pass_object] = payload["eventTicketObjects"]
    assert pass_object["ticketHolderName"] == "Friendqz"
    absent.assert_absent(json.dumps(payload), Group.HIDDEN, where="the Google pass")
    _others_are_refused(organization, "ticket_google_wallet_pass", bought.ticket)


# --- V22: the calendar file ---


def test_v22_the_calendar_file_of_the_ticket_mail_names_no_person(organization: Organization) -> None:
    event: Event = make_event(organization, requires_ticket=True, name="Lanternqz Night")
    buyer = make_guest(first_name="Legalfirstqz", last_name="Legallastqz", preferred_name="Nickqz")
    tier = make_free_tier(event)

    with TestCase.captureOnCommitCallbacks(execute=True):
        take_ticket(event, tier, buyer, guest_name="Friendqz")

    calendars = [
        content if isinstance(content, str) else content.decode()
        for message in mail.outbox
        for name, content, _ in t.cast(list[tuple[str, str | bytes, str]], message.attachments)
        if name.endswith(".ics")
    ]
    assert len(calendars) == 1
    text = calendars[0].replace("\r\n ", "")  # unfold long lines
    assert "Lanternqz Night" in text
    person_values = stored(buyer, "first_name", "last_name", "preferred_name", "email", "phone_number")
    person_values.add("guest name", Group.HIDDEN, "Friendqz")
    person_values.confirm_stored("guest name", "events.Ticket", "guest_name")
    person_values.assert_absent(text, Group.HIDDEN, where="the calendar file")
