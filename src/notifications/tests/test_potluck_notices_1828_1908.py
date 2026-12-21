"""Potluck notices: an automatic release says UNCLAIMED once per item (#1828); a closed potluck stays silent (#1908)."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import RevelUser
from events.models import Event, EventRSVP, PotluckItem, Ticket
from events.service import potluck_service
from notifications.enums import NotificationType

pytestmark = pytest.mark.django_db

SIGNAL = "notifications.signals.potluck"


@pytest.fixture
def send() -> t.Iterator[MagicMock]:
    """Capture the notices; the recipient list is one fixed user so eligibility is not under test."""
    recipient = MagicMock()
    with (
        patch(f"{SIGNAL}.notification_requested.send") as send_mock,
        patch(f"{SIGNAL}.get_eligible_users_for_event_notification", return_value=[recipient]),
        patch(f"{SIGNAL}._build_potluck_context", return_value={}),
    ):
        yield send_mock


def _types(send: MagicMock) -> list[NotificationType]:
    """Potluck notice types only: an RSVP change sends its own, unrelated notice through the same signal."""
    types = [call.kwargs["notification_type"] for call in send.call_args_list]
    return [nt for nt in types if nt.value.startswith("potluck_item")]


def _holder(event: Event, user: RevelUser, items: int = 2) -> list[PotluckItem]:
    """``user`` holds ``items`` items and has only a YES RSVP (so setting it to NO releases them)."""
    EventRSVP.objects.create(event=event, user=user, status=EventRSVP.RsvpStatus.YES)
    return [
        PotluckItem.objects.create(event=event, name=f"Item {i}", item_type="food", assignee=user) for i in range(items)
    ]


# --- #1828: releasing claims -------------------------------------------------------------------------------------


def test_an_rsvp_change_to_no_sends_one_unclaimed_per_released_item(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    items = _holder(public_event, nonmember_user, items=3)
    send.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        EventRSVP.objects.filter(event=public_event, user=nonmember_user).get().delete()

    assert _types(send) == [NotificationType.POTLUCK_ITEM_UNCLAIMED] * 3
    assert not PotluckItem.objects.filter(pk__in=[i.pk for i in items], assignee__isnull=False).exists()


def test_a_status_save_to_no_releases_and_notifies(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    _holder(public_event, nonmember_user, items=2)
    rsvp = EventRSVP.objects.get(event=public_event, user=nonmember_user)
    send.reset_mock()

    rsvp.status = EventRSVP.RsvpStatus.NO
    with django_capture_on_commit_callbacks(execute=True):
        rsvp.save()

    assert _types(send) == [NotificationType.POTLUCK_ITEM_UNCLAIMED] * 2


def test_unclaim_user_potluck_items_notifies_once_per_item_and_returns_the_count(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    _holder(public_event, nonmember_user, items=2)
    PotluckItem.objects.create(event=public_event, name="Not mine", item_type="food")
    send.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        count = potluck_service.unclaim_user_potluck_items(public_event.id, nonmember_user.id)

    assert count == 2
    assert _types(send) == [NotificationType.POTLUCK_ITEM_UNCLAIMED] * 2


def test_deleting_an_event_with_claimed_items_sends_no_unclaimed_notice(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    """Smoke test: the cascade releases claims through the RSVP/ticket delete signals.

    The guard itself is covered by ``test_an_item_deleted_before_commit_sends_no_unclaimed_notice``.
    """
    _holder(public_event, nonmember_user, items=2)
    tier = public_event.ticket_tiers.first()
    assert tier is not None
    Ticket.objects.create(event=public_event, user=nonmember_user, tier=tier, guest_name="Guest")
    send.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        public_event.delete()

    assert NotificationType.POTLUCK_ITEM_UNCLAIMED not in _types(send)


def test_an_item_deleted_before_commit_sends_no_unclaimed_notice(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The release queues its notice for commit; an item that is gone by then has nothing to announce."""
    (item,) = _holder(public_event, nonmember_user, items=1)
    send.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        potluck_service.unclaim_potluck_item(item, nonmember_user)
        PotluckItem.objects.filter(pk=item.pk).delete()

    assert NotificationType.POTLUCK_ITEM_UNCLAIMED not in _types(send)


def test_a_cancelled_event_sends_no_unclaimed_notice_on_release(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    items = _holder(public_event, nonmember_user, items=2)
    Event.objects.filter(pk=public_event.pk).update(status=Event.EventStatus.CANCELLED)
    send.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        potluck_service.unclaim_user_potluck_items(public_event.id, nonmember_user.id)

    assert _types(send) == []
    assert not PotluckItem.objects.filter(pk__in=[i.pk for i in items], assignee__isnull=False).exists()


def test_a_manual_unclaim_still_notifies_when_the_event_is_open(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    (item,) = _holder(public_event, nonmember_user, items=1)
    send.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        potluck_service.unclaim_potluck_item(item, nonmember_user)

    assert _types(send) == [NotificationType.POTLUCK_ITEM_UNCLAIMED]


# --- #1908: a closed potluck takes new items silently --------------------------------------------------------------


@pytest.mark.parametrize("claimed", [False, True], ids=["created", "created_and_claimed"])
def test_creating_an_item_on_a_closed_potluck_sends_nothing(
    public_event: Event,
    nonmember_user: RevelUser,
    claimed: bool,
    send: MagicMock,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    EventRSVP.objects.create(event=public_event, user=nonmember_user, status=EventRSVP.RsvpStatus.YES)
    assert public_event.potluck_open is False
    with django_capture_on_commit_callbacks(execute=True):
        potluck_service.create_potluck_item(
            public_event,
            created_by=nonmember_user,
            assignee=nonmember_user if claimed else None,
            name="Salad",
            item_type="food",
        )
    assert _types(send) == []


@pytest.mark.parametrize(
    ("claimed", "expected"),
    [(False, NotificationType.POTLUCK_ITEM_CREATED), (True, NotificationType.POTLUCK_ITEM_CREATED_AND_CLAIMED)],
    ids=["created", "created_and_claimed"],
)
def test_creating_an_item_on_an_open_potluck_still_notifies(
    public_event: Event,
    nonmember_user: RevelUser,
    claimed: bool,
    expected: NotificationType,
    send: MagicMock,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    EventRSVP.objects.create(event=public_event, user=nonmember_user, status=EventRSVP.RsvpStatus.YES)
    Event.objects.filter(pk=public_event.pk).update(potluck_open=True)
    public_event.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        potluck_service.create_potluck_item(
            public_event,
            created_by=nonmember_user,
            assignee=nonmember_user if claimed else None,
            name="Salad",
            item_type="food",
        )
    assert _types(send) == [expected]


# --- item delete notices -----------------------------------------------------------------------------------------


def _deleted(send: MagicMock) -> list[NotificationType]:
    return [nt for nt in _types(send) if nt == NotificationType.POTLUCK_ITEM_DELETED]


def test_deleting_an_event_sends_no_per_item_delete_notices(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    for i in range(3):
        PotluckItem.objects.create(event=public_event, name=f"Item {i}", item_type="food")
    send.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        public_event.delete()

    assert _deleted(send) == []


def test_deleting_one_item_through_the_organizer_route_still_sends_the_notice(
    public_event: Event, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    from django.test.client import Client
    from django.urls import reverse
    from ninja_jwt.tokens import RefreshToken

    owner = public_event.organization.owner
    access = RefreshToken.for_user(owner).access_token  # type: ignore[attr-defined]
    client = Client(HTTP_AUTHORIZATION=f"Bearer {access}")

    item = PotluckItem.objects.create(event=public_event, name="Solo", item_type="food")
    send.reset_mock()

    with django_capture_on_commit_callbacks(execute=True):
        response = client.delete(
            reverse("api:delete_potluck_item", kwargs={"event_id": public_event.id, "item_id": item.id})
        )

    assert response.status_code == 204
    assert _deleted(send) == [NotificationType.POTLUCK_ITEM_DELETED]
