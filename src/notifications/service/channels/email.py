"""Email notification channel implementation."""

import base64
import traceback
from smtplib import SMTPException

import structlog
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from common.email_redaction import redact_link_tokens
from common.exception_logging import error_summary, traceback_without_text
from common.models import EmailLog, SiteSettings
from common.tasks import to_safe_email_address
from common.utils import with_message_id
from notifications.enums import (
    ERASED_ACCOUNT_EMAIL_TYPES,
    GUEST_REQUIRED_EMAIL_TYPES,
    MANDATORY_TYPES,
    ORG_SENDER_TYPES,
    PLATFORM_LIST_UNSUBSCRIBE_TYPES,
    TENANT_ORG_SENDER_TYPES,
    DeliveryChannel,
    DeliveryStatus,
)
from notifications.models import Notification, NotificationDelivery
from notifications.service.channels.base import NotificationChannel
from notifications.service.email_policy import may_email, recipient_address, suppression_for
from notifications.service.org_sender import (
    build_list_unsubscribe_headers,
    build_preferences_list_unsubscribe_header,
    is_white_label_tenant,
    org_from_address,
    org_reply_to,
    resolve_sender_org,
)
from notifications.service.unsubscribe import generate_unsubscribe_token, token_for_notification

logger = structlog.get_logger(__name__)


class EmailChannel(NotificationChannel):
    """Email notification channel."""

    def get_channel_name(self) -> str:
        """Return channel name."""
        return DeliveryChannel.EMAIL

    def can_deliver(self, notification: Notification) -> bool:
        """Check if email can be sent to user.

        Args:
            notification: The notification to check

        Returns:
            True if email can be delivered
        """
        if not recipient_address(notification.user):
            logger.warning(
                "user_missing_email",
                notification_id=str(notification.id),
                user_id=str(notification.user.id),
            )
            return False

        if notification.user.erased_at:
            # Preferences do not apply: the dispatcher allows only the cancellation and refund types.
            return notification.notification_type in ERASED_ACCOUNT_EMAIL_TYPES

        # One shared preference check (silence, email switch, per-type disables;
        # mandatory types bypass them) — see email_policy.may_email (#1030).
        if not may_email(notification.user, notification.notification_type):
            logger.debug(
                "email_not_allowed_by_preferences",
                notification_id=str(notification.id),
                notification_type=notification.notification_type,
                user_id=str(notification.user.id),
            )
            return False

        return True

    def deliver(self, notification: Notification, delivery: NotificationDelivery) -> bool:
        """Send email notification.

        Args:
            notification: The notification to deliver
            delivery: The delivery record to update

        Returns:
            True if delivery succeeded
        """
        from django.utils import translation

        delivery.attempted_at = timezone.now()
        delivery.retry_count += 1

        address = recipient_address(notification.user)
        suppression = suppression_for(address)
        if suppression is not None:
            # Permanent: returning False (no raise) means no Celery retry, and
            # retry_failed_deliveries skips rows carrying suppression_reason.
            delivery.status = DeliveryStatus.FAILED
            delivery.metadata["suppression_reason"] = suppression.reason
            delivery.error_message = f"suppressed:{suppression.reason}"
            delivery.save(
                update_fields=["status", "metadata", "error_message", "retry_count", "attempted_at", "updated_at"]
            )
            logger.info(
                "email_notification_suppressed",
                notification_id=str(notification.id),
                user_id=str(notification.user.id),
                reason=suppression.reason,
            )
            return False

        try:
            # Get email template
            from notifications.service.templates.registry import get_template

            template = get_template(notification.notification_type)

            # Get user's language
            user_language = getattr(notification.user, "language", settings.LANGUAGE_CODE)

            # Render email content in user's language
            with translation.override(user_language):
                subject = template.get_email_subject(notification)
                text_body = template.get_email_text_body(notification)
                html_body = template.get_email_html_body(notification)
                attachments = template.get_email_attachments(notification)

            # Get safe recipient email
            site_settings = SiteSettings.get_solo()
            recipient = to_safe_email_address(address, site_settings=site_settings)

            from_email, reply_to, headers = self._envelope(notification, delivery)
            headers = with_message_id(headers, from_email)

            # Build email
            email_msg = EmailMultiAlternatives(
                subject=subject,
                body=text_body,
                from_email=from_email,
                to=[recipient],
                reply_to=reply_to,
                headers=headers,
            )

            if html_body:
                email_msg.attach_alternative(html_body, "text/html")

            # Attach files
            for filename, attachment_data in attachments.items():
                email_msg.attach(
                    filename,
                    base64.b64decode(attachment_data["content_base64"]),
                    attachment_data["mimetype"],
                )

            # Send
            email_msg.send(fail_silently=False)

            # Create EmailLog
            email_log = EmailLog(to=recipient, subject=subject)
            # The log keeps no live one-time link (#1723); the message sent above is unchanged.
            email_log.set_body(body=redact_link_tokens(text_body))
            if html_body:
                email_log.set_html(html_body=redact_link_tokens(html_body))
            email_log.save()

            # Update delivery record
            delivery.status = DeliveryStatus.SENT
            delivery.delivered_at = timezone.now()
            delivery.metadata["email_log_id"] = str(email_log.id)
            delivery.save(
                update_fields=[
                    "status",
                    "delivered_at",
                    "metadata",
                    "retry_count",
                    "attempted_at",
                    "updated_at",
                ]
            )

            logger.info(
                "email_notification_sent",
                notification_id=str(notification.id),
                notification_type=notification.notification_type,
                user_id=str(notification.user.id),
                email_log_id=str(email_log.id),
            )

            return True

        except Exception as e:
            delivery.status = DeliveryStatus.FAILED
            delivery.error_message = traceback.format_exc()
            delivery.save(update_fields=["status", "error_message", "retry_count", "attempted_at", "updated_at"])

            logger.error(
                "email_notification_failed",
                notification_id=str(notification.id),
                notification_type=notification.notification_type,
                user_id=str(notification.user.id),
                error=error_summary(e),
                exception=traceback_without_text(e),
                retry_count=delivery.retry_count,
            )

            return False

    @staticmethod
    def _envelope(notification: Notification, delivery: NotificationDelivery) -> tuple[str, list[str], dict[str, str]]:
        """Sender, Reply-To and extra headers for a notification email.

        Org-sender types whose organization resolves go out as ``"<Org> via Revel"``
        with the org's verified Reply-To, one-click List-Unsubscribe and a Feedback-ID;
        everything else uses the system sender. Attendee transactional types
        (``TENANT_ORG_SENDER_TYPES``) get the org sender and Reply-To too, but only for
        white-label tenant orgs, and keep the platform List-Unsubscribe (#1155). Resolving the org
        for these types is one organization lookup per email, tenant or not. Platform list
        types (Revel's own opt-out-able nudges) keep the system sender but add one-click
        List-Unsubscribe and a human Reply-To.

        Every email carries a Revel ``List-Unsubscribe`` header, otherwise Brevo injects its own
        one-click header and a client "Unsubscribe" click globally blocks the address (#1137).
        Other non-mandatory types get the one-click header; mandatory types, and the types that a guest
        always gets (for a guest), only point at the preferences page, with no ``List-Unsubscribe-Post``,
        so a click can't switch anything off.
        ``X-Mailin-custom`` lets provider webhooks correlate bounces/complaints back to the
        delivery (and org).
        """
        headers = {"X-Mailin-custom": f"delivery:{delivery.id}"}
        notification_type = notification.notification_type
        if notification_type in PLATFORM_LIST_UNSUBSCRIBE_TYPES:
            token = token_for_notification(notification)
            headers.update(build_list_unsubscribe_headers(token))
            reply_to = [settings.ORG_NUDGE_REPLY_TO] if settings.ORG_NUDGE_REPLY_TO else []
            return settings.DEFAULT_FROM_EMAIL, reply_to, headers

        tenant_org = None
        if notification_type in ORG_SENDER_TYPES:
            org = resolve_sender_org(notification)
            if org is not None:
                token = generate_unsubscribe_token(
                    notification.user, notification_type=notification_type, organization_id=org.id
                )
                headers.update(build_list_unsubscribe_headers(token))
                headers["Feedback-ID"] = f"{org.slug}:{notification_type}:revel"
                headers["X-Mailin-custom"] = f"delivery:{delivery.id}|org:{org.id}"
                return org_from_address(org), org_reply_to(org), headers
        elif notification_type in TENANT_ORG_SENDER_TYPES:
            org = resolve_sender_org(notification)
            tenant_org = org if org is not None and is_white_label_tenant(org) else None

        # Unsubscribe headers are always the platform ones, whoever the sender is: no account-level
        # token ever points at a tenant domain, and mail that can't be switched off never gets a one-click header.
        token = token_for_notification(notification)
        if notification_type in MANDATORY_TYPES or (
            notification.user.guest and notification_type in GUEST_REQUIRED_EMAIL_TYPES
        ):
            headers.update(build_preferences_list_unsubscribe_header(token))
        else:
            headers.update(build_list_unsubscribe_headers(token))
        if tenant_org is not None:  # white-label tenant transactional mail (#1155)
            headers["Feedback-ID"] = f"{tenant_org.slug}:{notification_type}:revel"
            headers["X-Mailin-custom"] = f"delivery:{delivery.id}|org:{tenant_org.id}"
            return org_from_address(tenant_org), org_reply_to(tenant_org), headers
        return settings.DEFAULT_FROM_EMAIL, [], headers

    def should_retry(self, error: Exception) -> bool:
        """Determine if email delivery should be retried.

        Args:
            error: The exception that was raised

        Returns:
            True if delivery should be retried
        """
        retryable = (SMTPException, OSError, TimeoutError, ConnectionError)
        return isinstance(error, retryable)
