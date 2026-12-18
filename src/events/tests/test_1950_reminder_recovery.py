"""Recovery of renewal reminders whose on_commit enqueue failed (#1950)."""

import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.tasks import send_subscription_renewal_reminders
from notifications.enums import DeliveryChannel, NotificationType
from notifications.models import Notification, NotificationDelivery

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(django_user_model: t.Type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="recov_user", email="recov@example.com", password="pass")


@pytest.fixture
def make_notification(user: RevelUser) -> t.Callable[..., Notification]:
    def _make(
        *,
        age: timedelta,
        notification_type: NotificationType = NotificationType.SUBSCRIPTION_RENEWAL_REMINDER,
        with_delivery: bool = False,
    ) -> Notification:
        notification = Notification.objects.create(notification_type=notification_type, user=user, context={"k": "v"})
        # created_at is auto_now_add: backdate with update().
        Notification.objects.filter(pk=notification.pk).update(created_at=timezone.now() - age)
        if with_delivery:
            NotificationDelivery.objects.create(notification=notification, channel=DeliveryChannel.IN_APP)
        return notification

    return _make


def _run() -> MagicMock:
    with patch("notifications.tasks.dispatch_notification.delay") as delay:
        send_subscription_renewal_reminders()
    return delay


def test_reminder_without_delivery_is_redispatched(make_notification: t.Callable[..., Notification]) -> None:
    n = make_notification(age=timedelta(hours=1))
    delay = _run()
    delay.assert_called_once_with(str(n.id))


def test_reminder_with_delivery_is_not_redispatched(make_notification: t.Callable[..., Notification]) -> None:
    make_notification(age=timedelta(hours=1), with_delivery=True)
    assert not _run().called


def test_fresh_reminder_is_not_redispatched(make_notification: t.Callable[..., Notification]) -> None:
    make_notification(age=timedelta(minutes=5))
    assert not _run().called


def test_old_reminder_is_not_redispatched(make_notification: t.Callable[..., Notification]) -> None:
    make_notification(age=timedelta(days=3))
    assert not _run().called


def test_other_notification_type_is_not_redispatched(make_notification: t.Callable[..., Notification]) -> None:
    make_notification(age=timedelta(hours=1), notification_type=NotificationType.SUBSCRIPTION_EXPIRED)
    assert not _run().called
