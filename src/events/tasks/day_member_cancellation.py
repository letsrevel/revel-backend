"""Day memberships for other people (#2072): the cancellation of their tickets.

The tasks take ids only, keep no result and log no name, address or subject.
"""

import structlog
from celery import Task, shared_task
from django.utils import translation

from accounts.utils.language import recipient_language
from common.exception_logging import error_summary, traceback_without_text
from common.tasks import send_email
from events.service import day_member_cancellation as cancellation
from events.tasks.attendees import _tenant_sender
from notifications.service.email_policy import suppression_for

logger = structlog.get_logger(__name__)


@shared_task(name="events.cancel_day_members_of_event", ignore_result=True)
def cancel_day_members_of_event(event_id: str) -> None:
    """Cancel the persons of a cancelled event. Nothing happens if the event was opened again."""
    if due := cancellation.cancel_for_event(event_id):
        logger.info("day_members_of_event_cancelled", event_id=event_id, emails_due=due)


@shared_task(name="events.send_day_member_cancelled_email", bind=True, max_retries=3, ignore_result=True)
def send_day_member_cancelled_email(self: Task, row_id: str) -> None:  # type: ignore[type-arg]
    """Tell the person of a ticket that it is cancelled, once, then delete their data.

    The send is claimed (``emailed_at`` emptied) and committed before it starts, so a second message or worker
    sends nothing. A send that raises is tried again, so the person can get two emails when the mail server took the
    message but the connection ended before its answer. After a crash:

    - before the claim: a redelivery sends; without one, the hourly clean-up erases and no email goes out;
    - between the claim and the erase (during or after the send): no further send; the clean-up erases;
    - between a failed send and its retry: the retry sends if it was published, else the clean-up erases.

    A suppressed address is erased without a send. A send that failed 3 retries (1, 2 and 4 minutes) is erased.
    """
    row = cancellation.row_to_email(row_id)
    if row is None:
        logger.info("day_member_cancelled_email_skipped", row_id=row_id)
        return
    if suppression_for(row.email, include_opt_out=True) is not None:
        cancellation.erase_cancelled(row.pk, row.ticket_id)
        logger.info("day_member_cancelled_email_not_sent", row_id=row_id)
        return
    if not cancellation.claim(row_id):
        return
    failed = False
    try:
        with translation.override(recipient_language(user=row.ticket.user)):
            message = cancellation.render_cancellation_email(row)
        sender = _tenant_sender(row.ticket.event.organization, "day_member_cancelled")
        sender["headers"] = {
            **sender.get("headers", {}),
            "List-Unsubscribe": cancellation.unsubscribe_header(row),
        }
        send_email(
            to=row.email,
            subject=message.subject,
            body=message.body,
            html_body=message.html_body,
            log=False,
            **sender,
        )
    except Exception as exc:
        logger.error(
            "day_member_cancelled_email_failed",
            row_id=row_id,
            error=error_summary(exc),
            exception=traceback_without_text(exc),
        )
        failed = True
    # Outside the except block: a retry raised inside it would carry the exception text, which can hold the address.
    if failed and self.request.retries < (self.max_retries or 0):
        cancellation.release_claim(row_id)
        raise self.retry(countdown=2**self.request.retries * 60)
    cancellation.erase_cancelled(row.pk, row.ticket_id)
