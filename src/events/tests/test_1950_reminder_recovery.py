"""Recovery of renewal reminders whose on_commit enqueue failed (#1950)."""

import typing as t
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import MembershipSubscription, MembershipSubscriptionPlan, MembershipTier, Organization
from events.tasks import send_subscription_renewal_reminders
from events.tasks import subscriptions as subscription_tasks
from notifications.enums import DeliveryChannel, NotificationType
from notifications.models import Notification, NotificationDelivery

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(django_user_model: t.Type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="recov_user", email="recov@example.com", password="pass")


@pytest.fixture
def subscription(organization: Organization, user: RevelUser) -> MembershipSubscription:
    """The recipient's ACTIVE subscription, already reminded for its current period."""
    tier = MembershipTier.objects.create(organization=organization, name="Recov")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Monthly",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
    )
    # Local noon: the date-based period checks never cross midnight in a test that nudges the end by seconds.
    period_end = timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=30), time(12, 0)))
    return MembershipSubscription.objects.create(
        user=user,
        plan=plan,
        organization=organization,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
        current_period_start=timezone.now(),
        current_period_end=period_end,
        renewal_reminded_for=period_end,  # the first send stamped this period
    )


def _period_end(subscription: MembershipSubscription) -> str:
    """The reminder's ``period_end``, written as the first send writes it (the date of the stored end)."""
    stored = MembershipSubscription.objects.get(pk=subscription.pk).current_period_end
    assert stored is not None
    return stored.date().isoformat()


@pytest.fixture
def make_notification(user: RevelUser, subscription: MembershipSubscription) -> t.Callable[..., Notification]:
    def _make(
        *,
        age: timedelta,
        notification_type: NotificationType = NotificationType.SUBSCRIPTION_RENEWAL_REMINDER,
        with_delivery: bool = False,
    ) -> Notification:
        notification = Notification.objects.create(
            notification_type=notification_type,
            user=user,
            context={"organization_id": str(subscription.organization_id), "period_end": _period_end(subscription)},
        )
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


@pytest.mark.parametrize("change", ["owner_changed", "cancel_at_period_end", "cancelled", "renewed", "period_ended"])
def test_reminder_is_not_redispatched_when_the_subscription_changed(
    make_notification: t.Callable[..., Notification],
    subscription: MembershipSubscription,
    django_user_model: t.Type[RevelUser],
    change: str,
) -> None:
    """An owner change, a cancellation or a new period after the first send drops the stranded reminder."""
    make_notification(age=timedelta(hours=1))
    options: dict[str, dict[str, t.Any]] = {
        "owner_changed": {"user": django_user_model.objects.create_user(username="other", email="o@example.com")},
        "cancel_at_period_end": {"cancel_at_period_end": True},
        "cancelled": {"status": MembershipSubscription.SubscriptionStatus.CANCELLED},
        "renewed": {"current_period_end": timezone.now() + timedelta(days=60)},
        "period_ended": {
            "current_period_end": timezone.now() - timedelta(hours=1),
            "renewal_reminded_for": timezone.now() - timedelta(hours=1),
        },
    }
    MembershipSubscription.objects.filter(pk=subscription.pk).update(**options[change])
    assert not _run().called


@pytest.mark.parametrize("seconds", [30, -30])
def test_reminder_is_redispatched_when_the_period_end_moved_by_seconds(
    make_notification: t.Callable[..., Notification], subscription: MembershipSubscription, seconds: int
) -> None:
    """A sync that nudges the period end by seconds is the same period, as the first send treats it."""
    n = make_notification(age=timedelta(hours=1))
    assert subscription.current_period_end is not None
    MembershipSubscription.objects.filter(pk=subscription.pk).update(
        current_period_end=subscription.current_period_end + timedelta(seconds=seconds)
    )
    _run().assert_called_once_with(str(n.id))


def test_a_failed_redispatch_does_not_stop_the_others(make_notification: t.Callable[..., Notification]) -> None:
    """One broker error during recovery is logged; the other stranded reminder is still queued."""
    first = make_notification(age=timedelta(hours=2))
    second = make_notification(age=timedelta(hours=1))
    calls: list[str] = []

    def flaky_delay(notification_id: str) -> None:
        calls.append(notification_id)
        if len(calls) == 1:  # whichever comes first: the query order is not specified
            raise ConnectionError("broker down")

    with patch("notifications.tasks.dispatch_notification.delay", side_effect=flaky_delay):
        queued = subscription_tasks._redispatch_stranded_reminders()

    assert sorted(calls) == sorted([str(first.id), str(second.id)])
    assert queued == 1


def test_an_older_reminder_is_not_revived_by_a_later_reminded_period(
    make_notification: t.Callable[..., Notification], subscription: MembershipSubscription
) -> None:
    """The period moved and the new period was reminded (stamped): the stranded reminder for the old one stays."""
    make_notification(age=timedelta(hours=1))
    new_end = subscription.current_period_end + timedelta(days=7) if subscription.current_period_end else None
    MembershipSubscription.objects.filter(pk=subscription.pk).update(
        current_period_end=new_end, renewal_reminded_for=new_end
    )
    assert not _run().called
