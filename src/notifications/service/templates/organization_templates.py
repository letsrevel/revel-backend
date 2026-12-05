"""Templates for organization-related notifications."""

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.base import NotificationTemplate
from notifications.service.templates.registry import register_template


class OrgAnnouncementTemplate(NotificationTemplate):
    """Template for ORG_ANNOUNCEMENT notification."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        org_name = notification.context.get("organization_name", "")
        announcement_title = notification.context.get("announcement_title", "")
        return _("%(org)s: %(title)s") % {"org": org_name, "title": announcement_title}

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        org_name = notification.context.get("organization_name", "")
        announcement_title = notification.context.get("announcement_title", "")
        return _("%(org)s - %(title)s") % {"org": org_name, "title": announcement_title}


class OrgContactMessageReceivedTemplate(NotificationTemplate):
    """Template for ORG_CONTACT_MESSAGE_RECEIVED notification (to org admins)."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        org_name = notification.context.get("organization_name", "")
        sender_email = notification.context.get("sender_email", "")
        return _("New contact message for %(org)s from %(sender)s") % {"org": org_name, "sender": sender_email}

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject (only used if a user opts EMAIL channel in)."""
        org_name = notification.context.get("organization_name", "")
        return _("New contact message: %(org)s") % {"org": org_name}


class OrgSetupNudgeTemplate(NotificationTemplate):
    """Template for ORG_SETUP_NUDGE (to the org owner); copy branches on ``context.trigger``.

    The ``check_in`` trigger is a personal, plain-text note (no HTML alternative, no button)
    so it reads like the founder wrote it, not like a campaign.
    """

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        return self.get_email_subject(notification)

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        ctx = notification.context
        params = {"org": ctx.get("organization_name", ""), "event": ctx.get("event_name", "")}
        match ctx.get("trigger"):
            case "draft_event":
                return _('Your draft "%(event)s" is still waiting') % params
            case "private_profile":
                return _("Only you can see %(org)s on Revel") % params
            case "no_events":
                return _("Your first event on %(org)s") % params
            case "check_in":
                return _("A quick question about %(org)s") % params
            case "dormant":
                return _("Planning the next %(org)s event?") % params
            case _:
                return _("A note about %(org)s") % params

    def get_email_html_body(self, notification: Notification) -> str | None:
        """Plain text only for the personal check-in; branded HTML otherwise."""
        if notification.context.get("trigger") == "check_in":
            return None
        return super().get_email_html_body(notification)


class OrgCustomDomainActiveTemplate(NotificationTemplate):
    """Template for ORG_CUSTOM_DOMAIN_ACTIVE (to the org owner, #1148)."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        return self.get_email_subject(notification)

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        ctx = notification.context
        return _("%(hostname)s is now live for %(org)s") % {
            "hostname": ctx.get("hostname", ""),
            "org": ctx.get("organization_name", ""),
        }


class OrgCustomDomainFailedTemplate(NotificationTemplate):
    """Template for ORG_CUSTOM_DOMAIN_FAILED (to the org owner, #1148); copy branches on ``context.was_live``."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        return self.get_email_subject(notification)

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        ctx = notification.context
        params = {"hostname": ctx.get("hostname", ""), "org": ctx.get("organization_name", "")}
        if ctx.get("was_live"):
            return _("%(hostname)s stopped working for %(org)s") % params
        return _("%(hostname)s could not be activated for %(org)s") % params


class WebhookDestinationChangedTemplate(NotificationTemplate):
    """Template for WEBHOOK_DESTINATION_CHANGED (to the org owner, #1682); copy branches on ``context.action``."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        return self.get_email_subject(notification)

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        ctx = notification.context
        params = {"name": ctx.get("destination_name", ""), "org": ctx.get("organization_name", "")}
        if ctx.get("action") == "created":
            return _('Webhook destination "%(name)s" was added to %(org)s') % params
        if ctx.get("action") == "secret_rotated":
            return _('The signing secret of webhook destination "%(name)s" was replaced for %(org)s') % params
        return _('The target of webhook destination "%(name)s" changed for %(org)s') % params


class WebhookDestinationDisabledTemplate(NotificationTemplate):
    """Template for WEBHOOK_DESTINATION_DISABLED (to the org owner, #1682)."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        return self.get_email_subject(notification)

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        ctx = notification.context
        return _('Webhook destination "%(name)s" was disabled for %(org)s') % {
            "name": ctx.get("destination_name", ""),
            "org": ctx.get("organization_name", ""),
        }


class FiscalDocumentSkippedTemplate(NotificationTemplate):
    """Template for FISCAL_DOCUMENT_SKIPPED (daily digest to the owner and ticket staff, #1073)."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        return self.get_email_subject(notification)

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        ctx = notification.context
        count = int(ctx.get("document_count", 0))
        return ngettext(
            "%(org)s: %(count)d document to issue yourself",
            "%(org)s: %(count)d documents to issue yourself",
            count,
        ) % {"org": ctx.get("organization_name", ""), "count": count}


# Register templates
register_template(NotificationType.ORG_ANNOUNCEMENT, OrgAnnouncementTemplate())
register_template(NotificationType.ORG_CONTACT_MESSAGE_RECEIVED, OrgContactMessageReceivedTemplate())
register_template(NotificationType.ORG_SETUP_NUDGE, OrgSetupNudgeTemplate())
register_template(NotificationType.FISCAL_DOCUMENT_SKIPPED, FiscalDocumentSkippedTemplate())
register_template(NotificationType.ORG_CUSTOM_DOMAIN_ACTIVE, OrgCustomDomainActiveTemplate())
register_template(NotificationType.ORG_CUSTOM_DOMAIN_FAILED, OrgCustomDomainFailedTemplate())
register_template(NotificationType.WEBHOOK_DESTINATION_CHANGED, WebhookDestinationChangedTemplate())
register_template(NotificationType.WEBHOOK_DESTINATION_DISABLED, WebhookDestinationDisabledTemplate())
