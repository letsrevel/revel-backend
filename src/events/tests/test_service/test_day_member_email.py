"""The emails about tickets for other people (#2072): content, when they are sent and what is stored."""

import smtplib
import typing as t
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from unittest import mock
from uuid import uuid4

import pytest
import structlog
from django.core import mail
from django.core.cache import cache
from django.utils import timezone, translation
from freezegun import freeze_time

from accounts.models import RevelUser
from common.fields import render_markdown
from common.models import EmailLog, SiteSettings
from common.templatetags.markdown_tags import html_to_text
from events.models import CheckboxText, Event, Organization, ResourceVisibility, Ticket, TicketDayMember, TicketTier
from events.service import day_member_email, day_member_service
from events.tasks import erase_unconfirmed_day_members, send_day_member_email
from notifications.models import EmailSuppression
from notifications.service.email_policy import suppress

pytestmark = pytest.mark.django_db

NAME = "Zoraide Quaglia"
EMAIL = "zoraide.quaglia@example.org"
State = TicketDayMember.State
RULES = "## House rules\n\nBe **kind** & read [the page](https://rules.example.org/x)."
WAIVER = "I take part at my own risk."

Capture = t.Callable[..., AbstractContextManager[list[t.Any]]]


@pytest.fixture(autouse=True)
def site(settings: t.Any) -> SiteSettings:
    # No wallets, whatever the local .env sets: ``test_day_member_files`` covers the badges and the pass.
    settings.APPLE_WALLET_PASS_TYPE_ID = settings.GOOGLE_WALLET_ISSUER_ID = ""
    site = SiteSettings.get_solo()
    site.live_emails = True
    site.frontend_base_url = "https://revel.example.test"
    site.support_email = "help@revel.example.test"
    site.save()
    return site


@pytest.fixture
def buyer(member_user: RevelUser) -> RevelUser:
    member_user.first_name, member_user.last_name = "Bruno", "Baker"
    member_user.save()
    return member_user


@pytest.fixture
def party(event: Event, organization: Organization) -> Event:
    organization.contact_email, organization.contact_email_verified = "board@club.example.org", True
    organization.save()
    event.address = "Teststrasse 1"
    event.start = datetime(2027, 3, 5, 19, 0, tzinfo=UTC)
    event.end = datetime(2027, 3, 5, 23, 0, tzinfo=UTC)
    event.checkboxes = [{"text": RULES, "required": True}, {"text": "Send me news", "required": False}]
    event.save()
    return event


@pytest.fixture
def tier(party: Event, event_ticket_tier: TicketTier) -> TicketTier:
    event_ticket_tier.checkboxes = [{"text": WAIVER, "required": True}]
    event_ticket_tier.save()
    return event_ticket_tier


def _person(
    party: Event,
    tier: TicketTier,
    buyer: RevelUser,
    name: str = NAME,
    email: str = EMAIL,
    status: str = Ticket.TicketStatus.ACTIVE,
) -> TicketDayMember:
    ticket = Ticket.objects.create(event=party, user=buyer, tier=tier, status=status)
    return day_member_service.add_person(ticket, name, email)


def _queue(capture: Capture, *tickets: Ticket) -> None:
    with capture(execute=True):
        day_member_email.queue_for_tickets(tickets)


def _send(capture: Capture, row: TicketDayMember) -> mail.EmailMultiAlternatives:
    mail.outbox.clear()
    _queue(capture, row.ticket)
    assert len(mail.outbox) == 1
    return t.cast(mail.EmailMultiAlternatives, mail.outbox[0])


def _html(message: mail.EmailMultiAlternatives) -> str:
    return str(message.alternatives[0][0])


@freeze_time("2027-01-01 12:00:00")  # the link token holds the time of the signature
def test_email_content(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    row = _person(party, tier, buyer)

    message = _send(django_capture_on_commit_callbacks, row)

    row.refresh_from_db()
    url = f"https://revel.example.test/day-member-pass?token={day_member_service.make_token(row)}"
    assert message.to == [EMAIL]
    assert message.subject == "Your ticket for Event from Bruno Baker"
    assert message.extra_headers["List-Unsubscribe"] == f"<{url}>"
    for part in (message.body, _html(message)):
        assert url in part
        assert "Friday, March 5, 2027 at 7:00 PM UTC, Teststrasse 1" in part
        assert "Org (board@club.example.org) is responsible for your data." in part
        assert "which we received from Bruno Baker" in part
        assert "deleted within 48 hours after the event ends, or after check-in closes" in part
        assert "A ticket that you downloaded or added to a wallet stays there." in part
        assert "accept the texts below" in part
        assert "with the texts above and the time" in part
        assert "https://revel.example.test/legal/privacy" in part
        assert "House rules" in part
        assert WAIVER in part
        assert "Send me news" not in part  # optional boxes are not shown
        assert "account/notifications" not in part
    assert "<strong>Event</strong>" in _html(message)
    assert "<strong>kind</strong>" in _html(message)
    assert "Be kind & read the page (https://rules.example.org/x)." in message.body
    assert "**" not in message.body
    assert row.emailed_at is not None
    assert row.email_failed_at is None
    assert len(row.shown_texts) == 2


def test_names_are_escaped_in_html_only(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    party.name = "Rock <b>&</b> Roll"
    party.save()
    Organization.objects.filter(pk=party.organization_id).update(name="Club <i>O'Hara</i>")
    buyer.first_name, buyer.last_name = "Siobhan", "O'Brien"
    buyer.save()

    message = _send(django_capture_on_commit_callbacks, _person(party, tier, buyer))

    html = _html(message)
    assert "<b>&</b>" not in html and "<i>" not in html
    assert "Rock &lt;b&gt;&amp;&lt;/b&gt; Roll" in html
    assert "Club &lt;i&gt;O&#x27;Hara&lt;/i&gt;" in html
    assert "O&#x27;Brien" in html
    assert "Rock <b>&</b> Roll" in message.body
    assert "Club <i>O'Hara</i>" in message.body
    assert "Siobhan O'Brien" in message.body
    assert message.subject == "Your ticket for Rock <b>&</b> Roll from Siobhan O'Brien"


def test_buyer_without_a_usable_name_and_no_texts(
    party: Event, event_ticket_tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    party.checkboxes = []
    party.save()
    buyer.first_name, buyer.last_name = "www.example.com", ""
    buyer.save()

    message = _send(django_capture_on_commit_callbacks, _person(party, event_ticket_tier, buyer))

    assert message.subject == "Your ticket for Event"
    for part in (message.body, _html(message)):
        assert "Someone who bought tickets bought a ticket for you" in part
        assert "received from the person who bought the ticket" in part
        assert "accept the texts below" not in part
        assert "Texts you accept" not in part
        assert "with the time of the check-in" in part
        assert buyer.email not in part
        assert "example.com" not in part
        assert buyer.username not in part


GUEST_LINES = ("{} bought a ticket for you", "received from {}. They", "goes back to {}, and")


def test_guest_without_a_name_is_named_by_their_address(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    address = "o'x&y_z*q*r@example.net"
    RevelUser.objects.filter(pk=buyer.pk).update(guest=True, first_name="", last_name="", email=address)
    buyer.refresh_from_db()
    row = _person(party, tier, buyer)

    with structlog.testing.capture_logs() as logs:
        message = _send(django_capture_on_commit_callbacks, row)

    assert message.subject == f"Your ticket for Event from {address}"
    for line in GUEST_LINES:
        assert line.format(address) in message.body
        assert line.format("o&#x27;x&amp;y_z*q*r@example.net") in _html(message)
    assert "o'x&y_z*q*r" not in _html(message)
    assert "omeone who bought" not in message.body and "person who bought" not in message.body
    # Read at each use: not stored with the person, not logged.
    row.refresh_from_db()
    assert address not in repr(row.__dict__) + repr(logs)
    assert not EmailLog.objects.exists()
    # The page shows markdown.
    notice = day_member_email.data_notice(row)
    assert f"received from <{address}>. They" in notice  # an autolink: the whole address is the link
    assert f"received from {address}. They" in html_to_text(render_markdown(notice))


@pytest.mark.parametrize("language", ["de", "es", "fr", "it", "pt"])
def test_guest_address_is_in_each_language(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture, language: str
) -> None:
    RevelUser.objects.filter(pk=buyer.pk).update(
        guest=True, first_name="", last_name="", email="guest@example.net", language=language
    )
    buyer.refresh_from_db()

    message = _send(django_capture_on_commit_callbacks, _person(party, tier, buyer))

    assert "guest@example.net" in message.subject
    # The first sentence, the return of the ticket and the source of the data.
    assert message.body.count("guest@example.net") == 3


def test_an_erased_guest_is_not_named_by_the_placeholder_address(
    party: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    RevelUser.objects.filter(pk=buyer.pk).update(guest=True, first_name="", last_name="", erased_at=timezone.now())
    buyer.refresh_from_db()

    notice = day_member_email.data_notice(_person(party, tier, buyer))

    assert "received from the person who bought the ticket" in notice
    assert buyer.email not in notice


def test_long_texts_are_listed_with_the_link(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    party.checkboxes = [{"text": "## Long rules\n\n" + "lorem " * 700, "required": True}]
    party.save()
    tier.checkboxes = [{"text": "ipsum " * 300, "required": True}]
    tier.save()
    row = _person(party, tier, buyer)

    message = _send(django_capture_on_commit_callbacks, row)

    for part in (message.body, _html(message)):
        assert "Long rules" in part
        assert "lorem lorem lorem lorem lorem lorem lorem lorem lorem lorem lorem lorem lorem lorem" not in part
        assert "accept the texts below" in part
    assert "- Long rules: https://revel.example.test/day-member-pass?token=" in message.body


@pytest.mark.parametrize(
    ("contact", "verified", "support", "expected"),
    [
        ("board@club.example.org", False, "help@revel.example.test", "Org (help@revel.example.test, for Org) is"),
        (None, False, "help@revel.example.test", "Org (help@revel.example.test, for Org) is"),
        (None, False, "", "Org is responsible"),
    ],
)
def test_contact_address(
    party: Event, site: SiteSettings, contact: str | None, verified: bool, support: str, expected: str
) -> None:
    organization = party.organization
    organization.contact_email, organization.contact_email_verified = contact, verified
    site.support_email = support
    site.save()
    row = TicketDayMember(ticket=Ticket(event=party, user=RevelUser(first_name="Bruno"), tier=TicketTier()))

    notice = day_member_email.data_notice(row)

    assert notice.startswith("**Your data.** ")
    assert expected in notice
    assert day_member_email.contact_email_for(organization) == (support or None)


@pytest.mark.parametrize(
    ("visibility", "shown"),
    [
        (ResourceVisibility.PUBLIC, True),
        (ResourceVisibility.UNLISTED, True),
        (ResourceVisibility.PRIVATE, True),
        (ResourceVisibility.ATTENDEES_ONLY, True),
        (ResourceVisibility.MEMBERS_ONLY, False),
        (ResourceVisibility.STAFF_ONLY, False),
    ],
)
def test_place_follows_the_address_visibility(
    party: Event,
    tier: TicketTier,
    buyer: RevelUser,
    visibility: str,
    shown: bool,
    django_capture_on_commit_callbacks: Capture,
) -> None:
    party.visibility_settings = {"address_visibility": visibility}
    party.save()

    message = _send(django_capture_on_commit_callbacks, _person(party, tier, buyer))

    assert ("Teststrasse" in message.body) is shown
    assert ("Teststrasse" in _html(message)) is shown
    assert ("7:00 PM UTC)" in message.body) is not shown


def test_tenant_domain_and_buyer_language(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    Organization.objects.filter(pk=party.organization_id).update(
        custom_domain="tickets.club.example.org", custom_domain_enabled=True
    )
    buyer.language = "de"
    buyer.save()

    used: list[str | None] = []
    render = day_member_email.render_person_email

    def record(row: TicketDayMember) -> day_member_email.Message:
        used.append(translation.get_language())
        return render(row)

    with translation.override("en"), mock.patch.object(day_member_email, "render_person_email", record):
        message = _send(django_capture_on_commit_callbacks, _person(party, tier, buyer))

    assert used == ["de"]
    assert "https://tickets.club.example.org/day-member-pass?token=" in message.body
    assert "revel.example.test/day-member-pass" not in message.body + _html(message)


def test_nothing_of_the_person_is_stored_or_logged(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    row = _person(party, tier, buyer)
    with (
        structlog.testing.capture_logs() as logs,
        mock.patch.object(send_day_member_email, "delay", wraps=send_day_member_email.delay) as delay,
    ):
        _send(django_capture_on_commit_callbacks, row)

    delay.assert_called_once_with(str(row.pk))
    assert send_day_member_email.ignore_result is True
    assert not EmailLog.objects.exists()
    dumped = repr(logs).casefold()
    assert "email_sent" in dumped
    for value in (NAME, EMAIL, "zoraide", "Your ticket for", day_member_service.make_token(row)):
        assert value.casefold() not in dumped


def test_one_email_for_repeated_calls(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    row = _person(party, tier, buyer)

    with mock.patch.object(day_member_service, "charge") as charge:
        with mock.patch.object(send_day_member_email, "delay") as delay:  # the task does not run yet
            _queue(django_capture_on_commit_callbacks, row.ticket)
            _queue(django_capture_on_commit_callbacks, row.ticket)

    delay.assert_called_once()
    charge.assert_called_once_with(buyer.pk, EMAIL)

    send_day_member_email.delay(str(row.pk))
    send_day_member_email.delay(str(row.pk))  # a duplicate message
    _queue(django_capture_on_commit_callbacks, row.ticket)

    assert len(mail.outbox) == 1


def test_pending_then_confirmed(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    row = _person(party, tier, buyer, status=Ticket.TicketStatus.PENDING)

    _queue(django_capture_on_commit_callbacks, row.ticket)

    row.refresh_from_db()
    assert not mail.outbox
    assert row.shown_texts == []
    Ticket.objects.filter(pk=row.ticket_id).update(status=Ticket.TicketStatus.ACTIVE)
    _queue(django_capture_on_commit_callbacks, row.ticket)
    assert len(mail.outbox) == 1


def test_unconfirmed_before_the_task_then_confirmed_again(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    row = _person(party, tier, buyer)
    with mock.patch.object(send_day_member_email, "delay"):
        _queue(django_capture_on_commit_callbacks, row.ticket)
    Ticket.objects.filter(pk=row.ticket_id).update(status=Ticket.TicketStatus.PENDING)
    send_day_member_email.delay(str(row.pk))
    assert not mail.outbox

    Ticket.objects.filter(pk=row.ticket_id).update(status=Ticket.TicketStatus.ACTIVE)
    _queue(django_capture_on_commit_callbacks, row.ticket)

    assert len(mail.outbox) == 1


@pytest.mark.parametrize("state", ["cancelled_ticket", "cancelled_event", "erased"])
def test_task_sends_nothing_when_no_longer_due(party: Event, tier: TicketTier, buyer: RevelUser, state: str) -> None:
    row = _person(party, tier, buyer)
    if state == "cancelled_ticket":
        Ticket.objects.filter(pk=row.ticket_id).update(status=Ticket.TicketStatus.CANCELLED)
    elif state == "cancelled_event":
        Event.objects.filter(pk=party.pk).update(status=Event.EventStatus.CANCELLED)
    else:
        day_member_service.erase(row, TicketDayMember.ErasedReason.PERSON)

    send_day_member_email.delay(str(row.pk))

    assert not mail.outbox


def test_edit_of_the_texts_after_queueing(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    row = _person(party, tier, buyer)
    with mock.patch.object(send_day_member_email, "delay"):
        _queue(django_capture_on_commit_callbacks, row.ticket)
    party.checkboxes = [{"text": "A new rule", "required": True}]
    party.save()

    send_day_member_email.delay(str(row.pk))

    assert "House rules" in mail.outbox[0].body
    assert "A new rule" not in mail.outbox[0].body
    assert CheckboxText.objects.count() == 2


@pytest.fixture
def retries_run(settings: t.Any) -> None:
    """Let ``apply`` run the retries: with propagation on, the first ``Retry`` leaves the task."""
    settings.CELERY_TASK_EAGER_PROPAGATES = False


@pytest.mark.usefixtures("retries_run")
def test_suppression_and_final_failure_look_the_same(party: Event, tier: TicketTier, buyer: RevelUser) -> None:
    refused = _person(party, tier, buyer)
    suppressed = _person(party, tier, buyer, email="other@example.org")
    suppress("other@example.org", EmailSuppression.Reason.INVITATION_OPT_OUT, EmailSuppression.Source.ADMIN)
    error = smtplib.SMTPRecipientsRefused({EMAIL: (550, f"no such user {EMAIL}".encode())})

    with (
        structlog.testing.capture_logs() as logs,
        mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=error) as send,
    ):
        send_day_member_email.apply(args=(str(refused.pk),))
        assert send.call_count == 4  # one try and 3 retries
        send_day_member_email.apply(args=(str(suppressed.pk),))
        assert send.call_count == 4  # the suppressed address is not tried

    snapshots = []
    for row in (refused, suppressed):
        row.refresh_from_db()
        assert row.email_failed_at is not None
        assert row.emailed_at is None
        snapshots.append((row.state, row.erased_reason))
    assert snapshots[0] == snapshots[1]
    assert not EmailLog.objects.exists()
    dumped = repr(logs)
    assert str(refused.pk) in dumped
    for value in (EMAIL, "zoraide", NAME, "Your ticket for", "other@example.org"):
        assert value.casefold() not in dumped.casefold()


@pytest.mark.usefixtures("retries_run")
def test_a_later_try_succeeds(party: Event, tier: TicketTier, buyer: RevelUser) -> None:
    row = _person(party, tier, buyer)

    with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=[OSError(), 1]):
        send_day_member_email.apply(args=(str(row.pk),))

    row.refresh_from_db()
    assert row.emailed_at is not None and row.email_failed_at is None


def test_queries(
    party: Event,
    tier: TicketTier,
    buyer: RevelUser,
    django_assert_num_queries: t.Any,
    django_assert_max_num_queries: t.Any,
) -> None:
    own = Ticket.objects.create(event=party, user=buyer, tier=tier)
    own = Ticket.objects.select_related("day_member").get(pk=own.pk)
    with django_assert_num_queries(0):
        day_member_email.queue_for_tickets([own])
        day_member_email.queue_for_tickets([])

    def tickets(count: int) -> list[Ticket]:
        rows = [_person(party, tier, buyer, email=f"p{uuid4().hex}@example.org") for _ in range(count)]
        return list(Ticket.objects.filter(pk__in=[row.ticket_id for row in rows]))

    one, many = tickets(1), tickets(5)
    CheckboxText.objects.all().delete()
    with django_assert_max_num_queries(20) as for_one:
        day_member_email.queue_for_tickets(one)
    CheckboxText.objects.all().delete()
    with django_assert_num_queries(len(for_one.captured_queries)):
        day_member_email.queue_for_tickets(many)


def test_a_lost_dispatch_is_queued_again(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    """The broker lost the message: the hourly task sends it, once, and only when the first try had its time."""
    now = timezone.now()
    Event.objects.filter(pk=party.pk).update(start=now + timedelta(days=1), end=now + timedelta(days=2))
    lost = _person(party, tier, buyer)
    recent = _person(party, tier, buyer, name="Recent Person", email="recent@example.org")
    TicketDayMember.objects.filter(pk=lost.pk).update(updated_at=now - timedelta(hours=2))

    for _run in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            erase_unconfirmed_day_members()

    assert [message.to for message in mail.outbox] == [[EMAIL]]
    lost.refresh_from_db()
    recent.refresh_from_db()
    assert lost.emailed_at is not None
    assert recent.emailed_at is None


def test_rollback_leaves_no_mark(
    party: Event, tier: TicketTier, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    row = _person(party, tier, buyer)
    with django_capture_on_commit_callbacks(execute=False):
        day_member_email.queue_for_tickets([row.ticket])

    assert cache.get(day_member_email.queued_key(row.pk)) is None


# --- The buyer without a login ---


@pytest.fixture
def guest(buyer: RevelUser) -> RevelUser:
    buyer.guest = True
    buyer.save()
    return buyer
