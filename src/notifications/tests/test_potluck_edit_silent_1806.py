"""A plain potluck edit is silent; only an assignee change sends a claim notice (#1806)."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import RevelUser
from events.models import Event, PotluckItem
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
    return [call.kwargs["notification_type"] for call in send.call_args_list]


def _item(public_event: Event, assignee: RevelUser | None, capture: t.Any) -> PotluckItem:
    with capture(execute=True):
        return PotluckItem.objects.create(event=public_event, name="Salad", item_type="food", assignee=assignee)


def test_edit_of_claimed_item_sends_nothing(
    public_event: Event, nonmember_user: RevelUser, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    item = _item(public_event, nonmember_user, django_capture_on_commit_callbacks)
    send.reset_mock()
    item.name = "Pasta"
    with django_capture_on_commit_callbacks(execute=True):
        item.save()
    assert _types(send) == []


def test_edit_of_unclaimed_item_sends_nothing(
    public_event: Event, send: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    item = _item(public_event, None, django_capture_on_commit_callbacks)
    send.reset_mock()
    item.quantity = "3"
    with django_capture_on_commit_callbacks(execute=True):
        item.save()
    assert _types(send) == []


def test_claim_unclaim_and_reassign_each_send_one_notice(
    public_event: Event,
    nonmember_user: RevelUser,
    send: MagicMock,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    item = _item(public_event, None, django_capture_on_commit_callbacks)
    for assignee, expected in [
        (nonmember_user, NotificationType.POTLUCK_ITEM_CLAIMED),
        (public_event.organization.owner, NotificationType.POTLUCK_ITEM_CLAIMED),
        (None, NotificationType.POTLUCK_ITEM_UNCLAIMED),
    ]:
        send.reset_mock()
        item.assignee = assignee
        with django_capture_on_commit_callbacks(execute=True):
            item.save(update_fields=["assignee"])
        assert _types(send) == [expected]


def test_partial_save_without_assignee_ignores_a_stale_assignee(
    public_event: Event,
    nonmember_user: RevelUser,
    send: MagicMock,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A stale instance saved with ``update_fields=['name']`` must not read as an unclaim."""
    item = _item(public_event, None, django_capture_on_commit_callbacks)
    stale = PotluckItem.objects.get(pk=item.pk)
    PotluckItem.objects.filter(pk=item.pk).update(assignee=nonmember_user)
    send.reset_mock()
    stale.name = "Pasta"
    with django_capture_on_commit_callbacks(execute=True):
        stale.save(update_fields=["name"])
    assert _types(send) == []
