"""Tests for nudge_open_waitlists_task."""

import datetime as dt
import typing as t
import uuid
from unittest import mock

import pytest
from django.db.models import QuerySet
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken
from pytest_django import DjangoCaptureOnCommitCallbacks

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventWaitList, WaitlistOffer
from events.tasks import nudge_open_waitlists_task
from notifications.enums import NotificationType
from notifications.models import Notification

pytestmark = pytest.mark.django_db


def test_nudges_only_events_with_active_advanced_waitlist(event: Event) -> None:
    """Only events with ``waitlist_open=True`` and a non-null
    ``waitlist_time_window`` should be nudged; everything else is skipped.
    """
    event.waitlist_open = True
    event.waitlist_time_window = dt.timedelta(hours=24)
    event.save()

    # Make a second event with waitlist OFF — it must not be nudged.
    other = Event.objects.create(
        organization=event.organization,
        name="No waitlist",
        slug="no-waitlist",
        start=event.start,
        end=event.end,
        waitlist_open=False,
        waitlist_time_window=None,
    )

    with mock.patch("events.service.waitlist_service.enqueue_waitlist_processing") as enqueue_mock:
        result = nudge_open_waitlists_task()

    assert result == {"events_nudged": 1}
    enqueue_mock.assert_called_once_with(event.id)
    # Sanity: the other event was filtered out
    assert other.id not in {call.args[0] for call in enqueue_mock.call_args_list}


def test_skips_events_with_closed_waitlist(event: Event) -> None:
    """Even when a time window is configured, ``waitlist_open=False`` skips nudge."""
    event.waitlist_open = False
    event.waitlist_time_window = dt.timedelta(hours=24)
    event.save()

    with mock.patch("events.service.waitlist_service.enqueue_waitlist_processing") as enqueue_mock:
        result = nudge_open_waitlists_task()

    assert result == {"events_nudged": 0}
    enqueue_mock.assert_not_called()


def test_skips_events_with_legacy_passive_waitlist(event: Event) -> None:
    """``waitlist_open=True`` but ``waitlist_time_window=None`` = legacy passive mode."""
    event.waitlist_open = True
    event.waitlist_time_window = None
    event.save()

    with mock.patch("events.service.waitlist_service.enqueue_waitlist_processing") as enqueue_mock:
        result = nudge_open_waitlists_task()

    assert result == {"events_nudged": 0}
    enqueue_mock.assert_not_called()


_DELAY_PATH = "events.tasks.send_waitlist_offer_notification_task.delay"


def _notices(user: RevelUser) -> QuerySet[Notification]:
    return Notification.objects.filter(user=user, notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE)


def _make_offer(event: Event, user: RevelUser) -> WaitlistOffer:
    return WaitlistOffer.objects.create(
        event=event, user=user, expires_at=timezone.now() + dt.timedelta(hours=24), batch_id=uuid.uuid4()
    )


@pytest.mark.parametrize("window", [dt.timedelta(hours=24), None], ids=["advanced-waitlist", "offer-by-hand"])
def test_sends_the_missing_notice_once(
    event: Event,
    revel_user_factory: RevelUserFactory,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    window: dt.timedelta | None,
) -> None:
    event.waitlist_open = True
    event.waitlist_time_window = window
    event.save()
    user = revel_user_factory()
    offer = _make_offer(event, user)

    with mock.patch("notifications.tasks.dispatch_notification.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            nudge_open_waitlists_task()
        offer.refresh_from_db()
        assert offer.notified_at is not None
        assert _notices(user).count() == 1

        with mock.patch(_DELAY_PATH) as delay, django_capture_on_commit_callbacks(execute=True):
            nudge_open_waitlists_task()

    delay.assert_not_called()
    assert _notices(user).count() == 1


def _past() -> dt.datetime:
    return timezone.now() - dt.timedelta(minutes=1)


_UNUSABLE: dict[str, t.Callable[[WaitlistOffer], object]] = {
    "notified": lambda o: WaitlistOffer.objects.filter(pk=o.pk).update(notified_at=timezone.now()),
    "expired": lambda o: WaitlistOffer.objects.filter(pk=o.pk).update(expires_at=_past()),
    "not-pending": lambda o: WaitlistOffer.objects.filter(pk=o.pk).update(
        status=WaitlistOffer.WaitlistOfferStatus.REVOKED
    ),
    "closed-event": lambda o: Event.objects.filter(pk=o.event_id).update(status=Event.EventStatus.CLOSED),
    "ended-event": lambda o: Event.objects.filter(pk=o.event_id).update(
        start=timezone.now() - dt.timedelta(days=1), end=_past()
    ),
    "erased-user": lambda o: RevelUser.objects.filter(pk=o.user_id).update(erased_at=timezone.now()),
}


@pytest.mark.parametrize("case", list(_UNUSABLE))
def test_queues_no_notice_for_an_unusable_offer(
    event: Event,
    revel_user_factory: RevelUserFactory,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    case: str,
) -> None:
    offer = _make_offer(event, revel_user_factory())
    _UNUSABLE[case](offer)

    with mock.patch(_DELAY_PATH) as delay, django_capture_on_commit_callbacks(execute=True):
        nudge_open_waitlists_task()

    delay.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_staff_offer_with_a_failed_dispatch_gets_its_notice_from_the_hourly_job(
    organization_owner_user: RevelUser, event: Event, revel_user_factory: RevelUserFactory
) -> None:
    """Real transactions: the request must commit the offer, then run its commit callback, which fails."""
    token = RefreshToken.for_user(organization_owner_user).access_token  # type: ignore[attr-defined]
    client = Client(HTTP_AUTHORIZATION=f"Bearer {token}", raise_request_exception=False)  # the failure is a 500
    user = revel_user_factory()
    entry = EventWaitList.objects.create(event=event, user=user)
    url = reverse("api:create_waitlist_offer", kwargs={"event_id": event.pk})

    with mock.patch("notifications.tasks.dispatch_notification.delay"):
        with mock.patch(_DELAY_PATH, side_effect=ConnectionError) as delay:
            client.post(
                url,
                data={"waitlist_entry_id": str(entry.pk), "expires_at": timezone.now() + dt.timedelta(hours=1)},
                content_type="application/json",
            )
        delay.assert_called_once()
        assert WaitlistOffer.objects.get(event=event, user=user).notified_at is None
        assert not _notices(user).exists()

        nudge_open_waitlists_task()
        nudge_open_waitlists_task()

    assert WaitlistOffer.objects.get(event=event, user=user).notified_at is not None
    assert _notices(user).count() == 1
