"""``send_email(log=False)`` stores nothing and logs no address and no subject (#2072)."""

import smtplib
from unittest import mock

import pytest
import structlog
from django.core import mail

from common.models import EmailLog, SiteSettings
from common.tasks import send_email

pytestmark = pytest.mark.django_db

ADDRESS = "quaglia@example.org"
SUBJECT = "Your ticket from Bruno Baker"


@pytest.fixture(autouse=True)
def live_emails() -> None:
    site = SiteSettings.get_solo()
    site.live_emails = True
    site.save()


def test_success_stores_and_logs_nothing_of_the_email() -> None:
    with structlog.testing.capture_logs() as logs:
        send_email(to=ADDRESS, subject=SUBJECT, body="Body", html_body="<p>Body</p>", log=False)

    assert len(mail.outbox) == 1
    assert not EmailLog.objects.exists()
    assert [entry["event"] for entry in logs] == ["email_sent"]
    assert SUBJECT not in repr(logs) and ADDRESS not in repr(logs)


def test_failure_is_logged_without_address_and_subject() -> None:
    error = smtplib.SMTPRecipientsRefused({ADDRESS: (550, ADDRESS.encode())})
    with (
        structlog.testing.capture_logs() as logs,
        mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=error),
        pytest.raises(smtplib.SMTPRecipientsRefused),
    ):
        send_email(to=ADDRESS, subject=SUBJECT, body="Body", log=False)

    assert not EmailLog.objects.exists()
    assert [entry["event"] for entry in logs] == ["email_send_failed"]
    assert SUBJECT not in repr(logs) and ADDRESS not in repr(logs)


def test_logging_stays_the_default() -> None:
    with structlog.testing.capture_logs() as logs:
        send_email(to=ADDRESS, subject=SUBJECT, body="Body")

    assert EmailLog.objects.get().subject == SUBJECT
    assert logs[-1]["subject"] == SUBJECT
