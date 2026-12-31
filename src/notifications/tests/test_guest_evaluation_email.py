"""A guest always gets the questionnaire result by email (#2118). Accounts keep their settings."""

import threading
import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core import mail
from django.db import connection
from django.utils import timezone
from freezegun import freeze_time

from accounts.models import RevelUser
from notifications.enums import DeliveryChannel, DeliveryStatus, NotificationType
from notifications.models import EmailSuppression, Notification, NotificationDelivery, NotificationPreference
from notifications.service.channels.email import EmailChannel
from notifications.service.digest import (
    get_digest_lookback_period,
    get_overdue_guest_results,
    get_pending_notifications_for_digest,
)
from notifications.service.dispatcher import determine_delivery_channels
from notifications.service.email_policy import may_email, suppress
from notifications.service.templates.registry import get_template
from notifications.tasks import deliver_to_channel, dispatch_notification, send_notification_digests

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


@pytest.mark.parametrize("guest", [True, False], ids=["guest", "account"])
def test_an_overdue_result_of_a_guest_is_dispatched_again_and_not_in_the_digest(guest: bool) -> None:
    """A digest row has no verdict and no links, and its delivery record would stop the real email."""
    user = _user(guest=guest, **SETTINGS["daily_digest"])
    notification = _notification(user)
    Notification.objects.filter(pk=notification.pk).update(created_at=timezone.now() - timedelta(hours=2))

    with (
        patch("notifications.service.digest.should_send_digest_now", return_value=True),
        patch.object(dispatch_notification, "delay") as dispatch,
    ):
        result = send_notification_digests()

    assert result["digests_sent"] == (0 if guest else 1)
    assert [call.args for call in dispatch.call_args_list] == ([(str(notification.pk),)] if guest else [])
    assert NotificationDelivery.objects.filter(notification=notification).exists() is not guest


@pytest.mark.parametrize("setting", ["hourly", "daily_digest", "silenced", "email_off", "default"])
def test_a_lost_result_is_dispatched_again_at_any_hour_and_with_any_setting(setting: str) -> None:
    """The digest time (09:00) and the digest period of one hour do not limit it."""
    more: dict[str, dict[str, t.Any]] = {
        "hourly": {"digest_frequency": NotificationPreference.DigestFrequency.HOURLY},
        "default": {},
    }
    user = _user(guest=True, **{**SETTINGS, **more}[setting])
    notification = _notification(user)
    noon = timezone.localtime().replace(hour=12, minute=0)
    Notification.objects.filter(pk=notification.pk).update(created_at=noon)

    with (
        freeze_time(noon + timedelta(hours=3)),
        patch.object(dispatch_notification, "delay") as dispatch,
    ):
        send_notification_digests()

    dispatch.assert_called_once_with(str(notification.pk))


@pytest.mark.parametrize("before", ["lost", *DeliveryStatus.values])
def test_two_hourly_runs_send_one_email(before: str) -> None:
    """A result that was sent, is being sent or failed for good is not sent again; a lost one is sent once."""
    notification = _notification(_user(guest=True))
    Notification.objects.filter(pk=notification.pk).update(created_at=timezone.now() - timedelta(hours=2))
    if before != "lost":
        delivery = _delivery(notification)
        NotificationDelivery.objects.filter(pk=delivery.pk).update(status=before)

    with (
        patch.object(dispatch_notification, "delay", side_effect=dispatch_notification) as dispatch,
        patch.object(deliver_to_channel, "si") as deliver,
        patch("notifications.tasks.group", side_effect=lambda tasks: MagicMock(tasks=list(tasks))),
    ):
        send_notification_digests()
        with freeze_time(timezone.now() + timedelta(hours=1)):
            send_notification_digests()

    email = NotificationDelivery.objects.get(notification=notification, channel=DeliveryChannel.EMAIL)
    sent = [call.args[0] for call in deliver.call_args_list]
    assert sent.count(str(email.pk)) == dispatch.call_count == (1 if before == "lost" else 0)


def test_only_the_newest_result_of_a_submission_is_dispatched_again() -> None:
    """The first verdict was lost and staff changed it: the guest must not get the old one last."""
    user = _user(guest=True)
    old, new = _notification(user), _notification(user)
    other = _notification(user)
    Notification.objects.filter(pk=other.pk).update(context={**other.context, "submission_id": "another"})
    for notice, hours in ((old, 4), (new, 3), (other, 5)):
        Notification.objects.filter(pk=notice.pk).update(created_at=timezone.now() - timedelta(hours=hours))
    assert set(get_overdue_guest_results()) == {new, other}

    _delivery(new)

    assert set(get_overdue_guest_results()) == {other}


def test_a_failed_publish_does_not_stop_the_digests() -> None:
    _notification(_user(guest=False, **SETTINGS["daily_digest"]))
    lost = _notification(_user(guest=True))
    Notification.objects.filter(pk=lost.pk).update(created_at=timezone.now() - timedelta(hours=2))

    with (
        patch("notifications.service.digest.should_send_digest_now", return_value=True),
        patch.object(dispatch_notification, "delay", side_effect=RuntimeError("broker")),
        pytest.raises(RuntimeError),
    ):
        send_notification_digests()

    assert NotificationDelivery.objects.filter(metadata={"digest": True}).count() == 1


@pytest.mark.parametrize("state", ["fresh", "emailed", "old", "erased"])
def test_a_result_that_is_not_lost_is_not_dispatched_again(state: str) -> None:
    user = _user(guest=True, **SETTINGS["daily_digest"])
    notification = _notification(user)
    if state == "emailed":
        Notification.objects.filter(pk=notification.pk).update(created_at=timezone.now() - timedelta(hours=2))
        _delivery(notification)
    if state == "old":
        Notification.objects.filter(pk=notification.pk).update(created_at=timezone.now() - timedelta(days=2))
    if state == "erased":
        Notification.objects.filter(pk=notification.pk).update(created_at=timezone.now() - timedelta(hours=2))
        RevelUser.objects.filter(pk=user.pk).update(erased_at=timezone.now())

    with (
        patch("notifications.service.digest.should_send_digest_now", return_value=True),
        patch.object(dispatch_notification, "delay") as dispatch,
    ):
        send_notification_digests()

    dispatch.assert_not_called()


def test_a_notice_that_is_deleted_during_its_dispatch_sends_nothing() -> None:
    notification = _notification(_user(guest=True))

    def delete_then_decide(*args: t.Any) -> list[str]:
        Notification.objects.filter(pk=notification.pk).delete()
        return [DeliveryChannel.EMAIL]

    with patch("notifications.service.dispatcher.determine_delivery_channels", side_effect=delete_then_decide):
        result = dispatch_notification(str(notification.pk))

    assert result["deliveries_created"] == 0
    assert not NotificationDelivery.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_two_dispatches_at_once_send_one_email() -> None:
    """Two real connections, so the second dispatch can run while the first one writes its delivery."""
    notification = _notification(_user(guest=True))
    first_is_writing, second_is_done = threading.Event(), threading.Event()
    sent: list[str] = []
    errors: list[Exception] = []
    real_full_clean = NotificationDelivery.full_clean

    def slow_full_clean(self: NotificationDelivery, *args: t.Any, **kwargs: t.Any) -> None:
        if not first_is_writing.is_set():
            first_is_writing.set()
            second_is_done.wait(timeout=1)  # runs out when the second dispatch waits for the row lock
        real_full_clean(self, *args, **kwargs)

    def dispatch() -> None:
        try:
            dispatch_notification(str(notification.pk))
        except Exception as error:
            errors.append(error)
        finally:
            connection.close()

    def second() -> None:
        first_is_writing.wait(timeout=5)
        dispatch()
        second_is_done.set()

    with (
        patch.object(NotificationDelivery, "full_clean", slow_full_clean),
        patch.object(deliver_to_channel, "si", side_effect=sent.append),
        patch("notifications.tasks.group", side_effect=lambda tasks: MagicMock(tasks=list(tasks))),
    ):
        threads = [threading.Thread(target=dispatch), threading.Thread(target=second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

    assert errors == []
    # Every channel has one delivery, and each one was sent once.
    assert sorted(sent) == sorted(str(pk) for pk in NotificationDelivery.objects.values_list("pk", flat=True))
    assert NotificationDelivery.objects.filter(channel=DeliveryChannel.EMAIL).count() == 1


def test_the_footer_offers_no_unsubscribe_to_a_guest() -> None:
    guest = _notification(_user(guest=True))
    account = _notification(_user(guest=False))
    template = get_template(RESULT)

    assert "Unsubscribe or" not in template.get_email_text_body(guest)
    assert "Unsubscribe or" in template.get_email_text_body(account)
