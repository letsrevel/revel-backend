"""The EmailLog copy of an email holds no live one-time link token (#1723)."""

import typing as t

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives

from accounts.models import RevelUser
from common.email_redaction import redact_link_tokens
from common.models import EmailLog, SiteSettings
from common.tasks import send_email

pytestmark = pytest.mark.django_db

SECRET = "SECRETtoken123-abc_DEF.xyz"
BASE = "https://app.example.test"

# One entry per one-time link type found in the link builders (accounts/tasks/email.py,
# accounts/tasks/verification_reminders.py, events/tasks/*, notifications/*).
LINKS = {
    "email-verification": f"{BASE}/login/confirm-email?token={SECRET}",
    "password-reset": f"{BASE}/login/reset-password?token={SECRET}",
    "email-change": f"{BASE}/account/confirm-email-change?token={SECRET}",
    "email-change-revert": f"{BASE}/account/email-change-revert?token={SECRET}",
    "account-deletion": f"{BASE}/account/confirm-deletion?token={SECRET}",
    "referral-invite": f"{BASE}/register?referral_invite={SECRET}",
    "confirm-action": f"{BASE}/events/confirm-action?token={SECRET}",
    "contact-email-verification": f"{BASE}/org/some-org/verify-contact-email?token={SECRET}",
    "unsubscribe": f"{BASE}/unsubscribe?token={SECRET}",
    "ownership-transfer-confirm": f"{BASE}/ownership-transfer/confirm?token={SECRET}",
    "ownership-transfer-cancel": f"{BASE}/ownership-transfer/cancel?token={SECRET}",
    "ownership-transfer-offer": f"{BASE}/ownership-transfer/offer?token={SECRET}",
    "member-register-invite": f"{BASE}/member-invite/{SECRET}",
    "org-membership-invite": f"{BASE}/join/org/{SECRET}",
    "event-claim-invitation": f"{BASE}/claim-invitation/{SECRET}",
    "event-invitation": f"{BASE}/events/some-event?et={SECRET}",
    "signed-download": f"{BASE}/media/protected/export.zip?exp=1900000000&sig={SECRET}",
}


@pytest.fixture(autouse=True)
def _live() -> None:
    site = SiteSettings.get_solo()
    site.live_emails = True
    site.save()


@pytest.mark.parametrize("link", LINKS.values(), ids=LINKS.keys())
def test_stored_copy_has_no_raw_token_but_sent_email_keeps_it(link: str) -> None:
    body = f"Open this link: {link}\n"
    html = f'<p><a href="{link}&amp;returnUrl=%2Fhome">Open</a> {link}</p>'

    send_email(to="user@example.com", subject="s", body=body, html_body=html)

    sent = mail.outbox[-1]
    assert SECRET in sent.body
    assert SECRET in str(t.cast(EmailMultiAlternatives, sent).alternatives[0][0])
    log = EmailLog.objects.get()
    assert log.body is not None and log.html is not None
    assert SECRET not in log.body
    assert SECRET not in log.html
    assert "[redacted]" in log.body
    assert "returnUrl=%2Fhome" in log.html  # other parameters are kept


def test_text_without_links_is_unchanged() -> None:
    text = "Hello, your ticket for Summer Party is confirmed. https://app.example.test/events/123"

    assert redact_link_tokens(text) == text


def test_notification_email_channel_log_has_no_raw_token() -> None:
    """The notification email channel writes its own EmailLog; it redacts like ``send_email``."""
    from unittest.mock import MagicMock, patch

    from notifications.enums import DeliveryChannel, DeliveryStatus, NotificationType
    from notifications.models import Notification, NotificationDelivery
    from notifications.service.channels.email import EmailChannel

    regular_user = RevelUser.objects.create_user(username="u@example.com", email="u@example.com", password="x")
    link = LINKS["org-membership-invite"]
    template = MagicMock()
    template.get_email_subject.return_value = "Subject"
    template.get_email_text_body.return_value = f"Accept: {link}\nUnsubscribe: {LINKS['unsubscribe']}"
    template.get_email_html_body.return_value = f'<a href="{link}">Accept</a>'
    template.get_email_attachments.return_value = {}
    notification = Notification.objects.create(
        notification_type=NotificationType.MEMBERSHIP_INVITATION_RECEIVED, user=regular_user, context={"k": "v"}
    )
    delivery = NotificationDelivery.objects.create(
        notification=notification, channel=DeliveryChannel.EMAIL, status=DeliveryStatus.PENDING
    )

    with patch("notifications.service.templates.registry.get_template", return_value=template):
        assert EmailChannel().deliver(notification, delivery) is True

    assert SECRET in mail.outbox[-1].body
    log = EmailLog.objects.get()
    assert log.body is not None and log.html is not None
    assert SECRET not in log.body
    assert SECRET not in log.html
