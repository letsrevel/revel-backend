"""The contact-form messages of a deleted account keep their text and drop the sender's address."""

import typing as t
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.mail import EmailMessage
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from common.email_backend import is_erased_address
from conftest import RevelUserFactory
from events.models import Event, Organization, OrganizationContactMessage
from events.service.organization_service.contact import create_contact_message, erase_contact_sender
from events.tasks import send_organization_contact_message_email
from events.tests.test_account_erasure.conftest import HOLDER_EMAIL, client_for, delete_through_api, make_ticket
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.notification_helpers import notify_org_staff
from notifications.service.templates import registry
from notifications.signals import contact
from notifications.tasks import dispatch_notification


@pytest.fixture
def form_organization(organization: Organization) -> Organization:
    """An organization with the contact form on."""
    organization.visibility = Organization.Visibility.PUBLIC
    organization.contact_email = "inbox@example.org"
    organization.contact_email_verified = True
    organization.contact_method = Organization.ContactMethod.FORM
    organization.save(update_fields=["visibility", "contact_email", "contact_email_verified", "contact_method"])
    return organization


def _send(user: RevelUser, organization: Organization, text: str) -> OrganizationContactMessage:
    response = client_for(user).post(
        reverse("api:contact_organization", kwargs={"slug": organization.slug}),
        data={"subject": "Question", "message": text},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    return OrganizationContactMessage.objects.get(sender=user)


def _notice(message: OrganizationContactMessage) -> Notification:
    return Notification.objects.get(
        notification_type=NotificationType.ORG_CONTACT_MESSAGE_RECEIVED,
        context__message_id=str(message.pk),
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("address", [HOLDER_EMAIL, "ada.o'brien&co@example.com"])
@pytest.mark.parametrize("keeps_ticket", [False, True])
def test_the_address_goes_and_the_text_stays(
    holder: RevelUser,
    revel_user_factory: RevelUserFactory,
    form_organization: Organization,
    ended_event_factory: t.Callable[[timedelta], Event],
    mailoutbox: list[EmailMessage],
    keeps_ticket: bool,
    address: str,
) -> None:
    """A real commit: the notification and the mail are after-commit steps of the contact form."""
    holder.email = address
    holder.save(update_fields=["email"])
    other = revel_user_factory.create_user(email="other@example.com", email_verified=True)
    text = f"Please answer at {address} soon."
    message = _send(holder, form_organization, text)
    other_message = _send(other, form_organization, "Hello")
    other_before = Notification.objects.values("title", "body", "context").get(pk=_notice(other_message).pk)
    assert "Deleted user" not in _notice(message).title
    if keeps_ticket:
        make_ticket(holder, ended_event_factory(-timedelta(days=3)))

    delete_through_api(holder)

    assert RevelUser.objects.filter(pk=holder.pk).exists() is keeps_ticket
    message.refresh_from_db()
    assert message.sender_id is None
    assert is_erased_address(message.sender_email_snapshot)
    assert (message.subject, message.message) == ("Question", text)
    notice = _notice(message)
    assert notice.context["sender_email"] == "Deleted user"
    assert notice.context["message_preview"] == text
    assert address not in notice.title and "Deleted user" in notice.title
    # The one address left in the body is the one that the sender typed in the text.
    assert notice.body.count("@") == 1 + address.count("@") - 1
    assert "Deleted user" in notice.body and "Please answer at" in notice.body
    other_message.refresh_from_db()
    assert other_message.sender_email_snapshot == "other@example.com"
    assert Notification.objects.values("title", "body", "context").get(pk=_notice(other_message).pk) == other_before

    mailoutbox.clear()
    send_organization_contact_message_email(str(message.pk))

    (mail,) = mailoutbox
    assert mail.reply_to == []
    assert "Deleted user" in mail.body
    (html, _mime) = mail.alternatives[0]  # type: ignore[attr-defined]
    assert "eply directly to this email" not in mail.body + str(html)
    assert str(mail.body).count(address) == 1  # the text of the message only


@pytest.mark.django_db
def test_a_notice_made_after_the_erasure_has_no_address(
    holder: RevelUser, form_organization: Organization, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The erasure runs between the commit of the message and its after-commit step."""
    with django_capture_on_commit_callbacks() as callbacks:
        message = create_contact_message(form_organization, holder, subject="Question", message="Hello")
    erase_contact_sender(holder)

    with django_capture_on_commit_callbacks(execute=True):
        for callback in callbacks:
            callback()

    notice = _notice(message)
    assert notice.context["sender_email"] == "Deleted user"
    assert "@" not in notice.title + notice.body


@pytest.mark.django_db
@pytest.mark.parametrize("fails_after", [False, True])
def test_a_notice_made_during_the_erasure_loses_the_address(
    holder: RevelUser,
    form_organization: Organization,
    django_capture_on_commit_callbacks: t.Any,
    fails_after: bool,
) -> None:
    """The erasure runs after the step has read the address and before it makes the notifications.

    A failure for a later recipient does not keep the address in the notifications that were made.
    """
    real = notify_org_staff

    def erase_first(**kwargs: t.Any) -> int:
        erase_contact_sender(holder)
        notified = real(**kwargs)
        if fails_after:
            raise RuntimeError("boom")
        return notified

    text = f"Answer to {HOLDER_EMAIL}"
    with patch.object(contact, "notify_org_staff", erase_first), CaptureQueriesContext(connection) as queries:
        with pytest.raises(RuntimeError) if fails_after else nullcontext():
            with django_capture_on_commit_callbacks(execute=True):
                create_contact_message(form_organization, holder, subject="Question", message=text)

    notice = _notice(OrganizationContactMessage.objects.get())
    assert notice.context["sender_email"] == "Deleted user"
    assert notice.context["message_preview"] == text
    assert HOLDER_EMAIL not in notice.title
    # The step locks the message, so it waits for an erasure in progress.
    locks = [q["sql"] for q in queries.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
    assert any('FROM "events_organizationcontactmessage"' in sql for sql in locks)


@pytest.mark.django_db
def test_a_dispatch_does_not_write_the_address_back(
    holder: RevelUser, form_organization: Organization, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The erasure runs after the dispatch has loaded the notification and before it writes the text."""
    with django_capture_on_commit_callbacks(execute=True):
        message = create_contact_message(form_organization, holder, subject="Question", message="Hello")
    notice = _notice(message)
    real = registry.get_template
    erased: list[bool] = []

    def erase_first(notification_type: str) -> t.Any:
        if not erased:
            erased.append(True)
            erase_contact_sender(holder)
        return real(notification_type)

    with patch.object(registry, "get_template", erase_first), CaptureQueriesContext(connection) as queries:
        dispatch_notification(str(notice.pk))

    assert erased
    notice.refresh_from_db()
    assert "Deleted user" in notice.title
    assert "@" not in notice.title + notice.body
    # Two sessions cannot run here, so the locks are pinned: one in the erasure and two in the dispatch, for the text
    # and for the deliveries.
    locks = [
        q["sql"]
        for q in queries.captured_queries
        if 'FROM "notifications_notification"' in q["sql"] and "FOR NO KEY UPDATE" in q["sql"]
    ]
    assert len(locks) == 3
