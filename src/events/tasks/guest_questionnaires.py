"""The email of the questionnaire answers that a guest sends (#2118)."""

from uuid import UUID

import structlog
from celery import shared_task
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import gettext as _

from common.models import SiteSettings
from common.tasks import send_email
from common.utils import render_plain_text
from events.models import Event
from events.tasks.attendees import _tenant_sender

logger = structlog.get_logger(__name__)


# ignore_result: with CELERY_RESULT_EXTENDED the result row would store the tokens (#1733).
@shared_task(name="events.tasks.send_guest_questionnaire_confirmation", ignore_result=True)
def send_guest_questionnaire_confirmation(
    email: str, token: str, delete_token: str, event_id: str, language: str
) -> None:
    """Send the email with the link that submits the answers of a guest.

    The email has no text that was typed in the request.

    Args:
        email: The address of the guest.
        token: The confirmation token.
        delete_token: The token of the delete link.
        event_id: The event.
        language: The language of the request. There is no guest account yet that could name one.
    """
    # Imported here: events.service imports this package while it loads.
    from events.service.guest_answers_tokens import confirm_url, delete_url  # noqa: PLC0415

    event = Event.objects.select_related("organization").filter(pk=UUID(event_id)).first()
    if event is None:
        logger.info("guest_questionnaire_confirmation_event_gone", event_id=event_id)
        return
    ctx = {
        "event_name": event.name,
        "confirmation_link": confirm_url(event.organization, token),
        "delete_link": delete_url(event.organization, delete_token),
        "frontend_base_url": SiteSettings.get_solo().frontend_base_url,
    }
    with translation.override(language):
        subject = _("Send your answers for %(event_name)s") % {"event_name": event.name}
        body = render_plain_text("events/emails/guest_questionnaire_confirmation_body.txt", ctx)
        html_body = render_to_string("events/emails/guest_questionnaire_confirmation_body.html", ctx)
    send_email(
        to=email,
        subject=subject,
        body=body,
        html_body=html_body,
        **_tenant_sender(event.organization, "guest_questionnaire_confirmation"),
    )
    logger.info("guest_questionnaire_confirmation_sent", event_id=event_id)
