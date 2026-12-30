"""The data layer of day memberships for other people (#2072): names, links, deletion, limits, clean-up."""

import json
import typing as t
from datetime import datetime, timedelta
from io import StringIO
from unittest import mock
from uuid import uuid4

import pytest
import structlog
from django.core import signing
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from accounts.models import RevelUser
from accounts.service import gdpr
from events.day_member_errors import DayMemberConfirmedError, DayMemberLimitError
from events.models import (
    DayMemberNoticeConfirmation,
    Event,
    Organization,
    Ticket,
    TicketDayMember,
    TicketDayMemberErasedReason,
    TicketTier,
)
from events.service import day_member_copy
from events.service import day_member_service as service
from events.tasks import erase_unconfirmed_day_members
from events.utils.day_member_names import clean_person_name, safe_person_name

pytestmark = pytest.mark.django_db

NAME = "Zoraide Quaglia"
EMAIL = "Zoraide.Quaglia@example.org"
Reason = TicketDayMember.ErasedReason
State = TicketDayMember.State


def _ticket(event: Event, user: RevelUser, tier: TicketTier) -> Ticket:
    return Ticket.objects.create(event=event, user=user, tier=tier)


@pytest.fixture
def held(event: Event, member_user: RevelUser, event_ticket_tier: TicketTier) -> Ticket:
    return _ticket(event, member_user, event_ticket_tier)


@pytest.fixture
def row(held: Ticket) -> TicketDayMember:
    return service.add_person(held, NAME, EMAIL)


def _assert_no_personal_data(row: TicketDayMember, *extra: str) -> None:
    """Scan every text, JSON and UUID column of the stored row."""
    stored = TicketDayMember.objects.filter(pk=row.pk).values().get()
    assert stored["full_name"] == "" and stored["email"] == "" and stored["code"] is None
    dump = json.dumps(stored, default=str).casefold()
    for value in (NAME, EMAIL, "zoraide", "quaglia", *extra):
        assert value.casefold() not in dump


def _end_event(event: Event, hours_ago: float, now: datetime) -> None:
    end = now - timedelta(hours=hours_ago)
    Event.objects.filter(pk=event.pk).update(start=end - timedelta(hours=2), end=end)


def _state(row: TicketDayMember) -> str:
    return TicketDayMember.objects.get(pk=row.pk).state


# --- Names ---


@pytest.mark.parametrize(
    "name",
    [
        "José García",
        "Zoë O’Brien",
        "Jean-Pierre d'Arc",
        "Нина Ильинична",
        "李小龙",
        "محمد علي",
        "अनिता",
        "J.R.R. Tolkien",
        "J.R. Smith",
        "J. Smith",
        "И. Петров",
        "क. शर्मा",
    ],
)
def test_names_of_any_script_are_accepted(name: str) -> None:
    assert clean_person_name(name) == name


def test_name_is_stripped_collapsed_and_composed() -> None:
    assert clean_person_name("  Jose\u0301\u00a0  Ruiz ") == "José Ruiz"


@pytest.mark.parametrize(
    "name",
    [
        "evil.com",
        "See www.evil.example",
        "http://evil",
        "a@b",
        "Bob 2",
        "a/b",
        "Bob\u202eboB",
        "Bob\u2066",
        "Bob\nRuiz",
        "Bob\tRuiz",
        "Bob\x00",
        "a_b",
        "...",
        "   ",
        "",
        "x" * 101,
    ],
)
def test_links_digits_and_control_characters_are_refused(name: str) -> None:
    with pytest.raises(ValueError):
        clean_person_name(name)
    assert safe_person_name(name) == ""


@pytest.mark.parametrize(
    "name", ["J.Smith", "www.example.com", "x.com", "evil.com", "И.Петров", "пример.рф", "王.小明", "क.कि"]
)
def test_a_dot_before_two_letters_or_marks_asks_for_a_space(name: str) -> None:
    with pytest.raises(ValueError, match="Put a space after each period"):
        clean_person_name(name)
    assert safe_person_name(name) == ""


def test_name_of_100_characters_is_accepted() -> None:
    assert safe_person_name("x" * 100) == "x" * 100


# --- Set and replace ---


def test_new_person_gets_a_code(row: TicketDayMember) -> None:
    assert row.state == State.WAITING
    assert (row.full_name, row.email) == (NAME, EMAIL)
    assert row.code is not None
    assert str(row) == str(row.pk)


def test_confirmed_person_cannot_be_erased(row: TicketDayMember) -> None:
    TicketDayMember.objects.filter(pk=row.pk).update(state=State.CONFIRMED, full_name="", email="", code=None)
    row.refresh_from_db()

    with pytest.raises(DayMemberConfirmedError):
        service.erase(row, Reason.CANCELLED)
    with pytest.raises(DayMemberConfirmedError):
        service.erase_by_token(service.make_token(row))


@pytest.mark.parametrize("state", [State.CONFIRMED, State.ERASED])
def test_database_refuses_data_on_a_row_that_does_not_wait(row: TicketDayMember, state: str) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        TicketDayMember.objects.filter(pk=row.pk).update(state=state)


# --- Token ---


@pytest.mark.parametrize("token", ["", "junk", "a:b", "\udcff:x", "é:é"])
def test_malformed_token_gives_none(token: str) -> None:
    assert service.resolve_token(token) is None
    assert service.erase_by_token(token) is None


def test_token_of_another_salt_or_a_changed_token_gives_none(row: TicketDayMember) -> None:
    other = signing.dumps(str(row.pk), salt="other")
    assert service.resolve_token(other) is None
    assert service.resolve_token(service.make_token(row) + "x") is None


def test_token_still_resolves_after_a_cancellation(row: TicketDayMember, held: Ticket) -> None:
    token = service.make_token(row)
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.CANCELLED)
    service.erase(row, Reason.CANCELLED)

    assert service.resolve_token(token) == row


# --- Erase ---


@pytest.mark.parametrize("reason", list(Reason))
def test_erase_leaves_no_personal_data(row: TicketDayMember, reason: TicketDayMemberErasedReason) -> None:
    code = str(row.code)
    service.erase(row, reason)

    _assert_no_personal_data(row, code)
    row.refresh_from_db()
    assert (row.state, row.erased_reason) == (State.ERASED, reason)
    assert len(row.declined_email_hashes) == (1 if reason == Reason.PERSON else 0)


def test_erase_is_idempotent(row: TicketDayMember) -> None:
    service.erase(row, Reason.PERSON)
    hashes = list(row.declined_email_hashes)

    service.erase(row, Reason.EVENT_OVER)

    row.refresh_from_db()
    assert (row.erased_reason, row.declined_email_hashes) == (Reason.PERSON, hashes)


def test_erase_by_token_locks_the_ticket_before_the_row(row: TicketDayMember) -> None:
    token = service.make_token(row)
    with CaptureQueriesContext(connection) as queries:
        assert service.erase_by_token(token) == row
        assert service.erase_by_token(token) == row  # already deleted: the same answer

    locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
    assert 'FROM "events_ticket"' in locks[0]
    assert 'FROM "events_ticketdaymember"' in locks[1]
    _assert_no_personal_data(row)


def test_declined_address_is_blocked_for_the_same_buyer_and_event_only(
    row: TicketDayMember,
    held: Ticket,
    public_user: RevelUser,
    public_event: Event,
    event: Event,
    event_ticket_tier: TicketTier,
    member_user: RevelUser,
) -> None:
    service.erase_by_token(service.make_token(row))

    assert service.is_declined(member_user.pk, event.pk, f" {EMAIL.upper()} ")
    assert service.is_declined(member_user.pk, event.pk, EMAIL.replace("@", "+again@"))
    assert not service.is_declined(public_user.pk, event.pk, EMAIL)
    assert not service.is_declined(member_user.pk, public_event.pk, EMAIL)


def test_deletion_after_a_cancellation_blocks_the_address_too(
    row: TicketDayMember, event: Event, member_user: RevelUser
) -> None:
    """The cancellation removed the address, but the person's link still says which one it was."""
    token = service.make_token(row)
    service.erase(row, Reason.CANCELLED)
    assert not service.is_declined(member_user.pk, event.pk, EMAIL)

    service.erase_by_token(token)
    service.erase_by_token(token)

    row.refresh_from_db()
    assert service.is_declined(member_user.pk, event.pk, EMAIL)
    assert (len(row.declined_email_hashes), row.erased_reason) == (1, Reason.CANCELLED)
    _assert_no_personal_data(row)


# --- Limits ---


def test_limits_check_reads_only_and_charge_counts(settings: t.Any) -> None:
    settings.DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY = 3
    settings.DAY_MEMBER_MAX_EMAILS_PER_ADDRESS_DAILY = 2
    buyer = uuid4()
    for _ in range(5):
        service.assert_within_limits(buyer, ["a@example.org", "b@example.org", "c@example.org"])
    with pytest.raises(DayMemberLimitError):
        service.assert_within_limits(buyer, ["a@example.org"] * 3)  # per address, within one cart
    with pytest.raises(DayMemberLimitError):
        service.assert_within_limits(buyer, [f"{i}@example.org" for i in range(4)])  # per buyer

    service.charge(buyer, "a@example.org")
    service.charge(buyer, "A@Example.org ")

    with pytest.raises(DayMemberLimitError):
        service.assert_within_limits(uuid4(), ["a@example.org"])  # any buyer, any organizer
    service.assert_within_limits(buyer, ["b@example.org"])
    with pytest.raises(DayMemberLimitError):
        service.assert_within_limits(buyer, ["b@example.org", "c@example.org"])
    service.charge(buyer, "a@example.org")  # over a limit: it never refuses


def test_no_cache_key_holds_an_address() -> None:
    with mock.patch.object(service, "cache", wraps=cache) as spy:
        service.assert_within_limits(uuid4(), [EMAIL])
        service.charge(uuid4(), EMAIL)

    keys = [call.args[0] for call in spy.method_calls]
    assert any(key.startswith("day-member-email:") for key in keys)
    assert all("zoraide" not in key.casefold() and "@" not in key for key in keys)


# --- Clean-up ---


@pytest.mark.parametrize(("hours_ago", "expected"), [(45, State.WAITING), (47, State.ERASED)])
def test_erase_due_waits_for_the_retention(row: TicketDayMember, event: Event, hours_ago: int, expected: str) -> None:
    now = timezone.now()
    _end_event(event, hours_ago, now)

    erased = service.erase_due(now)

    assert _state(row) == expected
    assert erased == ([row.pk] if expected == State.ERASED else [])
    if expected == State.ERASED:
        _assert_no_personal_data(row)
        assert TicketDayMember.objects.get(pk=row.pk).erased_reason == Reason.EVENT_OVER


def test_erase_due_keeps_a_tier_with_a_later_check_in_closing(
    row: TicketDayMember, event: Event, event_ticket_tier: TicketTier
) -> None:
    now = timezone.now()
    _end_event(event, 47, now)
    TicketTier.objects.filter(pk=event_ticket_tier.pk).update(check_in_closes_offset=timedelta(hours=5))

    assert service.erase_due(now) == []  # closes 44 h ago
    assert _state(row) == State.WAITING
    assert service.erase_due(now + timedelta(hours=3)) == [row.pk]


def test_erase_due_never_runs_before_the_end_of_the_event(row: TicketDayMember, event: Event, settings: t.Any) -> None:
    """A retention shorter than the margin must not move the deletion before the end of the event."""
    settings.DAY_MEMBER_RETENTION_HOURS, settings.DAY_MEMBER_RETENTION_MARGIN_HOURS = 1, 2
    now = timezone.now()
    Event.objects.filter(pk=event.pk).update(start=now - timedelta(hours=3), end=now + timedelta(minutes=30))

    assert service.erase_due(now) == []
    assert service.erase_due(now + timedelta(minutes=31)) == [row.pk]


def test_erase_due_follows_a_moved_event_date(row: TicketDayMember, event: Event) -> None:
    now = timezone.now()
    _end_event(event, 47, now)
    _end_event(event, -24, now)
    assert service.erase_due(now) == []

    _end_event(event, 47, now)
    assert service.erase_due(now) == [row.pk]


@pytest.mark.parametrize("state", [State.ERASED, State.CONFIRMED])
def test_erase_due_removes_the_declined_hashes_after_the_event(row: TicketDayMember, event: Event, state: str) -> None:
    service.erase(row, Reason.PERSON)
    TicketDayMember.objects.filter(pk=row.pk).update(state=state)
    now = timezone.now()
    assert service.erase_due(now) == []

    _end_event(event, 47, now)

    assert service.erase_due(now) == [row.pk]
    stored = TicketDayMember.objects.get(pk=row.pk)
    assert (stored.declined_email_hashes, stored.state, stored.erased_reason) == ([], state, Reason.PERSON)
    assert service.erase_due(now) == []


def test_erase_due_skips_locked_tickets(row: TicketDayMember, event: Event) -> None:
    now = timezone.now()
    _end_event(event, 47, now)
    with CaptureQueriesContext(connection) as queries:
        service.erase_due(now)

    locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
    assert 'FROM "events_ticket"' in locks[0] and "SKIP LOCKED" in locks[0]


def test_command_cleans_one_event_only(
    row: TicketDayMember, event: Event, public_event: Event, public_user: RevelUser
) -> None:
    tier = TicketTier.objects.create(event=public_event, name="Other", price=0)
    other = service.add_person(_ticket(public_event, public_user, tier), "Ada", "ada@example.org")

    call_command("erase_day_members", "--event", str(event.pk), stdout=StringIO())
    assert _state(row) == State.WAITING  # not over yet

    call_command("erase_day_members", "--event", str(event.pk), "--ignore-retention", stdout=StringIO())
    assert _state(row) == State.ERASED
    assert _state(other) == State.WAITING


def test_task_logs_ids_only(row: TicketDayMember, event: Event) -> None:
    _end_event(event, 47, timezone.now())
    with structlog.testing.capture_logs() as logs:
        assert erase_unconfirmed_day_members() == 1

    entry = next(log for log in logs if log["event"] == "day_members_erased")
    assert entry["row_ids"] == [str(row.pk)]
    assert "zoraide" not in str(logs).casefold()


def test_hourly_beat_task_is_registered() -> None:
    task = PeriodicTask.objects.get(task="events.erase_unconfirmed_day_members")
    assert task.interval is not None
    assert (task.interval.every, task.interval.period, task.enabled) == (1, "hours", True)


# --- Registries and evidence ---


def test_buyer_export_holds_no_person_data(row: TicketDayMember, member_user: RevelUser) -> None:
    export = gdpr._serialize_related_objects(member_user)
    dump = json.dumps(gdpr._sanitize_dict_keys(export), default=gdpr._default_serializer).casefold()

    assert export["tickets"]
    assert "zoraide" not in dump and str(row.code) not in dump


def test_notice_confirmation_survives_the_tier_and_the_account(
    organization: Organization, event_ticket_tier: TicketTier, public_user: RevelUser
) -> None:
    confirmation = DayMemberNoticeConfirmation.objects.create(
        organization=organization,
        tier=event_ticket_tier,
        tier_name=event_ticket_tier.name,
        user=public_user,
        user_email=public_user.email,
        version="2026-12-29",
        confirmed_at=timezone.now(),
    )

    event_ticket_tier.delete()
    public_user.delete()

    confirmation.refresh_from_db()
    assert (confirmation.tier, confirmation.user, confirmation.tier_name) == (None, None, "General")
    assert confirmation.user_email == "public@example.com"


def test_notice_states_the_promised_hours(settings: t.Any) -> None:
    settings.DAY_MEMBER_RETENTION_HOURS = 72
    text = day_member_copy.notice_text()

    assert "within 72 hours after the event ends, or after check-in closes if that is later" in text
    assert "{" not in text


def test_erase_due_erases_a_cancelled_ticket_at_once(row: TicketDayMember, held: Ticket) -> None:
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.CANCELLED)

    assert service.erase_due(timezone.now()) == [row.pk]

    stored = TicketDayMember.objects.get(pk=row.pk)
    assert (stored.erased_reason, stored.full_name, stored.email) == (Reason.CANCELLED, "", "")
