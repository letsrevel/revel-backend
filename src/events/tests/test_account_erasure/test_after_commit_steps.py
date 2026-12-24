"""The after-commit steps of an account deletion run when the account row is gone, each on its own."""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventRSVP, EventWaitList, OrganizationMember, PotluckItem, Ticket
from events.tests.test_account_erasure.conftest import delete_through_api, make_ticket
from notifications.enums import NotificationType
from notifications.models import Notification


@pytest.fixture
def waiter(revel_user_factory: RevelUserFactory) -> RevelUser:
    """The person on the waitlist."""
    return revel_user_factory.create_user(email_verified=True)


def _rsvp_on_full_event(event: Event, holder: RevelUser, waiter: RevelUser) -> None:
    Event.objects.filter(pk=event.pk).update(requires_ticket=False, max_attendees=1, waitlist_open=True)
    event.refresh_from_db()
    EventRSVP.objects.create(event=event, user=holder, status=EventRSVP.RsvpStatus.YES)
    EventWaitList.objects.create(event=event, user=waiter)
    Notification.objects.all().delete()


def _attendee_count(event: Event) -> int:
    return int(Event.objects.values_list("attendee_count", flat=True).get(pk=event.pk))


def _types(user: RevelUser) -> list[str]:
    return list(Notification.objects.filter(user=user).values_list("notification_type", flat=True))


def _assert_rsvp_steps_ran(event: Event, waiter: RevelUser) -> None:
    assert _attendee_count(event) == 0
    assert NotificationType.WAITLIST_SPOT_AVAILABLE in _types(waiter)
    owner = event.organization.owner
    notice = Notification.objects.get(user=owner, notification_type=NotificationType.RSVP_CANCELLED)
    assert notice.context["user_name"] == "Deleted user"


@pytest.mark.django_db(transaction=True)
def test_rsvp_steps_run_after_the_account_is_gone(holder: RevelUser, waiter: RevelUser, public_event: Event) -> None:
    """A real commit: the count, the waitlist and the staff notice are after-commit steps."""
    _rsvp_on_full_event(public_event, holder, waiter)

    delete_through_api(holder)

    assert not RevelUser.objects.filter(pk=holder.pk).exists()
    _assert_rsvp_steps_ran(public_event, waiter)


@pytest.mark.django_db(transaction=True)
def test_a_member_account_deletes_without_an_error(holder: RevelUser, public_event: Event) -> None:
    """A real commit: the membership removal notice is an after-commit step for an account that is gone."""
    OrganizationMember.objects.create(organization=public_event.organization, user=holder)

    # The API answers 200 also when the task fails, so the error log of the dispatch is the signal.
    # A step that fails on its own logs its error in common.utils.
    with patch("accounts.service.account.logger") as log, patch("common.utils.logger") as step_log:
        delete_through_api(holder)

    log.error.assert_not_called()
    step_log.error.assert_not_called()
    assert not RevelUser.objects.filter(pk=holder.pk).exists()
    assert not Notification.objects.filter(notification_type=NotificationType.MEMBERSHIP_REMOVED).exists()


@pytest.mark.django_db(transaction=True)
def test_rsvp_and_membership_together(holder: RevelUser, waiter: RevelUser, public_event: Event) -> None:
    """A real commit: both kinds of after-commit step run for one deletion."""
    OrganizationMember.objects.create(organization=public_event.organization, user=holder)
    _rsvp_on_full_event(public_event, holder, waiter)

    delete_through_api(holder)

    assert not RevelUser.objects.filter(pk=holder.pk).exists()
    _assert_rsvp_steps_ran(public_event, waiter)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "broken",
    [
        "notifications.signals.rsvp.notify_org_staff",
        "notifications.signals.waitlist._check_and_notify_waitlist",
    ],
)
def test_one_failing_step_does_not_stop_the_others(
    holder: RevelUser, waiter: RevelUser, public_event: Event, broken: str
) -> None:
    """A real commit: each step runs on its own, so the deletion ends and the other steps run."""
    _rsvp_on_full_event(public_event, holder, waiter)

    with patch(broken, side_effect=RuntimeError("boom")) as step:
        delete_through_api(holder)

    assert step.called
    assert _attendee_count(public_event) == 0
    if "waitlist" not in broken:
        assert NotificationType.WAITLIST_SPOT_AVAILABLE in _types(waiter)
    if "rsvp" not in broken:
        assert NotificationType.RSVP_CANCELLED in _types(public_event.organization.owner)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("media_root")
def test_a_failing_potluck_notice_does_not_stop_the_later_steps(
    holder: RevelUser, waiter: RevelUser, public_event: Event, ended_event_factory: t.Callable[[timedelta], Event]
) -> None:
    """A real commit: the account keeps a valid ticket, and a removed ticket releases its potluck claim."""
    make_ticket(holder, ended_event_factory(-timedelta(days=3)))
    potluck_event = ended_event_factory(-timedelta(days=5))
    make_ticket(holder, potluck_event, status=Ticket.TicketStatus.CANCELLED)
    item = PotluckItem.objects.create(event=potluck_event, name="Chips", item_type="food", assignee=holder)
    picture = default_storage.save(f"protected/profile-pictures/{holder.pk}/me.png", ContentFile(b"image"))
    RevelUser.objects.filter(pk=holder.pk).update(profile_picture=picture)
    _rsvp_on_full_event(public_event, holder, waiter)

    with patch(
        "notifications.signals.potluck.get_eligible_users_for_event_notification", side_effect=RuntimeError("boom")
    ) as step:
        delete_through_api(holder)

    assert step.called
    item.refresh_from_db()
    assert item.assignee_id is None
    assert RevelUser.objects.get(pk=holder.pk).erased_at is not None
    _assert_rsvp_steps_ran(public_event, waiter)
    assert not default_storage.exists(picture)
