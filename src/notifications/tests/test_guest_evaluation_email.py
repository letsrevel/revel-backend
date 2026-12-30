"""A guest always gets the questionnaire result by email (#2118). Accounts keep their settings."""

import typing as t

import pytest
from django.core import mail

from accounts.models import RevelUser
from notifications.enums import DeliveryChannel, DeliveryStatus, NotificationType
from notifications.models import EmailSuppression, Notification, NotificationDelivery, NotificationPreference
from notifications.service.channels.email import EmailChannel
from notifications.service.digest import get_digest_lookback_period, get_pending_notifications_for_digest
from notifications.service.dispatcher import determine_delivery_channels
from notifications.service.email_policy import may_email, suppress
from notifications.service.templates.registry import get_template

pytestmark = pytest.mark.django_db

RESULT = NotificationType.QUESTIONNAIRE_EVALUATION_RESULT

SETTINGS: dict[str, dict[str, t.Any]] = {
    "silenced": {"silence_all_notifications": True},
    "type_disabled": {"notification_type_settings": {RESULT: {"enabled": False}}},
    "email_off": {"enabled_channels": [DeliveryChannel.IN_APP]},
    "type_without_email": {"notification_type_settings": {RESULT: {"channels": [DeliveryChannel.IN_APP]}}},
    "daily_digest": {"digest_frequency": NotificationPreference.DigestFrequency.DAILY},
}


def _user(*, guest: bool, **preferences: t.Any) -> RevelUser:
    email = f"{'guest' if guest else 'account'}@example.com"
    user = RevelUser.objects.create_user(username=email, email=email, guest=guest)
    NotificationPreference.objects.filter(user=user).update(**preferences)
    return RevelUser.objects.get(pk=user.pk)


def _notification(user: RevelUser, notification_type: str = RESULT) -> Notification:
    context = {
        "submission_id": "00000000-0000-0000-0000-000000000000",
        "questionnaire_name": "Screening",
        "evaluation_status": "APPROVED",
        "evaluation_score": None,
        "evaluation_comments": "",
        "organization_id": "00000000-0000-0000-0000-000000000000",
        "organization_name": "House of Rules",
    }
    return Notification.objects.create(notification_type=notification_type, user=user, context=context)


def _delivery(notification: Notification) -> NotificationDelivery:
    return NotificationDelivery.objects.create(
        notification=notification, channel=DeliveryChannel.EMAIL, status=DeliveryStatus.PENDING
    )


@pytest.mark.parametrize("setting", SETTINGS)
def test_a_guest_gets_the_result_email_whatever_the_settings(setting: str) -> None:
    guest = _user(guest=True, **SETTINGS[setting])

    assert DeliveryChannel.EMAIL in determine_delivery_channels(guest, RESULT)
    assert may_email(guest, RESULT) is True
    assert EmailChannel().can_deliver(_notification(guest)) is True


@pytest.mark.parametrize("setting", SETTINGS)
def test_an_account_keeps_its_settings(setting: str) -> None:
    """A converted guest is an account too: only ``guest`` counts."""
    account = _user(guest=False, **SETTINGS[setting])

    assert DeliveryChannel.EMAIL not in determine_delivery_channels(account, RESULT)
    # A digest only delays the email.
    assert may_email(account, RESULT) is (setting == "daily_digest")


def test_silence_leaves_a_guest_with_the_email_only() -> None:
    guest = _user(guest=True, silence_all_notifications=True)

    assert determine_delivery_channels(guest, RESULT) == [DeliveryChannel.EMAIL]


@pytest.mark.parametrize("setting", ["silenced", "email_off", "daily_digest"])
def test_other_types_of_a_guest_follow_the_settings(setting: str) -> None:
    guest = _user(guest=True, **SETTINGS[setting])

    assert DeliveryChannel.EMAIL not in determine_delivery_channels(guest, NotificationType.INVITATION_RECEIVED)


@pytest.mark.parametrize("guest", [True, False], ids=["guest", "account"])
def test_the_unsubscribe_header_has_one_click_only_for_accounts(guest: bool) -> None:
    notification = _notification(_user(guest=guest))

    _from, _reply_to, headers = EmailChannel._envelope(notification, _delivery(notification))

    assert "List-Unsubscribe" in headers
    assert ("List-Unsubscribe-Post" in headers) is not guest


def test_a_suppressed_address_stays_suppressed() -> None:
    guest = _user(guest=True, silence_all_notifications=True)
    suppress(guest.email, EmailSuppression.Reason.HARD_BOUNCE, EmailSuppression.Source.PROVIDER)
    notification = _notification(guest)
    delivery = _delivery(notification)

    assert EmailChannel().deliver(notification, delivery) is False
    assert delivery.metadata["suppression_reason"] == EmailSuppression.Reason.HARD_BOUNCE
    assert mail.outbox == []


@pytest.mark.parametrize("guest", [True, False], ids=["guest", "account"])
def test_the_digest_does_not_take_a_fresh_result_of_a_guest(guest: bool) -> None:
    """The email of a guest goes out at once, so the digest leaves it to that send."""
    user = _user(guest=guest, **SETTINGS["daily_digest"])
    notification = _notification(user)
    since = notification.created_at - get_digest_lookback_period(NotificationPreference.DigestFrequency.DAILY)

    pending = list(get_pending_notifications_for_digest(user, since))

    assert pending == ([] if guest else [notification])


def test_the_footer_offers_no_unsubscribe_to_a_guest() -> None:
    guest = _notification(_user(guest=True))
    account = _notification(_user(guest=False))
    template = get_template(RESULT)

    assert "Unsubscribe or" not in template.get_email_text_body(guest)
    assert "Unsubscribe or" in template.get_email_text_body(account)
