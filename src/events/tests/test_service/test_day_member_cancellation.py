"""Cancellation of a ticket that another person would use (#2072): one email, then no data."""

# ruff: noqa: F811  (the imported fixtures are the test parameters)

import smtplib
import typing as t
from contextlib import AbstractContextManager
from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
import structlog
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.http import Http404
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.models import EmailLog, SiteSettings
from events.models import Event, Organization, Ticket, TicketDayMember, TicketTier
from events.service import (
    cancellation_service,
    check_in_service,
    day_member_cancellation,
    day_member_service,
    day_member_view,
    event_update_service,
    refund_service,
    reservation_release,
    ticket_service,
)
from events.tasks import (
    cancel_day_members_of_event,
    erase_unconfirmed_day_members,
    send_day_member_cancelled_email,
)
from events.tests.day_member_door_helpers import (  # noqa: F401  (fixtures)
    EMAIL,
    NAME,
    buyer,
    day_member_tier,
    door_event,
    make_ticket,
    own_code,
    person_ticket,
    row_of,
    tier,
)
from notifications.models import EmailSuppression
from notifications.service.email_policy import suppress

pytestmark = pytest.mark.django_db

State = TicketDayMember.State
Reason = TicketDayMember.ErasedReason
Status = Ticket.TicketStatus
Make = t.Callable[..., Ticket]
Capture = t.Callable[..., AbstractContextManager[list[t.Any]]]
CONTACT = "board@club.example.org"


@pytest.fixture(autouse=True)
def site(organization: Organization) -> None:
    settings = SiteSettings.get_solo()
    settings.live_emails = True
    settings.frontend_base_url = "https://revel.example.test"
    settings.save()
    organization.contact_email, organization.contact_email_verified = CONTACT, True
    organization.save()


def _later_event(door_event: Event) -> None:
    """The cancellation paths of a buyer need an event that has not started."""
    start = timezone.now() + timedelta(days=30)
    Event.objects.filter(pk=door_event.pk).update(start=start, end=start + timedelta(hours=5))


def _to_person() -> list[mail.EmailMultiAlternatives]:
    return [t.cast(mail.EmailMultiAlternatives, m) for m in mail.outbox if EMAIL in m.to]


def _stored_somewhere(value: str) -> list[str]:
    """Each text or JSON column of each table that holds the value."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.table_name, c.column_name FROM information_schema.columns c "
            "JOIN information_schema.tables t USING (table_schema, table_name) "
            "WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE' "
            "AND c.data_type IN ('text', 'character varying', 'jsonb', 'json', 'ARRAY')"
        )
        columns = cursor.fetchall()
        found = []
        for table, column in columns:
            cursor.execute(f'SELECT 1 FROM "{table}" WHERE "{column}"::text ILIKE %s LIMIT 1', [f"%{value}%"])
            if cursor.fetchone():
                found.append(f"{table}.{column}")
    return found


def _assert_gone(ticket: Ticket) -> None:
    row = row_of(ticket)
    assert (row.state, row.full_name, row.email, row.code) == (State.ERASED, "", "", None)
    assert _stored_somewhere(NAME) == []
    assert _stored_somewhere(EMAIL) == []


def _save_cancelled(ticket: Ticket, by: RevelUser) -> None:
    fresh = Ticket.objects.get(pk=ticket.pk)
    fresh.status = Status.CANCELLED
    fresh.save(update_fields=["status"])


def _offline_refund(ticket: Ticket, by: RevelUser) -> None:
    ticket_service.mark_offline_ticket_refunded(Ticket.objects.get(pk=ticket.pk), cancelled_by=by)


def _organizer_cancel(ticket: Ticket, by: RevelUser) -> None:
    refund_service.admin_cancel_ticket(
        Ticket.objects.get(pk=ticket.pk), cancelled_by=by, reason=None, refund_amount=None
    )


def _buyer_cancel(ticket: Ticket, by: RevelUser) -> None:
    TicketTier.objects.filter(pk=ticket.tier_id).update(allow_user_cancellation=True)
    _later_event(ticket.event)
    fresh = Ticket.objects.select_related("tier", "event").get(pk=ticket.pk)
    cancellation_service.cancel_ticket_by_user(fresh, ticket.user, "", timezone.now())


def _release(ticket: Ticket, by: RevelUser) -> None:
    reservation_release.cancel_ticket_of_cancelled_event(ticket.pk, cancelled_by=None)


def _cancel_event(ticket: Ticket, by: RevelUser) -> None:
    event_update_service.update_status(ticket.event, Event.EventStatus.CANCELLED)


def _cancel_event_with_refunds(ticket: Ticket, by: RevelUser) -> None:
    event_update_service.update_status(ticket.event, Event.EventStatus.CANCELLED, refund_tickets=True)


def _cancel_event_twice(ticket: Ticket, by: RevelUser) -> None:
    _cancel_event(ticket, by)
    _cancel_event_with_refunds(ticket, by)


@pytest.mark.parametrize(
    "cancel",
    [
        _save_cancelled,
        _offline_refund,
        _organizer_cancel,
        _buyer_cancel,
        _release,
        _cancel_event,
        _cancel_event_with_refunds,
        _cancel_event_twice,
    ],
)
def test_each_way_to_cancel_sends_one_email_and_keeps_nothing(
    person_ticket: Make,
    organization_owner_user: RevelUser,
    django_capture_on_commit_callbacks: Capture,
    cancel: t.Callable[[Ticket, RevelUser], None],
) -> None:
    ticket = person_ticket()

    with django_capture_on_commit_callbacks(execute=True):
        cancel(ticket, organization_owner_user)

    assert len(_to_person()) == 1
    _assert_gone(ticket)
    assert row_of(ticket).erased_reason == Reason.CANCELLED


@pytest.mark.parametrize(("status", "reason"), [(Status.ACTIVE, "ticket"), (Status.ACTIVE, "event")])
def test_email_content(
    person_ticket: Make, door_event: Event, django_capture_on_commit_callbacks: Capture, status: str, reason: str
) -> None:
    ticket = person_ticket(status)

    with structlog.testing.capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        if reason == "event":
            event_update_service.update_status(door_event, Event.EventStatus.CANCELLED)
        else:
            _save_cancelled(ticket, ticket.user)

    [message] = _to_person()
    organization = door_event.organization.name
    assert message.subject == "Your ticket for Door Event is cancelled"
    body = str(message.body)
    html = str(message.alternatives[0][0])
    intro = "is cancelled. Your ticket is not valid any more." if reason == "event" else "You cannot check in with it"
    for part in (
        intro,
        f"You did not become a member of {organization} through this ticket.",
        "We delete your name and email address",
        f"Contact {organization} ({CONTACT}).",
    ):
        assert part in body
        assert part in html
    assert "<strong>Door Event</strong>" in html
    assert "token=" not in body + html
    assert "guest:" not in body + html
    assert message.attachments == []
    assert message.extra_headers["List-Unsubscribe"] == f"<mailto:{CONTACT}>"
    assert not EmailLog.objects.filter(to=EMAIL).exists()
    dumped = repr(logs).casefold()
    for value in (EMAIL, NAME, "is cancelled"):
        assert value.casefold() not in dumped


def test_without_a_verified_contact_the_header_is_the_privacy_page(
    person_ticket: Make, organization: Organization, django_capture_on_commit_callbacks: Capture
) -> None:
    Organization.objects.filter(pk=organization.pk).update(contact_email_verified=False)
    SiteSettings.objects.update(support_email="")
    SiteSettings.get_solo().save()
    ticket = person_ticket()

    with django_capture_on_commit_callbacks(execute=True):
        _save_cancelled(ticket, ticket.user)

    [message] = _to_person()
    assert message.extra_headers["List-Unsubscribe"] == "<https://revel.example.test/legal/privacy>"


@pytest.mark.parametrize("status", [Status.PENDING, Status.ACTIVE])
@pytest.mark.parametrize("cancel", [_save_cancelled, _cancel_event])
def test_without_a_ticket_email_the_data_goes_at_once(
    person_ticket: Make,
    django_capture_on_commit_callbacks: Capture,
    status: str,
    cancel: t.Callable[[Ticket, RevelUser], None],
) -> None:
    ticket = person_ticket(status, emailed=False)

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        cancel(ticket, ticket.user)
    if cancel is _cancel_event:
        cancel_day_members_of_event(str(ticket.event_id))
    else:
        _assert_gone(ticket)  # in the transaction itself
    with django_capture_on_commit_callbacks(execute=True):
        for callback in callbacks:
            callback()

    assert _to_person() == []
    _assert_gone(ticket)


def test_a_checked_in_ticket_is_left_alone(
    person_ticket: Make, organization_owner_user: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    ticket = person_ticket()
    check_in_service.check_in_ticket(ticket.event, ticket.pk, organization_owner_user, confirm_person=True)

    with django_capture_on_commit_callbacks(execute=True):
        event_update_service.update_status(ticket.event, Event.EventStatus.CANCELLED)

    assert _to_person() == []
    assert row_of(ticket).state == State.CONFIRMED


def _cancel_without_tasks(ticket: Ticket, capture: Capture) -> None:
    """Cancel the ticket and lose the dispatch: the row stays in ``cancelled``."""
    with capture(execute=False):
        _save_cancelled(ticket, ticket.user)
    assert row_of(ticket).state == State.CANCELLED


def _send(row_id: object) -> None:
    send_day_member_cancelled_email.apply(args=(str(row_id),))


def test_suppressed_address_is_erased_without_a_send(
    person_ticket: Make, django_capture_on_commit_callbacks: Capture
) -> None:
    ticket = person_ticket()
    suppress(EMAIL, EmailSuppression.Reason.INVITATION_OPT_OUT, EmailSuppression.Source.ADMIN)

    with django_capture_on_commit_callbacks(execute=True):
        _save_cancelled(ticket, ticket.user)

    assert _to_person() == []
    row = row_of(ticket)
    assert (row.state, row.full_name, row.email) == (State.ERASED, "", "")


@pytest.fixture
def retries_run(settings: t.Any) -> None:
    """Let ``apply`` run the retries: with propagation on, the first ``Retry`` leaves the task."""
    settings.CELERY_TASK_EAGER_PROPAGATES = False


@pytest.mark.usefixtures("retries_run")
@pytest.mark.parametrize(("failures", "calls"), [(4, 4), (1, 2)])
def test_failed_send_is_retried_three_times_then_erased(
    person_ticket: Make, django_capture_on_commit_callbacks: Capture, failures: int, calls: int
) -> None:
    ticket = person_ticket()
    _cancel_without_tasks(ticket, django_capture_on_commit_callbacks)
    error = smtplib.SMTPRecipientsRefused({EMAIL: (550, f"no such user {EMAIL}".encode())})
    outcomes = [error] * failures + [1] * (4 - failures)

    with (
        structlog.testing.capture_logs() as logs,
        mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=outcomes) as send,
    ):
        _send(row_of(ticket).pk)

    assert send.call_count == calls
    _assert_gone(ticket)
    assert EMAIL not in repr(logs)


def test_a_duplicate_message_sends_once(person_ticket: Make, django_capture_on_commit_callbacks: Capture) -> None:
    ticket = person_ticket()
    _cancel_without_tasks(ticket, django_capture_on_commit_callbacks)
    row_id = row_of(ticket).pk

    _send(row_id)
    _send(row_id)

    assert len(_to_person()) == 1


def test_two_workers_that_read_the_row_send_once(
    person_ticket: Make, django_capture_on_commit_callbacks: Capture
) -> None:
    ticket = person_ticket()
    _cancel_without_tasks(ticket, django_capture_on_commit_callbacks)
    row_id = row_of(ticket).pk
    stale = [day_member_cancellation.row_to_email(str(row_id)) for _ in range(2)]
    render = day_member_cancellation.render_cancellation_email
    second_worker = iter([row_id])

    def render_while_another_worker_runs(row: TicketDayMember) -> t.Any:
        for pk in second_worker:  # once, between the claim and the send of the first worker
            _send(pk)
        return render(row)

    with (
        mock.patch.object(day_member_cancellation, "row_to_email", side_effect=stale),
        mock.patch.object(day_member_cancellation, "render_cancellation_email", render_while_another_worker_runs),
    ):
        _send(row_id)

    assert len(_to_person()) == 1


def test_email_is_in_the_language_of_the_buyer(
    person_ticket: Make, buyer: RevelUser, django_capture_on_commit_callbacks: Capture
) -> None:
    buyer.language = "de"
    buyer.save()
    ticket = person_ticket()
    _cancel_without_tasks(ticket, django_capture_on_commit_callbacks)
    used: list[str | None] = []
    render = day_member_cancellation.render_cancellation_email

    def record(row: TicketDayMember) -> t.Any:
        used.append(translation.get_language())
        return render(row)

    with translation.override("en"), mock.patch.object(day_member_cancellation, "render_cancellation_email", record):
        _send(row_of(ticket).pk)

    assert used == ["de"]


@pytest.mark.parametrize("crash", ["send", "erase"])
def test_a_crash_never_sends_twice_and_the_clean_up_erases(
    person_ticket: Make, django_capture_on_commit_callbacks: Capture, crash: str
) -> None:
    ticket = person_ticket()
    _cancel_without_tasks(ticket, django_capture_on_commit_callbacks)
    row_id = row_of(ticket).pk
    target = (
        "events.tasks.day_member_cancellation.send_email"  # the worker dies in the send
        if crash == "send"
        else "events.service.day_member_cancellation.erase_cancelled"  # it dies after the send
    )

    class Killed(BaseException):
        pass

    with mock.patch(target, side_effect=Killed), pytest.raises(Killed):
        send_day_member_cancelled_email(str(row_id))
    sent = len(_to_person())
    _send(row_id)  # the redelivery

    assert len(_to_person()) == sent == (0 if crash == "send" else 1)
    _age(ticket, minutes=61)
    assert erase_unconfirmed_day_members() == 1
    _assert_gone(ticket)


def _age(ticket: Ticket, minutes: int) -> None:
    TicketDayMember.objects.filter(ticket=ticket).update(updated_at=timezone.now() - timedelta(minutes=minutes))


def test_clean_up_erases_a_lost_email_after_an_hour_and_never_sends(
    person_ticket: Make, door_event: Event, django_capture_on_commit_callbacks: Capture
) -> None:
    _later_event(door_event)
    ticket = person_ticket()
    with (
        mock.patch.object(send_day_member_cancelled_email, "delay", side_effect=ConnectionError("broker")),
        django_capture_on_commit_callbacks(execute=True),
    ):
        _save_cancelled(ticket, ticket.user)

    _age(ticket, minutes=59)
    assert erase_unconfirmed_day_members() == 0
    assert row_of(ticket).state == State.CANCELLED
    _age(ticket, minutes=61)
    assert erase_unconfirmed_day_members() == 1

    assert _to_person() == []
    _assert_gone(ticket)


def test_clean_up_also_takes_a_row_of_an_event_that_was_opened_again(
    person_ticket: Make, door_event: Event, django_capture_on_commit_callbacks: Capture
) -> None:
    _later_event(door_event)
    ticket = person_ticket()
    with django_capture_on_commit_callbacks(execute=False):
        _cancel_event(ticket, ticket.user)
    day_member_cancellation.cancel_for_event(str(door_event.pk))
    Event.objects.filter(pk=door_event.pk).update(status=Event.EventStatus.OPEN)
    _age(ticket, minutes=61)

    call_command("erase_day_members", "--event", str(door_event.pk), stdout=StringIO())

    _assert_gone(ticket)


def test_an_event_opened_again_before_the_task_keeps_the_person(
    person_ticket: Make, door_event: Event, django_capture_on_commit_callbacks: Capture
) -> None:
    _later_event(door_event)
    ticket = person_ticket()
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        _cancel_event(ticket, ticket.user)
    Event.objects.filter(pk=door_event.pk).update(status=Event.EventStatus.OPEN)

    with django_capture_on_commit_callbacks(execute=True):
        for callback in callbacks:
            callback()

    assert _to_person() == []
    assert (row_of(ticket).state, row_of(ticket).full_name) == (State.WAITING, NAME)


def test_the_hourly_task_finishes_a_cancelled_event_whose_task_was_lost(
    person_ticket: Make, door_event: Event, django_capture_on_commit_callbacks: Capture
) -> None:
    _later_event(door_event)  # the clean-up after the event is far away
    ticket = person_ticket()
    with (
        mock.patch.object(cancel_day_members_of_event, "delay", side_effect=ConnectionError("broker")),
        django_capture_on_commit_callbacks(execute=True),
    ):
        _cancel_event(ticket, ticket.user)
    assert row_of(ticket).state == State.WAITING

    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            erase_unconfirmed_day_members()

    assert len(_to_person()) == 1
    _assert_gone(ticket)


def test_the_event_task_walks_every_chunk(person_ticket: Make, door_event: Event) -> None:
    tickets = [person_ticket(email=f"p{i}@example.org") for i in range(3)]
    Event.objects.filter(pk=door_event.pk).update(status=Event.EventStatus.CANCELLED)

    with mock.patch.object(day_member_cancellation, "_CHUNK", 2):
        assert day_member_cancellation.cancel_for_event(str(door_event.pk)) == 3
        assert day_member_cancellation.cancel_for_event(str(door_event.pk)) == 0

    assert {row_of(x).state for x in tickets} == {State.CANCELLED}


def test_deletion_by_link_before_the_send_means_no_email(
    person_ticket: Make, django_capture_on_commit_callbacks: Capture
) -> None:
    ticket = person_ticket()
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        _save_cancelled(ticket, ticket.user)

    day_member_service.erase_by_token(day_member_service.make_token(row_of(ticket)))
    assert row_of(ticket).erased_reason == Reason.PERSON
    assert _stored_somewhere(EMAIL) == []
    with django_capture_on_commit_callbacks(execute=True):
        for callback in callbacks:
            callback()

    assert _to_person() == []


def test_the_old_code_is_dead_right_after_the_transaction(
    person_ticket: Make, door_event: Event, django_capture_on_commit_callbacks: Capture
) -> None:
    ticket = person_ticket()
    code = own_code(ticket)

    _cancel_without_tasks(ticket, django_capture_on_commit_callbacks)

    with pytest.raises(Http404):
        check_in_service.resolve_check_in_ticket_id(door_event, code)


@pytest.mark.parametrize("without_membership", [False, True])
def test_a_cancelled_event_takes_no_check_in_before_the_task_ran(
    person_ticket: Make, door_event: Event, organization_owner_user: RevelUser, without_membership: bool
) -> None:
    ticket = person_ticket()
    code = own_code(ticket)
    event_update_service.update_status(door_event, Event.EventStatus.CANCELLED)
    door_event.refresh_from_db()
    ticket_id = check_in_service.resolve_check_in_ticket_id(door_event, code)

    with pytest.raises(HttpError) as refused:
        check_in_service.check_in_ticket(
            door_event,
            ticket_id,
            organization_owner_user,
            code=code,
            force=True,
            without_membership=without_membership,
        )

    assert refused.value.status_code == 400
    assert Ticket.objects.get(pk=ticket.pk).status == Status.ACTIVE


def test_buyer_and_staff_see_no_name_while_the_email_is_due(
    person_ticket: Make, door_event: Event, django_capture_on_commit_callbacks: Capture
) -> None:
    ticket, other = person_ticket(), person_ticket(email="other@example.org")
    _cancel_without_tasks(ticket, django_capture_on_commit_callbacks)
    Event.objects.filter(pk=door_event.pk).update(status=Event.EventStatus.CANCELLED)
    day_member_cancellation.cancel_for_event(str(door_event.pk))

    erased = person_ticket(email="third@example.org")
    day_member_service.erase(row_of(erased), Reason.CANCELLED)  # as after the send

    for held, state in ((ticket, "cancelled"), (other, "cancelled"), (erased, "cancelled")):
        fresh = Ticket.objects.select_related("day_member").get(pk=held.pk)
        seen = day_member_view.for_buyer(fresh)
        assert seen is not None
        assert (seen.state, seen.full_name, seen.email, seen.email_status) == (state, None, None, None)
        staff = day_member_view.for_staff_list(fresh)
        assert staff is not None
        assert (staff.state, staff.full_name) == ("missing", None)


def _locks(queries: CaptureQueriesContext) -> list[str]:
    tables = ('"events_ticket"', '"events_ticketdaymember"')
    return [
        table
        for q in queries.captured_queries
        if "FOR UPDATE" in q["sql"]
        for table in tables
        if f"FROM {table}" in q["sql"]
    ]


def test_lock_order_is_ticket_then_person(person_ticket: Make, door_event: Event) -> None:
    ticket = person_ticket()
    Event.objects.filter(pk=door_event.pk).update(status=Event.EventStatus.CANCELLED)

    with CaptureQueriesContext(connection) as walk:
        day_member_cancellation.cancel_for_event(str(door_event.pk))
    with CaptureQueriesContext(connection) as erasure:
        day_member_cancellation.erase_cancelled(row_of(ticket).pk, ticket.pk)

    expected = ['"events_ticket"', '"events_ticketdaymember"']
    assert _locks(walk) == expected
    assert _locks(erasure) == expected
