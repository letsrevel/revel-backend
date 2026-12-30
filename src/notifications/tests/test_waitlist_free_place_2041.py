"""The "free place" waitlist notice after a delete, and its text (#2041)."""

import concurrent.futures
import threading
import typing as t
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pytest_django import DjangoCaptureOnCommitCallbacks

from accounts.models import RevelUser
from events.models import Event, EventRSVP, EventWaitList, Ticket, TicketTier, WaitlistOffer
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import get_template
from notifications.signals.waitlist import (
    _check_and_notify_waitlist,
    collect_places_before_delete,
    handle_deletion_waitlist,
)
from notifications.tests.test_waitlist_rsvp_signals import _free, _limit, _take_places

pytestmark = pytest.mark.django_db

KINDS = pytest.mark.parametrize("tickets", [False, True], ids=["rsvp", "ticket"])


@pytest.fixture
def send() -> t.Iterator[MagicMock]:
    with patch("notifications.signals.waitlist.notification_requested.send") as mock:
        yield mock


def _notices(send: MagicMock) -> list[tuple[RevelUser, str, int]]:
    return [
        (call.kwargs["user"], call.kwargs["context"]["event_id"], call.kwargs["context"]["spots_available"])
        for call in send.call_args_list
        if call.kwargs["notification_type"] == NotificationType.WAITLIST_SPOT_AVAILABLE
    ]


def _model(tickets: bool) -> type[Ticket] | type[EventRSVP]:
    return Ticket if tickets else EventRSVP


@KINDS
def test_delete_on_an_event_that_was_not_full_sends_nothing(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    _limit(public_event, 3, None, tickets=tickets)
    first, _second = _take_places(public_event, [member_user, nonmember_user])
    EventWaitList.objects.create(event=public_event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        first.delete()

    assert _notices(send) == []


@pytest.mark.parametrize(
    ("tickets", "status"),
    [(False, EventRSVP.RsvpStatus.NO), (False, EventRSVP.RsvpStatus.MAYBE), (True, Ticket.TicketStatus.CANCELLED)],
    ids=["no", "maybe", "cancelled"],
)
def test_delete_of_a_row_that_took_no_place_sends_nothing(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    status: str,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    _limit(public_event, 2, None, tickets=tickets)
    _take_places(public_event, [member_user])
    row: Ticket | EventRSVP
    if tickets:
        row = Ticket.objects.create(
            guest_name="Guest",
            event=public_event,
            user=nonmember_user,
            tier=TicketTier.objects.get(event=public_event, name="Free"),
            status=status,
        )
    else:
        row = EventRSVP.objects.create(event=public_event, user=nonmember_user, status=status)
    EventWaitList.objects.create(event=public_event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        row.delete()

    assert _notices(send) == []


@KINDS
def test_delete_of_a_place_on_a_full_event_sends_one_notice(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    _limit(public_event, 2, None, tickets=tickets)
    first, _second = _take_places(public_event, [member_user, nonmember_user])
    EventWaitList.objects.create(event=public_event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        first.delete()

    assert _notices(send) == [(regular_user, str(public_event.id), 1)]


@KINDS
def test_queryset_delete_sends_one_notice_to_each_waiting_person(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    django_user_model: type[RevelUser],
    tickets: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    _limit(public_event, 2, None, tickets=tickets)
    _take_places(public_event, [member_user, nonmember_user])
    second = django_user_model.objects.create_user(username="second", email="second@example.com", password="pass")
    for user in (regular_user, second):
        EventWaitList.objects.create(event=public_event, user=user)

    with django_capture_on_commit_callbacks(execute=True):
        _model(tickets).objects.filter(event=public_event).delete()

    event_id = str(public_event.id)
    assert _notices(send) == [(regular_user, event_id, 2), (second, event_id, 2)]


@KINDS
def test_delete_of_the_other_kind_of_row_sends_nothing(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    """An RSVP takes no place on a ticketed event, and a ticket takes none on an RSVP event."""
    _limit(public_event, 2, None, tickets=tickets)
    _take_places(public_event, [member_user])
    other: Ticket | EventRSVP
    if tickets:
        other = EventRSVP.objects.create(event=public_event, user=nonmember_user, status=EventRSVP.RsvpStatus.YES)
    else:
        tier = TicketTier.objects.create(
            event=public_event, name="Other", price=0, payment_method=TicketTier.PaymentMethod.FREE
        )
        other = Ticket.objects.create(
            guest_name="Guest", event=public_event, user=nonmember_user, tier=tier, status=Ticket.TicketStatus.ACTIVE
        )
    EventWaitList.objects.create(event=public_event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        other.delete()

    assert _notices(send) == []


@KINDS
def test_delete_of_a_full_event_sends_nothing_and_logs_no_error(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _limit(public_event, 2, None, tickets=tickets)
    _take_places(public_event, [member_user, nonmember_user])
    EventWaitList.objects.create(event=public_event, user=regular_user)

    with patch("common.utils.logger.error") as log_error:
        with django_capture_on_commit_callbacks(execute=True):
            public_event.delete()

    assert _notices(send) == []
    log_error.assert_not_called()
    assert [record for record in caplog.records if record.levelname == "ERROR"] == []


@pytest.mark.parametrize("kinds", [(False, False), (True, True), (True, False)], ids=["rsvps", "tickets", "both"])
def test_user_delete_sends_one_notice_for_each_full_event(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    kinds: tuple[bool, bool],
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    second = Event.objects.create(
        organization=public_event.organization,
        name="Second",
        slug="second",
        status=public_event.status,
        start=public_event.start,
        end=public_event.end,
    )
    events = [public_event, second]
    for event, tickets in zip(events, kinds):
        _limit(event, 1, None, tickets=tickets)
        _take_places(event, [member_user])
        EventWaitList.objects.create(event=event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        member_user.delete()

    assert sorted(_notices(send), key=lambda n: n[1]) == sorted(
        [(regular_user, str(event.id), 1) for event in events], key=lambda n: n[1]
    )


@KINDS
@pytest.mark.parametrize("cascade", [False, True], ids=["queryset", "user"])
def test_one_query_for_any_number_of_rows_and_events(
    public_event: Event, member_user: RevelUser, regular_user: RevelUser, tickets: bool, cascade: bool
) -> None:
    """The delete counts once, also when each row is on another event, and does not run the origin queryset."""

    def measure(number: int) -> int:
        events = [
            Event.objects.create(
                organization=public_event.organization,
                name=f"Event {number}-{index}",
                slug=f"event-{number}-{index}",
                status=public_event.status,
                start=public_event.start,
                end=public_event.end,
            )
            for index in range(number)
        ]
        for event in events:
            _limit(event, 1, None, tickets=tickets)
            _take_places(event, [member_user])
        queryset = _model(tickets).objects.filter(event__in=events)
        origin = member_user if cascade else queryset.all()
        rows = t.cast(list[Ticket | EventRSVP], list(queryset))
        with CaptureQueriesContext(connection) as queries:
            for row in rows:
                collect_places_before_delete(_model(tickets), row, origin=origin)
            for row in rows:
                handle_deletion_waitlist(_model(tickets), row, origin=origin)
        assert getattr(origin, "_result_cache", None) is None
        return len(queries)

    assert (measure(1), measure(4)) == (1, 1)


@KINDS
def test_separate_deletes_in_one_transaction_send_one_notice(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    """The event page of the admin deletes the selected RSVPs one by one."""
    _limit(public_event, 2, None, tickets=tickets)
    places = _take_places(public_event, [member_user, nonmember_user])
    EventWaitList.objects.create(event=public_event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        for place in places:
            place.delete()

    assert _notices(send) == [(regular_user, str(public_event.id), 2)]


@pytest.mark.parametrize("status", [Ticket.TicketStatus.PENDING, Ticket.TicketStatus.CHECKED_IN])
def test_a_pending_or_checked_in_ticket_takes_a_place(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    status: str,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    _limit(public_event, 1, None, tickets=True)
    _take_places(public_event, [member_user])
    Ticket.objects.filter(event=public_event).update(status=status)
    EventWaitList.objects.create(event=public_event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        Ticket.objects.filter(event=public_event).delete()

    assert _notices(send) == [(regular_user, str(public_event.id), 1)]


@pytest.mark.parametrize(
    ("tickets", "status", "told"),
    [
        (False, EventRSVP.RsvpStatus.NO, False),
        (False, EventRSVP.RsvpStatus.YES, True),
        (True, Ticket.TicketStatus.CANCELLED, False),
        (True, Ticket.TicketStatus.PENDING, True),
    ],
)
def test_the_rows_that_stay_count_by_their_status(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    status: str,
    told: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    """Two places and two rows: the event was full only when the row that stays takes a place."""
    _limit(public_event, 2, None, tickets=tickets)
    gone, stays = _take_places(public_event, [member_user, nonmember_user])
    _model(tickets).objects.filter(pk=stays.pk).update(status=status)
    EventWaitList.objects.create(event=public_event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        gone.delete()

    assert _notices(send) == ([(regular_user, str(public_event.id), 1)] if told else [])


@KINDS
@pytest.mark.parametrize("path", ["status", "delete"])
@pytest.mark.parametrize(
    ("taken", "offer", "told"),
    [
        (1, {}, True),
        (2, {}, False),
        (1, {"is_cutoff_batch": True}, False),
        (1, {"expires_at": datetime(2020, 1, 1, tzinfo=UTC)}, False),
        (1, {"status": WaitlistOffer.WaitlistOfferStatus.CLAIMED}, False),
    ],
    ids=["offer-fills-the-event", "offer-takes-the-freed-place", "cutoff-offer", "past-offer", "claimed-offer"],
)
def test_a_running_offer_keeps_its_place(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    django_user_model: type[RevelUser],
    tickets: bool,
    path: str,
    taken: int,
    offer: dict[str, t.Any],
    told: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    """The event has two places. Full means the same as in the checkout: an offer counts as a taken place."""
    _limit(public_event, 2, None, tickets=tickets)
    first = _take_places(public_event, [member_user, nonmember_user][:taken])[0]
    EventWaitList.objects.create(event=public_event, user=regular_user)
    WaitlistOffer.objects.create(
        event=public_event,
        user=django_user_model.objects.create_user(username="offered", email="offered@example.com", password="pass"),
        batch_id=uuid.uuid4(),
        **{"expires_at": timezone.now() + timedelta(hours=1), **offer},
    )

    with django_capture_on_commit_callbacks(execute=True):
        _free(first, path)

    assert _notices(send) == ([(regular_user, str(public_event.id), 1)] if told else [])


@KINDS
def test_a_delete_that_is_tried_again_after_a_rollback_sends_the_notice(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    """The two tries share one queryset as the origin of the delete."""
    _limit(public_event, 1, None, tickets=tickets)
    _take_places(public_event, [member_user])
    EventWaitList.objects.create(event=public_event, user=regular_user)
    rows = _model(tickets).objects.filter(event=public_event)

    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError, match="rolled back"), transaction.atomic():
            rows.delete()
            raise RuntimeError("rolled back")
        rows.delete()

    assert _notices(send) == [(regular_user, str(public_event.id), 1)]


SELECTED = "you've been selected from the waitlist."
NOT_RESERVED = "the spot is not reserved for you: the first person to take it gets it."


@pytest.mark.parametrize(
    ("extra", "present", "absent"),
    [
        ({}, [NOT_RESERVED, "view event"], ["you've been selected", "claim your spot"]),
        ({"offer_id": "offer"}, [SELECTED, "claim your spot"], ["not reserved", "view event"]),
        (
            {"offer_id": "offer", "is_cutoff_batch": True},
            ["opened to everyone", "claim your spot"],
            ["not reserved", "you've been selected"],
        ),
    ],
    ids=["free-place", "offer", "cutoff"],
)
def test_the_text_tells_a_free_place_from_an_offer(
    regular_user: RevelUser, extra: dict[str, t.Any], present: list[str], absent: list[str]
) -> None:
    notification = Notification.objects.create(
        user=regular_user,
        notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE,
        context={"event_name": "Picnic", "event_url": "https://example.com/events/1", **extra},
    )
    template = get_template(NotificationType.WAITLIST_SPOT_AVAILABLE)
    bodies = {
        "in_app": template.get_in_app_body(notification),
        "telegram": template.get_telegram_body(notification),
        "txt": template.get_email_text_body(notification),
        "html": template.get_email_html_body(notification) or "",
    }

    for channel, body in bodies.items():
        text = body.lower()
        for expected in present:
            assert expected in text, (channel, expected)
        for unexpected in absent:
            assert unexpected not in text, (channel, unexpected)


@KINDS
@pytest.mark.parametrize(("capacity", "told"), [(2, True), (3, False)], ids=["full", "not-full"])
def test_a_user_deleted_with_their_place_and_their_offer(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    capacity: int,
    told: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    """The offer that the cascade removes was a taken place too. A first try that rolls back does not count twice."""
    _limit(public_event, capacity, None, tickets=tickets)
    _take_places(public_event, [member_user])
    EventWaitList.objects.create(event=public_event, user=regular_user)
    WaitlistOffer.objects.create(
        event=public_event, user=member_user, expires_at=timezone.now() + timedelta(hours=1), batch_id=uuid.uuid4()
    )
    user = RevelUser.objects.filter(pk=member_user.pk)

    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError, match="rolled back"), transaction.atomic():
            user.delete()
            raise RuntimeError("rolled back")
        user.delete()

    assert _notices(send) == ([(regular_user, str(public_event.id), 2)] if told else [])


@pytest.mark.django_db(transaction=True)
@KINDS
def test_two_deletes_at_the_same_time_do_not_hide_the_full_event(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    send: MagicMock,
) -> None:
    """Real transactions: each thread deletes one place, and both commit before either one checks."""
    _limit(public_event, 2, None, tickets=tickets)
    places = _take_places(public_event, [member_user, nonmember_user])
    EventWaitList.objects.create(event=public_event, user=regular_user)
    deleted, committed = threading.Barrier(2), threading.Barrier(2)

    def check(event_id: t.Any, old_count: int) -> None:
        committed.wait(timeout=20)
        _check_and_notify_waitlist(event_id, old_count)

    def run(place: Ticket | EventRSVP) -> None:
        try:
            with transaction.atomic():
                place.delete()
                deleted.wait(timeout=20)
        finally:
            connection.close()

    with (
        patch("notifications.signals.waitlist._check_and_notify_waitlist", check),
        patch("events.tasks.attendees.build_attendee_visibility_flags"),
        concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
    ):
        list(pool.map(run, places))

    assert (regular_user, str(public_event.id), 2) in _notices(send)
