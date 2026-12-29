"""A digest delays only the email, and time-bound event types never wait (#2077)."""

import typing as t
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from freezegun import freeze_time

from accounts.models import RevelUser
from notifications.enums import (
    MANDATORY_TYPES,
    TRANSACTIONAL_TYPES,
    DeliveryChannel,
    DeliveryStatus,
    NotificationType,
)
from notifications.models import Notification, NotificationDelivery, NotificationPreference
from notifications.service.digest import get_pending_notifications_for_digest
from notifications.service.dispatcher import determine_delivery_channels
from notifications.tasks import send_notification_digests

pytestmark = pytest.mark.django_db

IN_APP = DeliveryChannel.IN_APP
EMAIL = DeliveryChannel.EMAIL
TELEGRAM = DeliveryChannel.TELEGRAM
ALL_CHANNELS = [IN_APP, EMAIL, TELEGRAM]
DAILY = NotificationPreference.DigestFrequency.DAILY
DIGESTS = [NotificationPreference.DigestFrequency.HOURLY, DAILY, NotificationPreference.DigestFrequency.WEEKLY]
TIME_BOUND_TYPES = [
    NotificationType.EVENT_REMINDER,
    NotificationType.EVENT_CANCELLED,
    NotificationType.EVENT_UPDATED,
    NotificationType.WAITLIST_SPOT_AVAILABLE,
]


@pytest.fixture(autouse=True)
def _telegram_on(settings: t.Any) -> None:
    settings.FEATURE_TELEGRAM = True


def _set_prefs(user: RevelUser, **values: t.Any) -> None:
    prefs = user.notification_preferences
    for name, value in values.items():
        setattr(prefs, name, value)
    prefs.save()


def _notify(user: RevelUser, notification_type: str, title: str = "t") -> Notification:
    return Notification.objects.create(
        user=user, notification_type=notification_type, context={"k": "v"}, title=title, body="b"
    )


def _notify_earlier(user: RevelUser, notification_type: str, age: timedelta, title: str = "t") -> Notification:
    notification = _notify(user, notification_type, title)
    Notification.objects.filter(pk=notification.pk).update(created_at=timezone.now() - age)
    return notification


def _deliver(notification: Notification, channel: str, status: str = DeliveryStatus.SENT) -> None:
    NotificationDelivery.objects.create(notification=notification, channel=channel, status=status)


class TestDelayedTypeUnderDigest:
    def test_telegram_only_goes_out_now(self, regular_user: RevelUser) -> None:
        _set_prefs(regular_user, digest_frequency=DAILY, enabled_channels=[TELEGRAM])
        assert determine_delivery_channels(regular_user, NotificationType.EVENT_OPEN) == [TELEGRAM]

    def test_only_email_waits(self, regular_user: RevelUser) -> None:
        _set_prefs(regular_user, digest_frequency=DAILY, enabled_channels=list(ALL_CHANNELS))
        assert determine_delivery_channels(regular_user, NotificationType.EVENT_OPEN) == [IN_APP, TELEGRAM]

    def test_per_type_override_wins(self, regular_user: RevelUser) -> None:
        _set_prefs(
            regular_user,
            digest_frequency=DAILY,
            notification_type_settings={NotificationType.EVENT_OPEN: {"enabled": True, "channels": [TELEGRAM]}},
        )
        assert determine_delivery_channels(regular_user, NotificationType.EVENT_OPEN) == [TELEGRAM]

    @pytest.mark.parametrize(
        "values",
        [
            {"silence_all_notifications": True},
            {"notification_type_settings": {NotificationType.EVENT_OPEN: {"enabled": False}}},
        ],
        ids=["silence_all", "type_disabled"],
    )
    def test_opt_outs_win(self, regular_user: RevelUser, values: dict[str, t.Any]) -> None:
        _set_prefs(regular_user, digest_frequency=DAILY, enabled_channels=list(ALL_CHANNELS), **values)
        assert determine_delivery_channels(regular_user, NotificationType.EVENT_OPEN) == []

    def test_email_goes_out_now_when_the_sweep_would_skip_the_user(self, regular_user: RevelUser) -> None:
        """Email off globally but on for one type: the digest sweep never sends it, so it can't wait."""
        _set_prefs(
            regular_user,
            digest_frequency=DAILY,
            enabled_channels=[IN_APP],
            notification_type_settings={NotificationType.EVENT_OPEN: {"enabled": True, "channels": [EMAIL]}},
        )
        assert determine_delivery_channels(regular_user, NotificationType.EVENT_OPEN) == [EMAIL]


@pytest.mark.parametrize("notification_type", sorted((MANDATORY_TYPES | TRANSACTIONAL_TYPES) - set(TIME_BOUND_TYPES)))
def test_other_transactional_types_are_unchanged_under_digest(
    regular_user: RevelUser, notification_type: NotificationType
) -> None:
    _set_prefs(regular_user, digest_frequency=DAILY, enabled_channels=list(ALL_CHANNELS), notification_type_settings={})
    assert determine_delivery_channels(regular_user, notification_type) == ALL_CHANNELS


@pytest.mark.parametrize("notification_type", TIME_BOUND_TYPES)
class TestTimeBoundTypes:
    def test_is_transactional_but_not_mandatory(self, notification_type: NotificationType) -> None:
        assert notification_type in TRANSACTIONAL_TYPES
        assert notification_type not in MANDATORY_TYPES

    @pytest.mark.parametrize("frequency", DIGESTS)
    def test_goes_out_at_once_on_all_channels(
        self, regular_user: RevelUser, notification_type: NotificationType, frequency: str
    ) -> None:
        _set_prefs(
            regular_user,
            digest_frequency=frequency,
            enabled_channels=list(ALL_CHANNELS),
            notification_type_settings={},
        )
        assert determine_delivery_channels(regular_user, notification_type) == ALL_CHANNELS

    @pytest.mark.parametrize("frequency", DIGESTS)
    def test_disabled_type_sends_nothing(
        self, regular_user: RevelUser, notification_type: NotificationType, frequency: str
    ) -> None:
        _set_prefs(
            regular_user,
            digest_frequency=frequency,
            notification_type_settings={notification_type: {"enabled": False}},
        )
        assert determine_delivery_channels(regular_user, notification_type) == []

    @pytest.mark.parametrize("frequency", DIGESTS)
    def test_silence_all_sends_nothing(
        self, regular_user: RevelUser, notification_type: NotificationType, frequency: str
    ) -> None:
        _set_prefs(regular_user, digest_frequency=frequency, silence_all_notifications=True)
        assert determine_delivery_channels(regular_user, notification_type) == []


class TestDigestQuery:
    @pytest.mark.parametrize("status", [DeliveryStatus.PENDING, DeliveryStatus.FAILED, DeliveryStatus.SENT])
    def test_any_email_delivery_excludes(self, regular_user: RevelUser, status: str) -> None:
        _deliver(_notify(regular_user, NotificationType.EVENT_OPEN), EMAIL, status)
        since = timezone.now() - timedelta(hours=1)
        assert not get_pending_notifications_for_digest(regular_user, since).exists()

    @pytest.mark.parametrize(
        "notification_type", [*TIME_BOUND_TYPES, NotificationType.TICKET_CREATED, NotificationType.ACCOUNT_BANNED]
    )
    @pytest.mark.parametrize(("age", "included"), [(timedelta(minutes=5), False), (timedelta(hours=2), True)])
    def test_immediate_type_without_email_delivery(
        self, regular_user: RevelUser, notification_type: NotificationType, age: timedelta, included: bool
    ) -> None:
        """A fresh one waits for its own email; an old one that never got an email is not lost."""
        _notify_earlier(regular_user, notification_type, age)
        since = timezone.now() - timedelta(days=1)
        assert get_pending_notifications_for_digest(regular_user, since).exists() is included

    def test_other_channel_deliveries_do_not_exclude(self, regular_user: RevelUser) -> None:
        notification = _notify(regular_user, NotificationType.EVENT_OPEN)
        _deliver(notification, IN_APP)
        _deliver(notification, TELEGRAM)
        since = timezone.now() - timedelta(hours=1)
        assert list(get_pending_notifications_for_digest(regular_user, since)) == [notification]


@freeze_time("2026-12-07 09:00:00")  # a Monday
@patch("common.tasks.send_email.delay")
class TestDigestSweepAfterImmediateDelivery:
    def _daily_digest_now(self, user: RevelUser) -> None:
        _set_prefs(user, digest_frequency=DAILY, digest_send_time=timezone.localtime().time())

    @pytest.mark.parametrize("status", [DeliveryStatus.PENDING, DeliveryStatus.FAILED, DeliveryStatus.SENT])
    def test_emailed_reminder_alone_sends_no_digest(
        self, send: MagicMock, regular_user: RevelUser, status: str
    ) -> None:
        self._daily_digest_now(regular_user)
        _deliver(_notify_earlier(regular_user, NotificationType.EVENT_REMINDER, timedelta(hours=2)), EMAIL, status)

        assert send_notification_digests()["digests_sent"] == 0
        send.assert_not_called()

    def test_delayed_type_is_in_the_digest(self, send: MagicMock, regular_user: RevelUser) -> None:
        self._daily_digest_now(regular_user)
        emailed = _notify_earlier(regular_user, NotificationType.EVENT_REMINDER, timedelta(hours=2), "Already emailed")
        _deliver(emailed, EMAIL)
        delayed = _notify(regular_user, NotificationType.EVENT_OPEN, "Waits for digest")
        _deliver(delayed, IN_APP)
        _deliver(delayed, TELEGRAM)

        assert send_notification_digests()["digests_sent"] == 1
        body = send.call_args.kwargs["body"]
        assert "Waits for digest" in body
        assert "Already emailed" not in body


@pytest.mark.parametrize(
    ("frequency", "period"),
    [
        (NotificationPreference.DigestFrequency.HOURLY, timedelta(hours=1)),
        (DAILY, timedelta(days=1)),
        (NotificationPreference.DigestFrequency.WEEKLY, timedelta(weeks=1)),
    ],
)
@patch("notifications.service.digest.should_send_digest_now", return_value=True)
@patch("common.tasks.send_email.delay")
def test_immediate_type_that_never_got_an_email_is_in_exactly_one_digest(
    send: MagicMock, _now: MagicMock, regular_user: RevelUser, frequency: str, period: timedelta
) -> None:
    """Created 30 minutes before a sweep: too fresh for that one, in the next one, and not again after it."""
    _set_prefs(regular_user, digest_frequency=frequency)
    sweep = datetime(2026, 12, 7, 9, tzinfo=UTC)
    with freeze_time(sweep - timedelta(minutes=30)):
        _notify(regular_user, NotificationType.EVENT_CANCELLED)

    sent = []
    for n in range(3):
        with freeze_time(sweep + n * period):
            sent.append(send_notification_digests()["digests_sent"])

    assert sent == [0, 1, 0]
