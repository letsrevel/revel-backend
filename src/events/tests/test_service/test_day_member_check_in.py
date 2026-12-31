"""Door rules, grant hooks and erasure of a ticket for another person (#2072)."""

# ruff: noqa: F811  (the imported fixtures are the test parameters)

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.http import Http404
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import GlobalBan, RevelUser
from events.day_member_errors import (
    DayMemberConfirmedError,
    DayMemberConfirmPersonError,
    DayMemberMissingError,
    DayMemberNotInformedError,
)
from events.models import (
    Blacklist,
    CheckboxAcceptance,
    Event,
    MembershipRecord,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationUserNote,
    Ticket,
    TicketDayMember,
    TicketTier,
)
from events.service import (
    check_in_service,
    day_member_email,
    day_member_service,
    day_membership_service,
    member_scan_service,
    reservation_release,
    ticket_service,
)
from events.tests.day_member_door_helpers import (  # noqa: F401  (fixtures)
    EMAIL,
    EVENT_RULE,
    NAME,
    QUEUE,
    TIER_RULE,
    buyer,
    day_member_tier,
    door_event,
    make_ticket,
    own_code,
    person_ticket,
    row_of,
    tier,
    written_state,
)

pytestmark = pytest.mark.django_db

State = TicketDayMember.State
Reason = TicketDayMember.ErasedReason
Status = Ticket.TicketStatus
Method = MembershipRecord.AcceptanceMethod
Make = t.Callable[..., Ticket]


def _check_in(ticket: Ticket, by: RevelUser, **kwargs: t.Any) -> Ticket:
    kwargs.setdefault("show_person", True)
    return check_in_service.check_in_ticket(ticket.event, ticket.pk, by, **kwargs)


# --- Grant hooks ---


@pytest.mark.parametrize("target", [Status.ACTIVE, Status.CHECKED_IN])
def test_a_person_ticket_never_gives_the_buyer_a_membership(person_ticket: Make, target: str) -> None:
    ticket = person_ticket(Status.PENDING, emailed=False)
    with patch(QUEUE) as queue:
        ticket.status = target
        ticket.save(update_fields=["status"])

    assert not MembershipRecord.objects.exists()
    if target == Status.ACTIVE:
        queue.assert_called_once_with([ticket])
    else:
        queue.assert_not_called()


def test_the_own_ticket_of_the_buyer_still_grants(make_ticket: Make, buyer: RevelUser) -> None:
    ticket = make_ticket(Status.PENDING)
    with patch(QUEUE) as queue:
        ticket.status = Status.ACTIVE
        ticket.save(update_fields=["status"])

    assert MembershipRecord.objects.get().user_id == buyer.pk
    queue.assert_not_called()


def test_the_offline_confirm_queues_the_email_and_writes_no_entry(person_ticket: Make) -> None:
    ticket = person_ticket(Status.PENDING, emailed=False)
    with patch(QUEUE) as queue:
        ticket_service.confirm_ticket_payment(ticket)

    assert queue.call_count == 1
    assert not MembershipRecord.objects.exists()


def test_bulk_issue_skips_the_person_tickets(person_ticket: Make, make_ticket: Make, buyer: RevelUser) -> None:
    mine, theirs = make_ticket(), person_ticket(emailed=False)
    with patch(QUEUE) as queue:
        day_membership_service.on_tickets_issued([mine, theirs])

    assert [r.ticket_id for r in MembershipRecord.objects.all()] == [mine.pk]
    queue.assert_called_once_with([theirs])


def test_bulk_issue_of_persons_only_writes_nothing(person_ticket: Make) -> None:
    tickets = [person_ticket(emailed=False), person_ticket(emailed=False, email="b@example.org")]
    with patch(QUEUE) as queue:
        day_membership_service.on_tickets_issued(tickets)

    assert not MembershipRecord.objects.exists()
    queue.assert_called_once_with(tickets)


def test_bulk_issue_costs_the_same_for_one_and_three_persons(person_ticket: Make) -> None:
    def count(emails: list[str]) -> int:
        tickets = list(Ticket.objects.filter(pk__in=[person_ticket(emailed=False, email=e).pk for e in emails]))
        with patch(QUEUE), CaptureQueriesContext(connection) as ctx:
            day_membership_service.on_tickets_issued(tickets)
        return len(ctx.captured_queries)

    assert count(["a@example.org"]) == count(["b@example.org", "c@example.org", "d@example.org"])


@pytest.mark.parametrize(("target", "queries"), [(Status.ACTIVE, 0), (Status.CANCELLED, 1)])
def test_a_tier_that_grants_nothing_costs_at_most_the_look_for_a_person(
    door_event: Event, make_ticket: Make, tier: TicketTier, target: str, queries: int
) -> None:
    TicketTier.objects.filter(pk=tier.pk).update(grants_membership_tier=None)
    ticket = Ticket.objects.select_related("tier").get(pk=make_ticket(Status.PENDING).pk)
    ticket.status = target
    with CaptureQueriesContext(connection) as ctx:
        day_membership_service.on_ticket_status_change(ticket, Status.PENDING)

    assert len(ctx.captured_queries) == queries


def test_a_tier_that_stopped_granting_still_erases_at_the_cancellation(person_ticket: Make, tier: TicketTier) -> None:
    ticket = person_ticket(emailed=False)
    TicketTier.objects.filter(pk=tier.pk).update(grants_membership_tier=None)
    fresh = Ticket.objects.select_related("tier").get(pk=ticket.pk)
    fresh.status = Status.CANCELLED
    fresh.save(update_fields=["status"])

    _assert_erased_as_cancelled(ticket)


# --- Erasure on cancel ---


def _assert_erased_as_cancelled(ticket: Ticket) -> None:
    row = row_of(ticket)
    assert (row.state, row.erased_reason, row.full_name, row.email, row.code) == (
        State.ERASED,
        Reason.CANCELLED,
        "",
        "",
        None,
    )


@pytest.mark.parametrize("status", [Status.PENDING, Status.ACTIVE])
def test_cancel_erases_a_person_who_got_no_email(person_ticket: Make, status: str) -> None:
    ticket = person_ticket(status, emailed=False)
    ticket = Ticket.objects.select_related("tier").get(pk=ticket.pk)  # the row is not loaded
    ticket.status = Status.CANCELLED
    ticket.save(update_fields=["status"])

    _assert_erased_as_cancelled(ticket)


def test_offline_refund_erases_the_person(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    ticket = person_ticket(emailed=False)
    ticket_service.mark_offline_ticket_refunded(ticket, cancelled_by=organization_owner_user)

    _assert_erased_as_cancelled(ticket)


def test_event_cancellation_erases_the_person(person_ticket: Make, door_event: Event) -> None:
    ticket = person_ticket(emailed=False)
    Event.objects.filter(pk=door_event.pk).update(status=Event.EventStatus.CANCELLED)

    reservation_release.cancel_ticket_of_cancelled_event(ticket.pk, cancelled_by=None)

    _assert_erased_as_cancelled(ticket)


def test_refund_after_the_check_in_keeps_the_entry(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    ticket = person_ticket()
    checked_in = _check_in(ticket, organization_owner_user, confirm_person=True)
    checked_in.status = Status.CANCELLED
    checked_in.save(update_fields=["status"])

    assert MembershipRecord.objects.get().ended_reason is None
    assert row_of(ticket).state == State.CONFIRMED


# --- Door rules ---


def test_own_code_writes_the_entry_of_the_person(
    person_ticket: Make, make_ticket: Make, buyer: RevelUser, organization_owner_user: RevelUser, tier: TicketTier
) -> None:
    acceptance = CheckboxAcceptance.objects.create(
        user=buyer,
        event=tier.event,
        answers=[
            {
                "scope": "event",
                "event_id": str(tier.event_id),
                "tier_id": None,
                "tier_name": None,
                "text": "Only the buyer accepted this.",
                "required": True,
                "accepted": True,
            }
        ],
        answered_at=timezone.now(),
    )
    ticket = person_ticket(checkbox_acceptance=acceptance)
    row = row_of(ticket)

    code = row.code
    result = _check_in(ticket, organization_owner_user, code=f"guest:{code}")

    record = MembershipRecord.objects.get()
    assert (record.user, record.full_name, record.email) == (None, NAME, EMAIL)
    assert (record.kind, record.source, record.ticket_id) == ("temporary", "ticket", ticket.pk)
    assert record.tier_id == tier.grants_membership_tier_id
    assert (record.valid_from, record.valid_until) == (tier.event.start, tier.event.end)
    assert record.event_id == ticket.event_id
    assert record.accepted_at == result.checked_in_at
    assert record.acceptance_method == Method.CHECK_IN
    assert record.questionnaire_submission is None
    assert [(e["text"], e["accepted_via"]) for e in record.accepted_checkboxes] == [
        (EVENT_RULE, "check_in"),
        (TIER_RULE, "check_in"),
    ]
    row.refresh_from_db()
    assert (row.state, row.full_name, row.email, row.code) == (State.CONFIRMED, "", "", code)
    person = result.door_day_member  # type: ignore[attr-defined]
    assert (person.state.value, person.full_name, person.informed, person.banned) == ("confirmed", NAME, True, False)
    assert result.membership.tier_name == "Day Member"  # type: ignore[attr-defined]


def test_buyers_copy_asks_staff_first(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    ticket = person_ticket()
    before = written_state(ticket)

    with pytest.raises(DayMemberConfirmPersonError) as error:
        _check_in(ticket, organization_owner_user, code=str(ticket.pk))

    assert (error.value.full_name, error.value.organization_name) == (NAME, "Org")
    assert error.value.texts == [EVENT_RULE, TIER_RULE]
    assert written_state(ticket) == before


def test_a_refusal_for_an_app_token_names_nobody(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    with pytest.raises(DayMemberConfirmPersonError) as error:
        _check_in(person_ticket(), organization_owner_user, show_person=False)

    assert (error.value.full_name, error.value.organization_name, error.value.texts) == ("", "", [])


def test_confirmed_by_staff_is_recorded_as_such(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    ticket = person_ticket()

    _check_in(ticket, organization_owner_user, confirm_person=True)

    record = MembershipRecord.objects.get()
    assert record.acceptance_method == Method.CHECK_IN_STAFF
    assert {e["accepted_via"] for e in record.accepted_checkboxes} == {"check_in_staff"}


def test_texts_edited_after_the_email_do_not_count(
    person_ticket: Make, tier: TicketTier, organization_owner_user: RevelUser
) -> None:
    ticket = person_ticket(emailed=False)
    day_member_email.queue_for_tickets([ticket])  # freezes the texts
    TicketDayMember.objects.filter(ticket=ticket).update(emailed_at=timezone.now())
    TicketTier.objects.filter(pk=tier.pk).update(checkboxes=[{"text": "Changed", "required": True}])
    Event.objects.filter(pk=tier.event_id).update(checkboxes=[])

    _check_in(Ticket.objects.get(pk=ticket.pk), organization_owner_user, confirm_person=True)

    assert [e["text"] for e in MembershipRecord.objects.get().accepted_checkboxes] == [EVENT_RULE, TIER_RULE]


@pytest.mark.parametrize("status", [Status.PENDING, Status.ACTIVE])
def test_a_person_without_the_email_is_refused(
    person_ticket: Make, organization_owner_user: RevelUser, status: str
) -> None:
    ticket = person_ticket(status, emailed=False)
    before = written_state(ticket)

    with pytest.raises(DayMemberNotInformedError):
        _check_in(ticket, organization_owner_user, code=own_code(ticket), confirm_person=True)

    assert written_state(ticket) == before  # a PENDING ticket stays unpaid


@pytest.mark.parametrize("emailed", [True, False])
def test_without_membership_lets_the_person_in_and_erases(
    person_ticket: Make, organization_owner_user: RevelUser, emailed: bool
) -> None:
    ticket = person_ticket(Status.PENDING, emailed=emailed)

    result = _check_in(ticket, organization_owner_user, without_membership=True)

    assert result.status == Status.CHECKED_IN
    assert not MembershipRecord.objects.exists()  # also none for the buyer on PENDING -> CHECKED_IN
    assert (row_of(ticket).erased_reason, row_of(ticket).email) == (Reason.ADMITTED_WITHOUT, "")
    person = result.door_day_member  # type: ignore[attr-defined]
    assert (person.state.value, person.full_name, person.informed) == ("missing", NAME, emailed)


def test_a_ticket_without_a_person_left_is_refused(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    ticket = person_ticket()
    day_member_service.erase_by_token(day_member_service.make_token(row_of(ticket)))
    before = written_state(ticket)

    with pytest.raises(DayMemberMissingError):
        _check_in(ticket, organization_owner_user, confirm_person=True)
    assert written_state(ticket) == before

    assert _check_in(ticket, organization_owner_user, without_membership=True).status == Status.CHECKED_IN
    assert not MembershipRecord.objects.exists()


def test_after_the_clean_up_the_ticket_checks_in_without_membership(
    person_ticket: Make, organization_owner_user: RevelUser, door_event: Event
) -> None:
    ticket = person_ticket()
    day_member_service.erase_due(timezone.now(), ignore_retention=True)
    Event.objects.filter(pk=door_event.pk).update(end=timezone.now() - timedelta(minutes=1))

    result = _check_in(Ticket.objects.get(pk=ticket.pk), organization_owner_user, force=True)

    assert result.status == Status.CHECKED_IN
    assert not MembershipRecord.objects.exists()
    assert result.door_day_member.state.value == "expired"  # type: ignore[attr-defined]


def test_tier_that_grants_nothing_any_more(
    person_ticket: Make, tier: TicketTier, organization_owner_user: RevelUser
) -> None:
    ticket = person_ticket()
    TicketTier.objects.filter(pk=tier.pk).update(grants_membership_tier=None)

    _check_in(ticket, organization_owner_user, confirm_person=True)

    assert not MembershipRecord.objects.exists()
    assert row_of(ticket).state == State.ERASED


def test_two_tickets_of_one_person_give_one_entry(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    first, second = person_ticket(), person_ticket(email=EMAIL.upper())

    for ticket in (first, second):
        result = _check_in(ticket, organization_owner_user, confirm_person=True)

    assert MembershipRecord.objects.count() == 1
    assert row_of(second).state == State.CONFIRMED
    assert result.membership is not None  # type: ignore[attr-defined]


# --- The person's own code under the lock ---


def test_the_code_after_a_deletion_is_not_found(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    ticket = person_ticket()
    old = own_code(ticket)
    resolved = check_in_service.resolve_check_in_ticket_id(ticket.event, old)
    # The person deletes their data between the resolve and the lock.
    day_member_service.erase_by_token(day_member_service.make_token(row_of(ticket)))
    before = written_state(ticket)

    with pytest.raises(Http404):
        check_in_service.check_in_ticket(ticket.event, resolved, organization_owner_user, code=old)

    assert written_state(ticket) == before


def _first(sqls: list[str], *parts: str) -> int:
    return next(i for i, sql in enumerate(sqls) if all(part in sql for part in parts))


def test_check_in_and_link_take_the_same_lock_order(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    ticket, other = person_ticket(Status.PENDING), person_ticket(email="b@example.org")
    with CaptureQueriesContext(connection) as ctx:
        _check_in(ticket, organization_owner_user, confirm_person=True)
    sqls = [q["sql"] for q in ctx.captured_queries]

    order = [
        _first(sqls, 'FROM "events_tickettier"', "FOR UPDATE"),
        _first(sqls, 'FROM "events_ticket"', "FOR UPDATE"),
        _first(sqls, 'FROM "events_ticketdaymember"', "FOR UPDATE"),
        _first(sqls, 'FROM "events_event"', "FOR NO KEY UPDATE"),
        _first(sqls, 'INSERT INTO "events_membershiprecord"'),
        _first(sqls, "ticketnumbersequence", "FOR UPDATE"),
    ]
    assert order == sorted(order)

    with CaptureQueriesContext(connection) as ctx:
        day_member_service.erase_by_token(day_member_service.make_token(row_of(other)))
    sqls = [q["sql"] for q in ctx.captured_queries]
    assert _first(sqls, 'FROM "events_ticket"', "FOR UPDATE") < _first(
        sqls, 'FROM "events_ticketdaymember"', "FOR UPDATE"
    )


def test_the_link_after_the_check_in_is_refused(person_ticket: Make, organization_owner_user: RevelUser) -> None:
    ticket = person_ticket()
    token = day_member_service.make_token(row_of(ticket))
    _check_in(ticket, organization_owner_user, confirm_person=True)

    with pytest.raises(DayMemberConfirmedError):
        day_member_service.erase_by_token(token)


# --- Bans ---


def _ban_by_email(organization: Organization, user: RevelUser) -> None:
    Blacklist.objects.create(organization=organization, email=EMAIL.upper(), created_by=organization.owner)


def _ban_by_member(organization: Organization, user: RevelUser) -> None:
    OrganizationMember.objects.create(
        organization=organization, user=user, status=OrganizationMember.MembershipStatus.BANNED
    )


def _ban_by_account_entry(organization: Organization, user: RevelUser) -> None:
    # An entry that holds the account only, not the address.
    Blacklist.objects.bulk_create([Blacklist(organization=organization, user=user, created_by=organization.owner)])


def _ban_globally(organization: Organization, user: RevelUser) -> None:
    GlobalBan.objects.create(ban_type=GlobalBan.BanType.EMAIL, value=EMAIL)


@pytest.mark.parametrize("ban", [_ban_by_email, _ban_by_member, _ban_by_account_entry, _ban_globally])
def test_a_banned_person_comes_in_without_membership(
    person_ticket: Make,
    organization: Organization,
    organization_owner_user: RevelUser,
    django_user_model: type[RevelUser],
    ban: t.Callable[[Organization, RevelUser], None],
) -> None:
    ticket = person_ticket()
    account = django_user_model.objects.create_user(username="ada", email=EMAIL, password="pass", email_verified=True)
    ban(organization, account)

    result = _check_in(ticket, organization_owner_user, confirm_person=True)

    assert result.status == Status.CHECKED_IN
    assert not MembershipRecord.objects.exists()
    assert row_of(ticket).state == State.ERASED
    assert result.door_day_member.banned is True  # type: ignore[attr-defined]


def test_an_unverified_account_bans_nobody(
    person_ticket: Make,
    organization: Organization,
    organization_owner_user: RevelUser,
    django_user_model: type[RevelUser],
) -> None:
    ticket = person_ticket()
    account = django_user_model.objects.create_user(username="ada", email=EMAIL, password="pass")
    _ban_by_member(organization, account)

    _check_in(ticket, organization_owner_user, confirm_person=True)

    assert MembershipRecord.objects.count() == 1


def test_a_similar_name_only_tells_staff(
    person_ticket: Make, organization: Organization, organization_owner_user: RevelUser
) -> None:
    Blacklist.objects.create(
        organization=organization, first_name="Ada", last_name="Person", created_by=organization.owner
    )

    result = _check_in(person_ticket(), organization_owner_user, confirm_person=True)

    person = result.door_day_member  # type: ignore[attr-defined]
    assert (person.name_check, person.banned) == (True, False)
    assert MembershipRecord.objects.count() == 1


# --- Nothing about the buyer ---


@pytest.mark.parametrize("without_membership", [False, True])
def test_the_door_shows_nothing_about_the_buyer(
    person_ticket: Make,
    organization: Organization,
    organization_owner_user: RevelUser,
    buyer: RevelUser,
    without_membership: bool,
) -> None:
    standard = MembershipTier.objects.standard().filter(organization=organization).first()
    ticket = person_ticket()
    OrganizationMember.objects.create(organization=organization, user=buyer, tier=standard)
    OrganizationUserNote.objects.create(organization=organization, user=buyer, body="About the buyer")
    Blacklist.objects.create(organization=organization, email=buyer.email, created_by=organization.owner)

    result = _check_in(
        ticket,
        organization_owner_user,
        include_note=True,
        confirm_person=True,
        without_membership=without_membership,
    )

    assert result.private_note is None  # type: ignore[attr-defined]
    assert result.holder_banned is False  # type: ignore[attr-defined]
    if without_membership:
        assert result.membership is None  # type: ignore[attr-defined]
    else:
        assert result.membership.kind == "temporary"  # type: ignore[attr-defined]


# --- Member card ---


def test_a_card_never_checks_in_the_ticket_of_another_person(
    person_ticket: Make,
    make_ticket: Make,
    organization: Organization,
    organization_owner_user: RevelUser,
    buyer: RevelUser,
    door_event: Event,
) -> None:
    standard = MembershipTier.objects.standard().filter(organization=organization).first()
    member = OrganizationMember.objects.create(organization=organization, user=buyer, tier=standard)
    theirs = person_ticket()
    code = f"member:{member.pk}"

    result = member_scan_service.scan_member_code(door_event, code, organization_owner_user)
    assert (result.tickets, result.checked_in) == ([], None)

    mine = make_ticket()
    result = member_scan_service.scan_member_code(door_event, code, organization_owner_user)
    assert result.checked_in is not None and result.checked_in.pk == mine.pk
    assert Ticket.objects.get(pk=theirs.pk).status == Status.ACTIVE
