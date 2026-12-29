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
from events.day_member_errors import DayMemberConfirmedError, DayMemberDeclinedError, DayMemberLimitError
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
    return service.set_person(held, NAME, EMAIL)[0]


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
    assert (row.state, row.generation, row.changes) == (State.WAITING, 1, 0)
    assert (row.full_name, row.email) == (NAME, EMAIL)
    assert row.code is not None
    assert str(row) == str(row.pk)


def test_replacing_a_person_ends_the_old_code_and_link(row: TicketDayMember, held: Ticket) -> None:
    old_token, old_code = service.make_token(row), row.code
    now = timezone.now()
    TicketDayMember.objects.filter(pk=row.pk).update(
        emailed_at=now, email_failed_at=now, shown_texts=[{"scope": "event"}]
    )

    new, changed = service.set_person(held, "Ada", "ada@example.org")

    assert changed and new.pk == row.pk
    assert new.email_failed_at is None
    assert (new.generation, new.changes, new.emailed_at, new.shown_texts) == (2, 1, None, [])
    assert new.code != old_code
    assert service.resolve_token(old_token) is None
    assert service.resolve_token(service.make_token(new)) == new


def test_the_same_person_again_changes_nothing(row: TicketDayMember, held: Ticket, settings: t.Any) -> None:
    settings.DAY_MEMBER_MAX_CHANGES_PER_TICKET = 0
    TicketDayMember.objects.filter(pk=row.pk).update(emailed_at=timezone.now())

    same, changed = service.set_person(held, NAME, EMAIL.swapcase())

    assert not changed
    assert (same.code, same.generation, same.changes, same.email) == (row.code, 1, 0, EMAIL)
    assert same.emailed_at is not None


@pytest.mark.parametrize(("name", "email"), [("Ada", EMAIL), (NAME, "ada@example.org")])
def test_another_name_or_address_is_a_change(row: TicketDayMember, held: Ticket, name: str, email: str) -> None:
    new, changed = service.set_person(held, name, email)

    assert changed and new.changes == 1 and new.code != row.code


def test_change_limit(row: TicketDayMember, held: Ticket, settings: t.Any) -> None:
    for i in range(settings.DAY_MEMBER_MAX_CHANGES_PER_TICKET):
        service.set_person(held, "Ada", f"ada{i}@example.org")
    with pytest.raises(DayMemberLimitError):
        service.set_person(held, "Ada", "late@example.org")


def test_confirmed_person_cannot_be_replaced_or_erased(row: TicketDayMember, held: Ticket) -> None:
    TicketDayMember.objects.filter(pk=row.pk).update(state=State.CONFIRMED, full_name="", email="", code=None)
    row.refresh_from_db()

    with pytest.raises(DayMemberConfirmedError):
        service.set_person(held, "Ada", "ada@example.org")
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
    other = signing.dumps([str(row.pk), row.generation], salt="other")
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
    assert (row.state, row.erased_reason, row.generation) == (State.ERASED, reason, 1)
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


def test_erase_by_token_checks_the_generation_again_under_the_lock(row: TicketDayMember, held: Ticket) -> None:
    stale = TicketDayMember.objects.get(pk=row.pk)
    token = service.make_token(stale)
    service.set_person(held, "Ada", "ada@example.org")

    with mock.patch.object(service, "resolve_token", return_value=stale):
        assert service.erase_by_token(token) is None

    assert TicketDayMember.objects.get(pk=row.pk).full_name == "Ada"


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
    second = _ticket(event, member_user, event_ticket_tier)

    for ticket in (held, second):
        with pytest.raises(DayMemberDeclinedError):
            service.set_person(ticket, NAME, f" {EMAIL.upper()} ")
    assert service.is_declined(member_user.pk, event.pk, EMAIL.lower())
    assert not service.is_declined(public_user.pk, event.pk, EMAIL)
    assert not service.is_declined(member_user.pk, public_event.pk, EMAIL)
    other = service.set_person(_ticket(event, public_user, event_ticket_tier), NAME, EMAIL)
    assert other[0].email == EMAIL
    # The list of declined addresses survives a new person on the same ticket.
    assert len(service.set_person(held, "Ada", "ada@example.org")[0].declined_email_hashes) == 1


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


def test_erase_due_follows_a_moved_event_date(row: TicketDayMember, event: Event) -> None:
    now = timezone.now()
    _end_event(event, 47, now)
    _end_event(event, -24, now)
    assert service.erase_due(now) == []

    _end_event(event, 47, now)
    assert service.erase_due(now) == [row.pk]


def test_erase_due_erases_a_cancelled_ticket_at_once_but_keeps_the_declined_hashes(
    row: TicketDayMember, held: Ticket
) -> None:
    service.erase(row, Reason.PERSON)
    service.set_person(held, "Ada", "ada@example.org")
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.CANCELLED)

    assert service.erase_due(timezone.now()) == [row.pk]

    stored = TicketDayMember.objects.get(pk=row.pk)
    assert (stored.erased_reason, stored.full_name, len(stored.declined_email_hashes)) == (Reason.CANCELLED, "", 1)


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
    other, _ = service.set_person(_ticket(public_event, public_user, tier), "Ada", "ada@example.org")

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
