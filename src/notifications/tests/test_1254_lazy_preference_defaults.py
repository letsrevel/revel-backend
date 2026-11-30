"""Lazy-created preference rows get the canonical defaults, not bare model defaults (#1254)."""

import typing as t

import pytest
from django.test.client import Client
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Organization
from notifications.enums import DeliveryChannel, NotificationType
from notifications.models import NotificationPreference
from notifications.schema import UpdateNotificationPreferenceSchema
from notifications.service import announcement_mute
from notifications.service.eligibility import is_user_eligible_for_notification
from notifications.service.unsubscribe import (
    confirm_unsubscribe,
    generate_unsubscribe_token,
    one_click_unsubscribe,
)

pytestmark = pytest.mark.django_db

EXPECTED_CHANNELS = [DeliveryChannel.IN_APP, DeliveryChannel.EMAIL]


def _drop_prefs(user: RevelUser) -> RevelUser:
    """Delete the signal-created row and return a fresh user instance (no cached relation)."""
    NotificationPreference.objects.filter(user=user).delete()
    return RevelUser.objects.get(pk=user.pk)


def _assert_regular_defaults(user: RevelUser) -> None:
    prefs = NotificationPreference.objects.get(user=user)
    assert prefs.enabled_channels == EXPECTED_CHANNELS


def _assert_guest_defaults(user: RevelUser) -> None:
    prefs = NotificationPreference.objects.get(user=user)
    assert prefs.enabled_channels == EXPECTED_CHANNELS
    assert prefs.notification_type_settings[NotificationType.ORG_ANNOUNCEMENT] == {"enabled": False}


def _client(user: RevelUser) -> Client:
    refresh = RefreshToken.for_user(user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")  # type: ignore[attr-defined]


class TestAnnouncementMute:
    def test_regular(self, regular_user: RevelUser, organization: Organization) -> None:
        user = _drop_prefs(regular_user)
        announcement_mute.mute_organization(user, organization)
        _assert_regular_defaults(user)

    def test_guest(self, guest_user: RevelUser, organization: Organization) -> None:
        user = _drop_prefs(guest_user)
        announcement_mute.mute_organization(user, organization)
        _assert_guest_defaults(user)


class TestUnsubscribe:
    def test_confirm_regular(self, regular_user: RevelUser) -> None:
        token = generate_unsubscribe_token(regular_user)
        _drop_prefs(regular_user)
        confirm_unsubscribe(token, UpdateNotificationPreferenceSchema.model_validate({}))
        _assert_regular_defaults(regular_user)

    def test_confirm_guest(self, guest_user: RevelUser) -> None:
        token = generate_unsubscribe_token(guest_user)
        _drop_prefs(guest_user)
        confirm_unsubscribe(token, UpdateNotificationPreferenceSchema.model_validate({}))
        _assert_guest_defaults(guest_user)

    def test_one_click_guest(self, guest_user: RevelUser) -> None:
        token = generate_unsubscribe_token(guest_user, notification_type=NotificationType.EVENT_OPEN)
        _drop_prefs(guest_user)
        one_click_unsubscribe(token)
        _assert_guest_defaults(guest_user)


class TestPreferenceController:
    def test_get_regular(self, regular_user: RevelUser) -> None:
        _drop_prefs(regular_user)
        assert _client(regular_user).get("/api/notification-preferences").status_code == 200
        _assert_regular_defaults(regular_user)

    def test_get_guest(self, guest_user: RevelUser) -> None:
        _drop_prefs(guest_user)
        assert _client(guest_user).get("/api/notification-preferences").status_code == 200
        _assert_guest_defaults(guest_user)

    def test_enable_channel_guest(self, guest_user: RevelUser) -> None:
        _drop_prefs(guest_user)
        response = _client(guest_user).post("/api/notification-preferences/enable-channel/email")
        assert response.status_code == 200
        _assert_guest_defaults(guest_user)


class TestEligibility:
    def test_missing_row_recreated_with_defaults(self, guest_user: RevelUser) -> None:
        user = _drop_prefs(guest_user)
        is_user_eligible_for_notification(user, NotificationType.ORG_ANNOUNCEMENT)
        _assert_guest_defaults(user)

    def test_reverse_cache_filled_after_recreate(self, regular_user: RevelUser) -> None:
        NotificationPreference.objects.filter(user=regular_user).delete()
        user = RevelUser.objects.select_related("notification_preferences").get(pk=regular_user.pk)
        is_user_eligible_for_notification(user, NotificationType.EVENT_OPEN)
        assert user.notification_preferences == NotificationPreference.objects.get(user=user)


class TestReadPathsServeMissingRow:
    """Every delivery read path recreates a missing row with the canonical defaults (#1270)."""

    def test_dispatcher_channels(self, regular_user: RevelUser) -> None:
        from notifications.service.dispatcher import determine_delivery_channels

        user = _drop_prefs(regular_user)
        assert DeliveryChannel.EMAIL in determine_delivery_channels(user, NotificationType.EVENT_OPEN)
        _assert_regular_defaults(user)

    def test_digest(self, regular_user: RevelUser) -> None:
        from notifications.service.digest import should_send_digest_now

        user = _drop_prefs(regular_user)
        assert should_send_digest_now(user) is False  # default frequency is immediate
        _assert_regular_defaults(user)

    def test_reminder(self, guest_user: RevelUser) -> None:
        from notifications.service.reminder_service import EventReminderService

        user = _drop_prefs(guest_user)
        EventReminderService().should_send_reminder(user, "event-id", set())
        _assert_guest_defaults(user)

    def test_email_policy(self, regular_user: RevelUser) -> None:
        from notifications.service.email_policy import may_email

        user = _drop_prefs(regular_user)
        assert may_email(user, NotificationType.EVENT_OPEN) is True
        _assert_regular_defaults(user)

    def test_notify_org_staff(self, guest_user: RevelUser, organization: Organization) -> None:
        from notifications.service.notification_helpers import notify_org_staff

        user = _drop_prefs(guest_user)
        notify_org_staff(
            organization_id=organization.id,
            notification_type=NotificationType.RSVP_CANCELLED,
            context={},
            sender=Organization,
            recipients=[user],
        )
        _assert_guest_defaults(user)

    def test_telegram_can_deliver(self, regular_user: RevelUser) -> None:
        from notifications.models import Notification
        from notifications.service.channels.telegram import TelegramChannel

        user = _drop_prefs(regular_user)
        notification = Notification(user=user, notification_type=NotificationType.EVENT_OPEN, context={})
        # Telegram is not in the default channels, so delivery is refused, but the row is served.
        assert TelegramChannel().can_deliver(notification) is False
        _assert_regular_defaults(user)

    def test_reverse_cache_filled(self, regular_user: RevelUser, django_assert_num_queries: t.Any) -> None:
        from notifications.service.preferences import get_or_create_preferences

        user = _drop_prefs(regular_user)
        prefs = get_or_create_preferences(user)
        with django_assert_num_queries(0):
            assert get_or_create_preferences(user) is prefs


class TestMoreReadPaths:
    def test_telegram_link_signal(self, regular_user: RevelUser) -> None:
        from notifications.signals.telegram import enable_telegram_channel

        user = _drop_prefs(regular_user)
        enable_telegram_channel(sender=RevelUser, user=user, telegram_user=t.cast(t.Any, None))
        assert DeliveryChannel.TELEGRAM in NotificationPreference.objects.get(user=user).enabled_channels

    def test_telegram_unlink_signal(self, regular_user: RevelUser) -> None:
        from notifications.signals.telegram import disable_telegram_channel

        user = _drop_prefs(regular_user)
        disable_telegram_channel(sender=RevelUser, user=user, telegram_user=t.cast(t.Any, None))
        _assert_regular_defaults(user)

    def test_series_filter_applies_guest_defaults(self, guest_user: RevelUser) -> None:
        from notifications.service.notification_helpers import _filter_by_series_digest_preferences

        user = _drop_prefs(guest_user)
        # SERIES_EVENTS_GENERATED is not a guest-disabled type, so the guest stays eligible,
        # but the row now exists with the guest defaults.
        assert _filter_by_series_digest_preferences({user.pk: user}) == [user]
        _assert_guest_defaults(user)
