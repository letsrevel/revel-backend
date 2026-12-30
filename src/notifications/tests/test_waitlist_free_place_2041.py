"""The "free place" waitlist notice after a delete, and its text (#2041)."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from pytest_django import DjangoCaptureOnCommitCallbacks

from accounts.models import RevelUser
from events.models import Event, EventRSVP, EventWaitList, Ticket, TicketTier
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import get_template
from notifications.signals.waitlist import handle_rsvp_deletion_waitlist, handle_ticket_deletion_waitlist
from notifications.tests.test_waitlist_rsvp_signals import _limit, _take_places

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


@KINDS
def test_user_delete_sends_one_notice_for_each_full_event(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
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
    for event in events:
        _limit(event, 1, None, tickets=tickets)
        _take_places(event, [member_user])
        EventWaitList.objects.create(event=event, user=regular_user)

    with django_capture_on_commit_callbacks(execute=True):
        member_user.delete()

    assert sorted(_notices(send), key=lambda n: n[1]) == sorted(
        [(regular_user, str(event.id), 1) for event in events], key=lambda n: n[1]
    )


@KINDS
def test_the_delete_receiver_adds_no_query_and_does_not_evaluate_the_origin(
    public_event: Event,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    tickets: bool,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    _limit(public_event, 3, None, tickets=tickets)
    _take_places(public_event, [member_user, nonmember_user, regular_user])
    model = _model(tickets)
    tier_rows = list(Ticket.objects.filter(event=public_event))
    rsvp_rows = list(EventRSVP.objects.filter(event=public_event))
    origin = model.objects.filter(event=public_event)

    with (
        patch("notifications.signals.waitlist._check_and_notify_waitlist") as check,
        django_capture_on_commit_callbacks(execute=True),
    ):
        with CaptureQueriesContext(connection) as queries:
            for ticket in tier_rows:
                handle_ticket_deletion_waitlist(Ticket, ticket, origin=origin)
            for rsvp in rsvp_rows:
                handle_rsvp_deletion_waitlist(EventRSVP, rsvp, origin=origin)

    assert len(tier_rows) + len(rsvp_rows) == 3
    assert len(queries) == 0
    assert origin._result_cache is None
    check.assert_called_once_with(public_event.pk, freed=3, freed_tickets=tickets)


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
