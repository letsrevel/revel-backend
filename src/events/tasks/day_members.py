"""Day memberships for other people (#2072): the emails, and the clean-up of persons who did not check in.

The email tasks take row ids only, keep no result and log no name, address or subject.
"""

import structlog
from celery import Task, shared_task
from django.core.cache import cache
from django.utils import timezone, translation

from accounts.utils.language import recipient_language
from common.exception_logging import error_summary, traceback_without_text
from common.tasks import send_email
from events.models import Event, Ticket, TicketDayMember
from events.service import day_member_cancellation, day_member_email, day_member_files, day_member_service
from events.tasks.attendees import _tenant_sender
from events.utils.frontend_urls import frontend_base_url_for
from notifications.service.email_policy import suppression_for

logger = structlog.get_logger(__name__)


def _row_to_email(row_id: str) -> TicketDayMember | None:
    """The row, only while its email is still due."""
    return (
        TicketDayMember.objects.select_related("ticket__user", "ticket__event__organization", "ticket__event__city")
        .filter(
            pk=row_id,
            state=TicketDayMember.State.WAITING,
            emailed_at__isnull=True,
            email_failed_at__isnull=True,
            ticket__status=Ticket.TicketStatus.ACTIVE,
        )
        .exclude(ticket__event__status=Event.EventStatus.CANCELLED)
        .first()
    )


def _mark(row_id: str, column: str) -> None:
    """Stamp ``emailed_at`` or ``email_failed_at``."""
    now = timezone.now()
    TicketDayMember.objects.filter(pk=row_id).update(**{column: now, "updated_at": now})


@shared_task(name="events.send_day_member_email", bind=True, max_retries=3, ignore_result=True)
def send_day_member_email(self: Task, row_id: str) -> None:  # type: ignore[type-arg]
    """Email the person of a ticket their link.

    It sends nothing when the person deleted their data or has the email, or when the ticket is not
    ACTIVE. A suppressed address and a send that failed 3 retries (1, 2 and 4 minutes) both set only
    ``email_failed_at``, so the two cannot be told apart.
    """
    row = _row_to_email(row_id)
    if row is None:
        # Release the mark, then read again: a ticket that became ACTIVE in between is not lost.
        cache.delete(day_member_email.queued_key(row_id))
        row = _row_to_email(row_id)
    if row is None:
        logger.info("day_member_email_skipped", row_id=row_id)
        return
    if suppression_for(row.email, include_opt_out=True) is not None:
        _mark(row_id, "email_failed_at")
        logger.info("day_member_email_not_sent", row_id=row_id)
        return
    failed = False
    try:
        with translation.override(recipient_language(user=row.ticket.user)):
            message = day_member_email.render_person_email(row)
        sender = _tenant_sender(row.ticket.event.organization, "day_member_ticket")
        # The person has no account, so the unsubscribe link is their own page, not the preferences page.
        pass_url = (
            f"{frontend_base_url_for(row.ticket.event.organization)}/day-member-pass"
            f"?token={day_member_service.make_token(row)}"
        )
        sender["headers"] = {**sender.get("headers", {}), "List-Unsubscribe": f"<{pass_url}>"}
        send_email(
            to=row.email,
            subject=message.subject,
            body=message.body,
            html_body=message.html_body,
            # Made here from the row, so that no file goes through the broker.
            attachments=day_member_files.email_attachments(row),
            log=False,
            **sender,
        )
    except Exception as exc:
        logger.error(
            "day_member_email_failed",
            row_id=row_id,
            error=error_summary(exc),
            exception=traceback_without_text(exc),
        )
        failed = True
    # Outside the except block: a retry raised inside it would carry the exception text, which can hold the address.
    if failed and self.request.retries < (self.max_retries or 0):
        raise self.retry(countdown=2**self.request.retries * 60)
    _mark(row_id, "email_failed_at" if failed else "emailed_at")


@shared_task(name="events.erase_unconfirmed_day_members")
def erase_unconfirmed_day_members() -> int:
    """Delete the data that is due, and repair what was lost: cancelled events and ticket emails. Logs ids only."""
    now = timezone.now()
    erased = day_member_service.erase_due(now)
    if erased:
        logger.info("day_members_erased", count=len(erased), row_ids=[str(pk) for pk in erased])
    if due := day_member_cancellation.finish_cancelled_events():
        logger.warning("day_members_of_cancelled_events_finished", emails_due=due)
    if requeued := day_member_email.requeue_lost(now):
        logger.warning("day_member_emails_requeued", count=requeued)
    return len(erased)
