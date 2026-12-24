"""Signal handlers for organization contact-form messages."""

import typing as t

import structlog
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils.translation import gettext as _

from common.email_backend import is_erased_address
from common.models import SiteSettings
from events.models import OrganizationContactMessage
from events.tasks import send_organization_contact_message_email
from notifications.enums import NotificationType
from notifications.service.notification_helpers import notify_org_staff

logger = structlog.get_logger(__name__)

_MESSAGE_PREVIEW_CHARS = 200


@receiver(post_save, sender=OrganizationContactMessage)
def handle_contact_message_created(
    sender: type[OrganizationContactMessage],
    instance: OrganizationContactMessage,
    created: bool,
    **kwargs: t.Any,
) -> None:
    """On new contact form submission: dispatch email + in-platform notification.

    The transactional email goes to the org's verified contact mailbox with the
    sender's address as Reply-To. The notification dispatch defaults to IN_APP +
    TELEGRAM so staff don't receive a duplicate email of the message body.
    """
    if not created:
        return

    def fire() -> None:
        organization = instance.organization
        send_organization_contact_message_email.delay(message_id=str(instance.id))

        frontend_base_url = SiteSettings.get_solo().frontend_base_url
        admin_url = f"{frontend_base_url}/org/{organization.slug}/admin/contact-messages/{instance.id}"
        message_preview = instance.message[:_MESSAGE_PREVIEW_CHARS]

        with transaction.atomic():
            # The row lock orders this with ``erase_contact_sender``: an erasure after it finds these
            # notifications, and an erasure before it has left the placeholder address here.
            rows = OrganizationContactMessage.objects.select_for_update(no_key=True).filter(pk=instance.pk)
            sender_email = rows.values_list("sender_email_snapshot", flat=True).first()
            if sender_email is None:  # deleted before this step
                return
            notified = notify_org_staff(
                organization_id=organization.id,
                notification_type=NotificationType.ORG_CONTACT_MESSAGE_RECEIVED,
                context={
                    "message_id": str(instance.id),
                    "organization_id": str(organization.id),
                    "organization_name": organization.name,
                    "sender_email": _("Deleted user") if is_erased_address(sender_email) else sender_email,
                    "subject": instance.subject,
                    "message_preview": message_preview,
                    "admin_url": admin_url,
                },
                sender=handle_contact_message_created,
            )

        logger.info(
            "organization_contact_message_dispatched",
            message_id=str(instance.id),
            organization_id=str(organization.id),
            recipient_count=notified,
        )

    transaction.on_commit(fire)
