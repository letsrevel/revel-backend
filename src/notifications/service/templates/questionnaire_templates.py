"""Templates for questionnaire-related notifications."""

import typing as t
from uuid import UUID

from django.template.loader import render_to_string
from django.utils.translation import gettext as _

from common.utils import render_plain_text
from events.service.guest_answers_tokens import delete_url_for_submission, invitation_link_for_submission
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.base import NotificationTemplate
from notifications.service.templates.registry import register_template


class QuestionnaireSubmittedTemplate(NotificationTemplate):
    """Template for QUESTIONNAIRE_SUBMITTED notification (to staff)."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title."""
        ctx = notification.context
        return _("New Questionnaire Submission: %(name)s") % {"name": ctx.get("questionnaire_name", "")}

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        ctx = notification.context
        return _("New Questionnaire Submission - %(name)s") % {"name": ctx.get("questionnaire_name", "")}


class QuestionnaireEvaluationTemplate(NotificationTemplate):
    """Template for QUESTIONNAIRE_EVALUATION_RESULT notification (to user)."""

    def get_in_app_title(self, notification: Notification) -> str:
        """Get title for in-app display."""
        ctx = notification.context
        status = ctx.get("evaluation_status", "")
        questionnaire_name = ctx.get("questionnaire_name", "")

        if status == "APPROVED":
            return _("✅ Questionnaire Approved: %(name)s") % {"name": questionnaire_name}
        if status == "REJECTED":
            return _("❌ Questionnaire Not Approved: %(name)s") % {"name": questionnaire_name}
        return _("Questionnaire Evaluation: %(name)s") % {"name": questionnaire_name}

    def get_email_subject(self, notification: Notification) -> str:
        """Get email subject."""
        ctx = notification.context
        return _("Questionnaire Evaluation Result - %(name)s") % {"name": ctx.get("questionnaire_name", "")}

    def get_email_text_body(self, notification: Notification) -> str:
        """The text body. A guest also gets the link that deletes the answers (#2118)."""
        template_name = f"notifications/email/{notification.notification_type}.txt"
        return render_plain_text(template_name, self._email_context(notification))

    def get_email_html_body(self, notification: Notification) -> str:
        """The HTML body. A guest also gets the link that deletes the answers (#2118)."""
        template_name = f"notifications/email/{notification.notification_type}.html"
        return render_to_string(template_name, self._email_context(notification))

    def _email_context(self, notification: Notification) -> dict[str, t.Any]:
        # Built here, not in Notification.context: the link is not stored.
        submission_id = notification.context.get("submission_id")
        delete_url = delete_url_for_submission(submission_id) if submission_id else None
        template_context = {**self._get_template_context(notification), "delete_answers_url": delete_url}
        context = template_context["context"]
        # An approved guest has no account that opens a private event: the email link carries the invitation.
        if notification.user.guest and context.get("evaluation_status") == "APPROVED" and context.get("event_url"):
            link = invitation_link_for_submission(UUID(str(submission_id))) if submission_id else None
            if link:
                template_context["context"] = {**context, "event_url": f"{context['event_url']}?et={link}"}
        return template_context


# Register templates
register_template(NotificationType.QUESTIONNAIRE_SUBMITTED, QuestionnaireSubmittedTemplate())
register_template(NotificationType.QUESTIONNAIRE_EVALUATION_RESULT, QuestionnaireEvaluationTemplate())
