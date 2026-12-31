"""Tests for notification digest functionality."""

from datetime import UTC, datetime, time, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from freezegun import freeze_time

from accounts.models import RevelUser
from notifications.enums import DeliveryChannel, DeliveryStatus, NotificationType
from notifications.models import Notification, NotificationDelivery, NotificationPreference
from notifications.service import digest
from notifications.service.digest import (
    NotificationDigest,
    get_digest_lookback_period,
    get_pending_notifications_for_digest,
    should_send_digest_now,
)
from notifications.tasks import send_notification_digests

pytestmark = pytest.mark.django_db


class TestGetPendingNotificationsForDigest:
    """Test getting notifications pending digest delivery."""

    def test_returns_unread_notifications_without_email_delivery(
        self,
        digest_notifications: list[Notification],
    ) -> None:
        """Test that only unread notifications without email delivery are returned."""
        # Arrange - All notifications are unread and have no email delivery yet
        since = timezone.now() - timedelta(hours=3)

        # Act
        pending = get_pending_notifications_for_digest(digest_notifications[0].user, since)

        # Assert
        assert pending.count() == 3

    def test_excludes_notifications_with_email_delivery(
        self,
        digest_notifications: list[Notification],
    ) -> None:
        """Test that notifications with successful email delivery are excluded."""
        # Arrange - Mark one as having email delivery
        NotificationDelivery.objects.create(
            notification=digest_notifications[0],
            channel=DeliveryChannel.EMAIL,
            status=DeliveryStatus.SENT,
        )

        since = timezone.now() - timedelta(hours=3)

        # Act
        pending = get_pending_notifications_for_digest(digest_notifications[0].user, since)

        # Assert - Should only get 2 notifications (one has email delivery)
        assert pending.count() == 2
        assert digest_notifications[0] not in pending

    def test_excludes_read_notifications(
        self,
        digest_notifications: list[Notification],
    ) -> None:
        """Test that read notifications are excluded."""
        # Arrange - Mark one as read
        digest_notifications[0].read_at = timezone.now()
        digest_notifications[0].save()

        since = timezone.now() - timedelta(hours=3)

        # Act
        pending = get_pending_notifications_for_digest(digest_notifications[0].user, since)

        # Assert
        assert pending.count() == 2
        assert digest_notifications[0] not in pending

    def test_respects_since_timestamp(
        self,
        digest_notifications: list[Notification],
    ) -> None:
        """Test that only notifications after 'since' are included."""
        # Arrange - A type that waits for the digest; set 'since' to after first notification
        Notification.objects.update(notification_type=NotificationType.EVENT_OPEN)
        since = digest_notifications[0].created_at + timedelta(minutes=5)

        # Act
        pending = get_pending_notifications_for_digest(digest_notifications[0].user, since)

        # Assert - Should only get last 2 notifications
        assert pending.count() == 2
        assert digest_notifications[0] not in pending


class TestShouldSendDigestNow:
    """Test digest send timing logic."""

    def test_returns_false_for_immediate_mode(
        self,
        regular_user: RevelUser,
    ) -> None:
        """Test that immediate mode users don't get digests."""
        # Arrange - User in immediate mode
        prefs = regular_user.notification_preferences
        assert prefs.digest_frequency == NotificationPreference.DigestFrequency.IMMEDIATE

        # Act
        result = should_send_digest_now(regular_user)

        # Assert
        assert result is False

    @patch("notifications.service.digest.timezone")
    def test_returns_true_when_within_time_window(
        self,
        mock_timezone: MagicMock,
        regular_user: RevelUser,
    ) -> None:
        """Test that digest is sent when current time matches user's preferred time.

        The function allows a 30-minute window around the preferred send time.
        """
        # Arrange - Set user to daily digest at 9:00 AM
        prefs = regular_user.notification_preferences
        prefs.digest_frequency = NotificationPreference.DigestFrequency.DAILY
        prefs.digest_send_time = time(9, 0)
        prefs.save()

        # Mock current time to be 9:15 AM (within 30 min window)
        mock_now = timezone.now().replace(hour=9, minute=15)
        mock_timezone.now.return_value = mock_now
        mock_timezone.localtime.return_value = mock_now

        # Act
        result = should_send_digest_now(regular_user)

        # Assert
        assert result is True

    @patch("notifications.service.digest.timezone")
    def test_returns_false_when_outside_time_window(
        self,
        mock_timezone: MagicMock,
        regular_user: RevelUser,
    ) -> None:
        """Test that digest is not sent when outside the time window."""
        # Arrange - Set user to daily digest at 9:00 AM
        prefs = regular_user.notification_preferences
        prefs.digest_frequency = NotificationPreference.DigestFrequency.DAILY
        prefs.digest_send_time = time(9, 0)
        prefs.save()

        # Mock current time to be 11:00 AM (more than 30 min away)
        mock_now = timezone.now().replace(hour=11, minute=0)
        mock_timezone.now.return_value = mock_now
        mock_timezone.localtime.return_value = mock_now

        # Act
        result = should_send_digest_now(regular_user)

        # Assert
        assert result is False

    @patch("notifications.service.digest.timezone")
    def test_weekly_digest_only_sends_on_monday(
        self,
        mock_timezone: MagicMock,
        regular_user: RevelUser,
    ) -> None:
        """Test that weekly digests only send on Mondays."""
        # Arrange - Set user to weekly digest
        prefs = regular_user.notification_preferences
        prefs.digest_frequency = NotificationPreference.DigestFrequency.WEEKLY
        prefs.digest_send_time = time(9, 0)
        prefs.save()

        # Mock current time to Tuesday at 9:00 AM
        mock_now = timezone.now()
        mock_now = mock_now.replace(hour=9, minute=0)
        # Set to Tuesday (weekday() == 1)
        days_ahead = 1 - mock_now.weekday()
        if days_ahead <= 0:
            days_ahead += 7
        mock_now = mock_now + timedelta(days=days_ahead)
        mock_timezone.now.return_value = mock_now
        mock_timezone.localtime.return_value = mock_now

        # Act
        result = should_send_digest_now(regular_user)

        # Assert - Should be false (not Monday)
        assert result is False

    @patch("notifications.service.digest.timezone")
    def test_hourly_digest_ignores_send_time(
        self,
        mock_timezone: MagicMock,
        regular_user: RevelUser,
    ) -> None:
        """Hourly digests fire on every sweep regardless of digest_send_time."""
        prefs = regular_user.notification_preferences
        prefs.digest_frequency = NotificationPreference.DigestFrequency.HOURLY
        prefs.digest_send_time = time(9, 0)
        prefs.save()

        base = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        for hour in range(24):
            mock_now = base + timedelta(hours=hour)
            mock_timezone.now.return_value = mock_now
            mock_timezone.localtime.return_value = mock_now
            assert should_send_digest_now(regular_user) is True

    @patch("notifications.service.digest.timezone")
    @pytest.mark.parametrize(
        ("send_time", "expected_hours"),
        [
            (time(23, 45), [0]),
            (time(0, 15), [0]),
            (time(9, 30), [9]),  # exactly half past: the earlier sweep only
            (time(23, 30), [23]),
        ],
    )
    def test_daily_digest_near_midnight_fires_once_per_day(
        self,
        mock_timezone: MagicMock,
        regular_user: RevelUser,
        send_time: time,
        expected_hours: list[int],
    ) -> None:
        """Daily send times near midnight wrap cleanly and match once per day."""
        prefs = regular_user.notification_preferences
        prefs.digest_frequency = NotificationPreference.DigestFrequency.DAILY
        prefs.digest_send_time = send_time
        prefs.save()

        base = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        hits = []
        for hour in range(24):
            mock_now = base + timedelta(hours=hour)
            mock_timezone.now.return_value = mock_now
            mock_timezone.localtime.return_value = mock_now
            if should_send_digest_now(regular_user):
                hits.append(hour)
        assert hits == expected_hours

    @pytest.mark.parametrize(
        "day_start",
        [
            datetime(2027, 3, 27, 23, 0, tzinfo=UTC),  # 2027-03-28 in Vienna: 02:00-03:00 does not exist
            datetime(2027, 10, 30, 22, 0, tzinfo=UTC),  # 2027-10-31 in Vienna: 02:00-03:00 occurs twice
        ],
        ids=["spring_forward", "fall_back"],
    )
    def test_daily_digest_fires_once_on_summer_time_days(
        self,
        regular_user: RevelUser,
        day_start: datetime,
    ) -> None:
        """A send time in the changed hour still matches exactly one hourly sweep."""
        prefs = regular_user.notification_preferences
        prefs.digest_frequency = NotificationPreference.DigestFrequency.DAILY
        prefs.digest_send_time = time(2, 30)
        prefs.save()

        hits = 0
        for hour in range(12):
            # Not freeze_time: it drops ``fold``, which tells the two 02:00 hours apart.
            with patch("django.utils.timezone.now", return_value=day_start + timedelta(hours=hour)):
                hits += should_send_digest_now(regular_user)

        assert hits == 1

    @patch("notifications.service.digest.timezone")
    @pytest.mark.parametrize(
        ("send_time", "expected_slots"),
        [
            (time(23, 45), [(1, 0)]),  # Tuesday 00:00 wraps to Monday 23:45 window
            (time(0, 15), [(0, 0)]),  # Monday 00:00
            (time(23, 30), [(0, 23)]),  # exactly half past: Monday 23:00 only
        ],
    )
    def test_weekly_digest_near_midnight_fires_once_per_week(
        self,
        mock_timezone: MagicMock,
        regular_user: RevelUser,
        send_time: time,
        expected_slots: list[tuple[int, int]],
    ) -> None:
        """Weekly send times near midnight still match once per week."""
        prefs = regular_user.notification_preferences
        prefs.digest_frequency = NotificationPreference.DigestFrequency.WEEKLY
        prefs.digest_send_time = send_time
        prefs.save()

        now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        monday = now - timedelta(days=now.weekday())
        hits = []
        for offset in range(7 * 24):
            mock_now = monday + timedelta(hours=offset)
            mock_timezone.now.return_value = mock_now
            mock_timezone.localtime.return_value = mock_now
            if should_send_digest_now(regular_user):
                hits.append((mock_now.weekday(), mock_now.hour))
        assert hits == expected_slots


class TestSendNotificationDigests:
    """Test the hourly sweep task."""

    @freeze_time("2026-03-10 14:00:00")  # 15:00 in Europe/Vienna, far from the send time
    @patch("common.tasks.send_email.delay")
    def test_hourly_digest_goes_out_far_from_send_time(
        self,
        mock_send_email: MagicMock,
        regular_user: RevelUser,
    ) -> None:
        """An hourly digest is sent on a sweep that is hours away from digest_send_time."""
        prefs = regular_user.notification_preferences
        prefs.digest_frequency = NotificationPreference.DigestFrequency.HOURLY
        prefs.digest_send_time = time(9, 0)
        prefs.save()
        notification = Notification.objects.create(
            user=regular_user,
            notification_type=NotificationType.EVENT_OPEN,
            context={"event_name": "Test"},
            title="Title",
            body="Body",
        )

        result = send_notification_digests()

        assert result["digests_sent"] == 1
        mock_send_email.assert_called_once()
        assert notification.deliveries.filter(channel=DeliveryChannel.EMAIL).exists()


class TestNotificationDigest:
    """Test digest building and sending."""

    @patch("common.tasks.send_email.delay")
    def test_send_digest_email_triggers_task(
        self,
        mock_send_email: MagicMock,
        regular_user: RevelUser,
        digest_notifications: list[Notification],
    ) -> None:
        """Test that digest email triggers the send_email task."""
        # Arrange
        digest = NotificationDigest(regular_user, Notification.objects.filter(user=regular_user))

        # Act
        result = digest.send_digest_email()

        # Assert
        assert result is True
        mock_send_email.assert_called_once()
        call_kwargs = mock_send_email.call_args.kwargs
        assert call_kwargs["to"] == regular_user.email
        assert "notification" in call_kwargs["subject"].lower()

    @pytest.mark.parametrize(
        ("language", "expected"),
        [
            ("es", "3 notificaciones nuevas"),
            ("de", "3 neue Benachrichtigungen"),
            ("pt", "3 novas notificações"),
        ],
    )
    def test_build_digest_subject_pluralizes_per_locale(
        self,
        regular_user: RevelUser,
        digest_notifications: list[Notification],
        language: str,
        expected: str,
    ) -> None:
        """Subject uses each locale's own plural form, not an English 's' suffix."""
        # Arrange
        regular_user.language = language
        digest = NotificationDigest(regular_user, Notification.objects.filter(user=regular_user))

        # Act: no override here; the digest renders in the recipient's language itself
        subject, _text_body, _html_body = digest.build_digest_content()

        # Assert
        assert subject == expected

    def test_build_digest_content_groups_by_type(
        self,
        regular_user: RevelUser,
        digest_notifications: list[Notification],
    ) -> None:
        """Test that digest content groups notifications by type."""
        # Arrange
        digest = NotificationDigest(regular_user, Notification.objects.filter(user=regular_user))

        # Act
        subject, text_body, html_body = digest.build_digest_content()

        # Assert
        assert "3 new notification" in subject
        # The group heading uses the human-readable type label, not the raw enum value
        assert str(NotificationType.EVENT_REMINDER.label) in text_body
        assert str(NotificationType.EVENT_REMINDER.label) in html_body
        # Each row carries a CTA link derived from the notification context
        assert "https://example.com/events/test-0" in text_body
        assert len(text_body) > 0
        assert len(html_body) > 0

    def test_text_part_unescapes_stored_entities_html_part_stays_escaped(self, regular_user: RevelUser) -> None:
        """Stored bodies are autoescaped; the text part must decode them, the HTML part must not (#1345)."""
        # Arrange
        Notification.objects.create(
            user=regular_user,
            notification_type="event_reminder",
            title="A &copy; B Night",
            body="Rock &amp; Roll at O&#x27;Brien&#x27;s &lt;b&gt;bar&lt;/b&gt;",
            context={"event_name": "x"},
        )
        digest = NotificationDigest(regular_user, Notification.objects.filter(user=regular_user))

        # Act
        _subject, text_body, html_body = digest.build_digest_content()

        # Assert
        assert "A &copy; B Night" in text_body
        assert "Rock & Roll at O'Brien's <b>bar</b>" in text_body
        assert "&amp;" not in text_body and "&#x27;" not in text_body
        assert "<b>bar</b>" not in html_body
        assert "&lt;b&gt;" in html_body


class TestBuildNotificationUrl:
    """Test the digest row CTA resolution (#815)."""

    def test_event_url_wins(self) -> None:
        url = digest._build_notification_url(
            {"event_url": "https://example.com/events/x", "manage_subscription_url": "https://example.com/m"},
            "https://example.com",
        )
        assert url == "https://example.com/events/x"

    def test_subscription_context_falls_back_to_manage_subscription_url(self) -> None:
        """Subscription contexts emit none of event_url/frontend_url/action_url."""
        url = digest._build_notification_url(
            {"manage_subscription_url": "https://example.com/account/memberships"},
            "https://example.com",
        )
        assert url == "https://example.com/account/memberships"

    def test_expired_subscription_context_falls_back_to_revival_url(self) -> None:
        """OFFLINE expired subs carry revival_url but no manage_subscription_url."""
        url = digest._build_notification_url(
            {"revival_url": "https://example.com/account/memberships"},
            "https://example.com",
        )
        assert url == "https://example.com/account/memberships"

    def test_no_known_key_falls_back_to_notifications_page(self) -> None:
        url = digest._build_notification_url({"organization_name": "Acme"}, "https://example.com")
        assert url == "https://example.com/notifications"


class TestGetDigestLookbackPeriod:
    """Test lookback period calculation."""

    def test_hourly_returns_one_hour(self) -> None:
        """Test that hourly frequency returns 1 hour lookback."""
        period = get_digest_lookback_period(NotificationPreference.DigestFrequency.HOURLY)
        assert period == timedelta(hours=1)

    def test_daily_returns_one_day(self) -> None:
        """Test that daily frequency returns 1 day lookback."""
        period = get_digest_lookback_period(NotificationPreference.DigestFrequency.DAILY)
        assert period == timedelta(days=1)

    def test_weekly_returns_one_week(self) -> None:
        """Test that weekly frequency returns 1 week lookback."""
        period = get_digest_lookback_period(NotificationPreference.DigestFrequency.WEEKLY)
        assert period == timedelta(weeks=1)

    def test_raises_error_for_invalid_frequency(self) -> None:
        """Test that invalid frequency raises ValueError."""
        with pytest.raises(ValueError, match="Invalid digest frequency"):
            get_digest_lookback_period("invalid")
