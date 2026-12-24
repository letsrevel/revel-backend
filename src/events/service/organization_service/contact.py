"""Organization contact concerns: email verification, contact method, and contact messages."""

import html

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.jwt import blacklist as blacklist_token
from accounts.jwt import check_blacklist, create_token
from accounts.models import RevelUser
from accounts.service.account import token_to_payload
from common.email_backend import erased_placeholder_email, is_erased_address
from common.keys import signing_key
from events import schema, tasks
from events.models import Organization, OrganizationContactMessage
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import render_title
from webhooks.service import org_events


def create_and_send_contact_email_verification(
    organization: Organization,
    email: str,
    user: RevelUser,
) -> str:
    """Create verification token and send verification email.

    Args:
        organization: The organization
        email: The email to verify
        user: The user associated with the verification

    Returns:
        The verification token
    """
    verification_payload = schema.VerifyOrganizationContactEmailJWTPayloadSchema(
        organization_id=organization.id,
        user_id=user.id,
        email=email,
        exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
    )
    token = create_token(verification_payload.model_dump(mode="json"), signing_key(), settings.JWT_ALGORITHM)

    # Send verification email
    def send_verification_email() -> None:
        tasks.send_organization_contact_email_verification.delay(
            email=email,
            token=token,
            organization_name=organization.name,
            organization_slug=organization.slug,
        )

    transaction.on_commit(send_verification_email)
    return token


@transaction.atomic
def update_contact_email(organization: Organization, new_email: str, requester: RevelUser) -> str:
    """Update organization contact email and send verification.

    Self-heal: changing to a new (unverified) email forces ``contact_method`` back
    to ``NONE``. This preserves the resolver invariant that a non-NONE contact
    method always points at a verified email, without surprising owners with a
    hard 400 on a normal email-change flow.

    Args:
        organization: The organization to update
        new_email: The new contact email address
        requester: The user requesting the change

    Returns:
        The verification token to be sent via email

    Raises:
        HttpError: If the email is the same as current one
    """
    # Check if email is different from current
    if organization.contact_email and organization.contact_email.lower() == new_email.lower():
        raise HttpError(400, str(_("This is already the contact email for this organization.")))

    # Check if new email matches requester's verified email
    if new_email.lower() == requester.email.lower() and requester.email_verified:
        # Automatically verify since it matches the user's verified email
        organization.contact_email = new_email
        organization.contact_email_verified = True
        organization.save(update_fields=["contact_email", "contact_email_verified"])
        return ""  # No token needed

    # Update the email but mark as unverified, and reset contact_method.
    organization.contact_email = new_email
    organization.contact_email_verified = False
    organization.contact_method = Organization.ContactMethod.NONE
    organization.save(update_fields=["contact_email", "contact_email_verified", "contact_method"])

    # Create verification token and send email
    return create_and_send_contact_email_verification(organization, new_email, requester)


def create_contact_message(
    organization: Organization,
    sender: RevelUser,
    *,
    subject: str,
    message: str,
) -> OrganizationContactMessage:
    """Persist a contact-form submission for an organization.

    The caller is responsible for verifying that the org's ``contact_method``
    is ``FORM``; this function does not re-check the precondition. Sender's
    email is captured from the user record so that downstream delivery uses
    the verified address regardless of later account changes.
    """
    if organization.contact_method != Organization.ContactMethod.FORM:
        raise HttpError(400, str(_("Contact form is not enabled for this organization.")))

    contact_message = OrganizationContactMessage.objects.create(
        organization=organization,
        sender=sender,
        sender_email_snapshot=sender.email,
        subject=subject,
        message=message,
    )
    org_events.emit_contact_message_received(contact_message)
    return contact_message


def erase_contact_sender(user: RevelUser) -> None:
    """Remove the address of ``user`` from the contact messages that the account sent (GDPR Art. 17).

    The message keeps its subject and text. Its sender address becomes the placeholder of the row, and the
    staff notifications about it show "Deleted user". Call it inside the deletion transaction, before the
    delete nulls the sender link.

    Args:
        user: The account that is deleted or erased.
    """
    addresses: dict[str, str] = {}
    messages = OrganizationContactMessage.objects.filter(sender=user).order_by("pk")
    for message in messages.only("pk", "sender_email_snapshot"):
        if is_erased_address(message.sender_email_snapshot):
            continue
        addresses[str(message.pk)] = message.sender_email_snapshot
        OrganizationContactMessage.objects.filter(pk=message.pk).update(
            sender_email_snapshot=erased_placeholder_email(message.pk.hex)
        )
    erase_sender_from_notifications(addresses)


def erase_sender_from_notifications(addresses: dict[str, str]) -> None:
    """Show "Deleted user" in the staff notifications that still name the sender. Call it in a transaction.

    The rows are locked in pk order, as "mark all as read" does, so the two cannot deadlock. The lock also
    waits for a dispatch that is writing the text.

    Args:
        addresses: The address that each contact message had, by message id.
    """
    query = Q()
    for message_id, address in addresses.items():
        # ``contains`` uses the GIN index of the context.
        query |= Q(context__contains={"message_id": message_id, "sender_email": address})
    if not query:
        return
    notifications = (
        Notification.objects.filter(query, notification_type=NotificationType.ORG_CONTACT_MESSAGE_RECEIVED)
        .select_related("user")
        .order_by("pk")
        .select_for_update(of=("self",), no_key=True)
    )
    for notification in notifications:
        _erase_sender_from_notification(notification, addresses[notification.context["message_id"]])


def _erase_sender_from_notification(notification: Notification, address: str) -> None:
    """Show "Deleted user" for the sender in one notification, in the language of its recipient.

    The title is rendered again from the context. In the body only the first occurrence of the address is
    replaced: the sender comes first, and the message preview after it is the sender's own text.
    """
    with translation.override(notification.user.language):
        name = str(_("Deleted user"))
        notification.context["sender_email"] = name
        title = render_title(notification) if notification.title else ""
    body = notification.body
    # The stored body is sanitized markdown, which can hold the address with HTML entities.
    for form in (html.escape(address, quote=False), address):
        if form in body:
            body = body.replace(form, name, 1)
            break
    Notification.objects.filter(pk=notification.pk).update(context=notification.context, title=title, body=body)


def validate_contact_method(organization: Organization, contact_method: Organization.ContactMethod) -> None:
    """Validate that the requested ``contact_method`` is allowed for this org.

    Setting EMAIL or FORM requires a verified contact email. NONE is always
    allowed. Raises ``HttpError(400)`` if the rule is violated.
    """
    if contact_method == Organization.ContactMethod.NONE:
        return
    if not (organization.contact_email and organization.contact_email_verified):
        raise HttpError(
            400,
            str(_("A verified contact email is required to enable a contact method other than NONE.")),
        )


@transaction.atomic
def verify_contact_email(token: str) -> Organization:
    """Verify an organization's contact email.

    Args:
        token: The verification token

    Returns:
        The organization with verified contact email

    Raises:
        HttpError: If token is invalid or organization not found
    """
    payload = token_to_payload(token, schema.VerifyOrganizationContactEmailJWTPayloadSchema)
    check_blacklist(payload.jti)

    # Lock the row and compare in Python (not iexact: DB collation case folding can equate e.g. dotless i
    # with i), so an email change landing between read and write can never get the new address verified.
    organization = Organization.objects.select_for_update().filter(id=payload.organization_id).first()
    if not organization:
        raise HttpError(400, str(_("Organization not found.")))
    if (organization.contact_email or "").lower() != payload.email.lower():
        raise HttpError(400, str(_("This verification link is for a different email address.")))
    organization.contact_email_verified = True
    organization.save(update_fields=["contact_email_verified", "updated_at"])

    blacklist_token(token)

    return organization
