"""Tests for mandatory-type channels, disable_email_for_type and enable_channel (#1030)."""

import copy
import typing as t

import pytest

from accounts.models import RevelUser
from notifications.enums import MANDATORY_TYPES, TRANSACTIONAL_TYPES, DeliveryChannel, NotificationType
from notifications.models import NotificationPreference

pytestmark = pytest.mark.django_db

IN_APP = DeliveryChannel.IN_APP
EMAIL = DeliveryChannel.EMAIL
TELEGRAM = DeliveryChannel.TELEGRAM


@pytest.fixture
def prefs(user: RevelUser) -> NotificationPreference:
    p = NotificationPreference.objects.get(user=user)
    p.enabled_channels = [IN_APP, EMAIL]
    return p


def _field_values(prefs: NotificationPreference) -> dict[str, t.Any]:
    return copy.deepcopy({field.attname: getattr(prefs, field.attname) for field in prefs._meta.concrete_fields})


def _restore(prefs: NotificationPreference, values: dict[str, t.Any]) -> None:
    for name, value in copy.deepcopy(values).items():
        setattr(prefs, name, value)


def test_mandatory_types_contents() -> None:
    # Mandatory is defined by type alone; the staff alert types are transactional (they skip the
    # digest) but never mandatory (#1127), so TRANSACTIONAL is no longer a subset of MANDATORY.
    assert MANDATORY_TYPES - TRANSACTIONAL_TYPES == {
        NotificationType.ACCOUNT_BANNED,
        NotificationType.SYSTEM_ANNOUNCEMENT,
    }
    assert TRANSACTIONAL_TYPES - MANDATORY_TYPES == {
        NotificationType.STAFF_TICKET_CREATED,
        NotificationType.STAFF_TICKET_CANCELLED,
        NotificationType.STAFF_TICKET_REFUNDED,
        NotificationType.STAFF_PAYMENT_DISPUTED,
        NotificationType.STAFF_BANNED_BUYER_PAID,
        # A refund that failed at Stripe after Revel recorded it (#1507): a staff alert, opt-out-able like the others.
        NotificationType.REFUND_FAILED,
        # Owner mail about a custom domain going live or failing (#1148): opt-out-able, but the owner waits on it.
        NotificationType.ORG_CUSTOM_DOMAIN_ACTIVE,
        NotificationType.ORG_CUSTOM_DOMAIN_FAILED,
        # Owner mail about a webhook destination that was added, re-targeted or auto-disabled (#1682): opt-out-able.
        NotificationType.WEBHOOK_DESTINATION_CHANGED,
        NotificationType.WEBHOOK_DESTINATION_DISABLED,
        # A membership invitation expires, so it skips the digest, but the invitee can turn it off.
        NotificationType.MEMBERSHIP_INVITATION_RECEIVED,
        # Time-bound event mail (#2077): does not wait for a digest, but users can opt out.
        NotificationType.EVENT_REMINDER,
        NotificationType.EVENT_CANCELLED,
        NotificationType.EVENT_UPDATED,
        NotificationType.WAITLIST_SPOT_AVAILABLE,
    }
    assert NotificationType.ACCOUNT_BANNED in MANDATORY_TYPES
    assert NotificationType.SYSTEM_ANNOUNCEMENT in MANDATORY_TYPES


class TestMandatoryTypeChannels:
    def test_silence_does_not_block(self, prefs: NotificationPreference, subtests: pytest.Subtests) -> None:
        notification_types = sorted(MANDATORY_TYPES)
        assert notification_types
        untouched = _field_values(prefs)
        for notification_type in notification_types:
            with subtests.test(notification_type=str(notification_type)):
                _restore(prefs, untouched)
                prefs.silence_all_notifications = True
                assert prefs.get_channels_for_notification_type(notification_type) == [IN_APP, EMAIL]

    def test_email_off_globally_still_emails(self, prefs: NotificationPreference, subtests: pytest.Subtests) -> None:
        notification_types = sorted(MANDATORY_TYPES)
        assert notification_types
        untouched = _field_values(prefs)
        for notification_type in notification_types:
            with subtests.test(notification_type=str(notification_type)):
                _restore(prefs, untouched)
                prefs.enabled_channels = []
                assert prefs.get_channels_for_notification_type(notification_type) == [IN_APP, EMAIL]

    def test_type_disabled_still_delivers(self, prefs: NotificationPreference, subtests: pytest.Subtests) -> None:
        notification_types = sorted(MANDATORY_TYPES)
        assert notification_types
        untouched = _field_values(prefs)
        for notification_type in notification_types:
            with subtests.test(notification_type=str(notification_type)):
                _restore(prefs, untouched)
                prefs.notification_type_settings[notification_type] = {"enabled": False, "channels": [IN_APP]}
                assert prefs.get_channels_for_notification_type(notification_type) == [IN_APP, EMAIL]

    def test_keeps_base_channels_without_duplicates(self, prefs: NotificationPreference) -> None:
        prefs.enabled_channels = [TELEGRAM, EMAIL]
        assert prefs.get_channels_for_notification_type(NotificationType.TICKET_CREATED) == [TELEGRAM, EMAIL, IN_APP]

    def test_non_mandatory_type_still_silenced(self, prefs: NotificationPreference) -> None:
        prefs.silence_all_notifications = True
        assert prefs.get_channels_for_notification_type(NotificationType.EVENT_REMINDER) == []

    def test_non_mandatory_type_disabled(self, prefs: NotificationPreference) -> None:
        prefs.notification_type_settings[NotificationType.EVENT_REMINDER] = {"enabled": False}
        assert prefs.get_channels_for_notification_type(NotificationType.EVENT_REMINDER) == []


class TestDisableEmailForType:
    def test_pins_effective_channels_minus_email(self, prefs: NotificationPreference) -> None:
        prefs.enabled_channels = [IN_APP, EMAIL, TELEGRAM]

        assert prefs.disable_email_for_type(NotificationType.EVENT_REMINDER) is True

        assert prefs.notification_type_settings[NotificationType.EVENT_REMINDER] == {
            "enabled": True,
            "channels": [IN_APP, TELEGRAM],
        }
        assert EMAIL not in prefs.get_channels_for_notification_type(NotificationType.EVENT_REMINDER)
        # Other types untouched.
        assert EMAIL in prefs.get_channels_for_notification_type(NotificationType.EVENT_OPEN)

    def test_never_writes_empty_channel_list(self, prefs: NotificationPreference) -> None:
        prefs.enabled_channels = [EMAIL]

        assert prefs.disable_email_for_type(NotificationType.EVENT_REMINDER) is True

        setting = prefs.notification_type_settings[NotificationType.EVENT_REMINDER]
        assert setting["channels"] == [IN_APP]
        assert prefs.get_channels_for_notification_type(NotificationType.EVENT_REMINDER) == [IN_APP]

    def test_preserves_existing_enabled_flag(self, prefs: NotificationPreference) -> None:
        prefs.notification_type_settings[NotificationType.EVENT_REMINDER] = {"enabled": False}

        prefs.disable_email_for_type(NotificationType.EVENT_REMINDER)

        assert prefs.notification_type_settings[NotificationType.EVENT_REMINDER] == {
            "enabled": False,
            "channels": [IN_APP],
        }

    def test_idempotent(self, prefs: NotificationPreference) -> None:
        assert prefs.disable_email_for_type(NotificationType.EVENT_REMINDER) is True
        assert prefs.disable_email_for_type(NotificationType.EVENT_REMINDER) is False

    def test_persists(self, prefs: NotificationPreference) -> None:
        prefs.disable_email_for_type(NotificationType.EVENT_REMINDER)
        prefs.save()
        prefs.refresh_from_db()
        assert prefs.get_channels_for_notification_type(NotificationType.EVENT_REMINDER) == [IN_APP]


class TestEnableChannel:
    def test_adds_to_enabled_channels(self, prefs: NotificationPreference) -> None:
        prefs.enabled_channels = [IN_APP]
        assert prefs.enable_channel(EMAIL) is True
        assert prefs.enabled_channels == [IN_APP, EMAIL]

    def test_returns_false_when_nothing_changes(self, prefs: NotificationPreference) -> None:
        assert prefs.enable_channel(EMAIL) is False

    def test_restores_telegram_default_for_org_contact(self, prefs: NotificationPreference) -> None:
        prefs.enabled_channels = [IN_APP, EMAIL, TELEGRAM]
        prefs.disable_channel(TELEGRAM)
        assert prefs.notification_type_settings[NotificationType.ORG_CONTACT_MESSAGE_RECEIVED]["channels"] == [IN_APP]

        assert prefs.enable_channel(TELEGRAM) is True

        assert prefs.get_channels_for_notification_type(NotificationType.ORG_CONTACT_MESSAGE_RECEIVED) == [
            IN_APP,
            TELEGRAM,
        ]

    def test_potluck_stays_in_app_only(self, prefs: NotificationPreference) -> None:
        prefs.enabled_channels = [IN_APP]

        prefs.enable_channel(EMAIL)

        assert prefs.get_channels_for_notification_type(NotificationType.POTLUCK_ITEM_CLAIMED) == [IN_APP]
        assert EMAIL not in prefs.get_channels_for_notification_type(NotificationType.ORG_CONTACT_MESSAGE_RECEIVED)

    def test_override_without_channels_left_alone(self, prefs: NotificationPreference) -> None:
        prefs.notification_type_settings[NotificationType.ORG_CONTACT_MESSAGE_RECEIVED] = {"enabled": False}

        prefs.enable_channel(TELEGRAM)

        assert prefs.notification_type_settings[NotificationType.ORG_CONTACT_MESSAGE_RECEIVED] == {"enabled": False}
