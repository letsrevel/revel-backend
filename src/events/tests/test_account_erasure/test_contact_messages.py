"""The contact-form messages of a deleted account keep their text and drop the sender's address."""

import typing as t
from datetime import timedelta

import pytest
from django.core.mail import EmailMessage
from django.urls import reverse

from accounts.models import RevelUser
from common.email_backend import is_erased_address
from conftest import RevelUserFactory
from events.models import Event, Organization, OrganizationContactMessage
from events.tasks import send_organization_contact_message_email
from events.tests.test_account_erasure.conftest import HOLDER_EMAIL, client_for, delete_through_api, make_ticket
from notifications.enums import NotificationType
from notifications.models import Notification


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
    assert str(mail.body).count(address) == 1  # the text of the message only
