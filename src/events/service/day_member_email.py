"""The emails about tickets for other people (#2072).

This module queues the emails and renders them. ``events.tasks.day_members`` sends them. The email to the person
holds their data: only row ids and the generation go to the broker and the logs.
"""

import dataclasses
import typing as t
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import SafeString
from django.utils.text import Truncator

from accounts.models import RevelUser
from common.exception_logging import error_summary, traceback_without_text
from common.fields import render_markdown
from common.models import SiteSettings
from common.templatetags.markdown_tags import html_to_text
from common.utils import render_plain_text
from events.models import Event, Organization, ResourceVisibility, Ticket, TicketDayMember
from events.service import day_member_copy as copy
from events.service import day_member_service, day_member_texts
from events.utils import format_event_datetime
from events.utils.day_member_names import safe_person_name
from events.utils.frontend_urls import frontend_base_url_for

logger = structlog.get_logger(__name__)

# Longer required texts are not put into the email: it then lists them with a link to the page.
MAX_FULL_TEXT_CHARS = 5_000
_TEXT_TITLE_CHARS = 80
# How long one queued email blocks a second dispatch. It is far longer than all retries of the task.
_QUEUED_SECONDS = 3600
# One purchase can issue several tickets at once: they give one email to the buyer.
_BUYER_LINK_SECONDS = 60
# Never MEMBERS_ONLY or STAFF_ONLY: the person is neither.
PLACE_SHOWN_TO = (
    ResourceVisibility.PUBLIC,
    ResourceVisibility.UNLISTED,
    ResourceVisibility.PRIVATE,
    ResourceVisibility.ATTENDEES_ONLY,
)


@dataclasses.dataclass(frozen=True, slots=True)
class Message:
    """One rendered email, ready for ``send_email``."""

    subject: str
    body: str
    html_body: str


# --- Queueing ---


def queued_key(row_id: UUID | str, generation: int) -> str:
    """The cache key that marks the email of a person as queued."""
    return f"day-member-email-queued:{row_id}:{generation}"


def _has_no_person_loaded(ticket: Ticket) -> bool:
    """Whether the loaded instance already says that the ticket has no person. No query."""
    return Ticket.day_member.is_cached(ticket) and getattr(ticket, "day_member", None) is None


def queue_for_tickets(tickets: Sequence[Ticket]) -> None:
    """Queue the email to the person of each ticket that is now ACTIVE and whose person waits for one.

    Call it in the transaction that makes the tickets ACTIVE, or that changes a person. It locks the rows, freezes
    the texts, counts the limits and dispatches after the commit. Tickets without a person are ignored. A row that
    has ``emailed_at`` or ``email_failed_at`` is not queued again.
    """
    ticket_ids = [ticket.pk for ticket in tickets if not _has_no_person_loaded(ticket)]
    if not ticket_ids:
        return
    with transaction.atomic():
        rows = list(
            TicketDayMember.objects.select_for_update(of=("self",))
            .select_related("ticket__event", "ticket__tier")
            .filter(
                ticket_id__in=ticket_ids,
                ticket__status=Ticket.TicketStatus.ACTIVE,
                state=TicketDayMember.State.WAITING,
                emailed_at__isnull=True,
                email_failed_at__isnull=True,
            )
            .order_by("pk")
        )
        if not rows:
            return
        frozen: dict[UUID, list[dict[str, t.Any]]] = {}  # the texts are the same for every ticket of a tier
        now = timezone.now()
        for row in rows:
            tier_id = row.ticket.tier_id
            if tier_id not in frozen:
                day_member_texts.freeze(row, row.ticket.event, row.ticket.tier)
                frozen[tier_id] = row.shown_texts
            row.shown_texts = frozen[tier_id]
            row.updated_at = now
        TicketDayMember.objects.bulk_update(rows, ["shown_texts", "updated_at"])
        for row in rows:
            _dispatch_after_commit(row.pk, row.generation, row.ticket.user_id, row.email)


def _dispatch_after_commit(row_id: UUID, generation: int, buyer_id: UUID, email: str) -> None:
    def dispatch() -> None:
        from events.tasks.day_members import send_day_member_email  # noqa: PLC0415  (the tasks import this module)

        key = queued_key(row_id, generation)
        # Claimed after the commit, so that a rollback leaves no mark. A second call sends nothing.
        if not cache.add(key, 1, timeout=_QUEUED_SECONDS):
            return
        try:
            day_member_service.charge(buyer_id, email)
            send_day_member_email.delay(str(row_id), generation)
        except Exception as exc:
            cache.delete(key)
            logger.error(
                "day_member_email_dispatch_failed",
                row_id=str(row_id),
                error=error_summary(exc),
                exception=traceback_without_text(exc),
            )

    transaction.on_commit(dispatch, robust=True)


def requeue_lost(now: datetime) -> int:
    """Queue again the emails whose dispatch was lost (a broker outage), for events that are not over.

    Without it the person never gets the email, and the door refuses them. Returns the number of tickets.
    """
    tickets = list(
        Ticket.objects.filter(
            status=Ticket.TicketStatus.ACTIVE,
            event__end__gt=now,
            day_member__state=TicketDayMember.State.WAITING,
            day_member__emailed_at__isnull=True,
            day_member__email_failed_at__isnull=True,
            day_member__updated_at__lt=now - timedelta(seconds=_QUEUED_SECONDS),
        )
        .exclude(event__status=Event.EventStatus.CANCELLED)
        .only("pk")
    )
    queue_for_tickets(tickets)
    return len(tickets)


def queue_guest_buyer_link(row: TicketDayMember) -> None:
    """Queue the email with the signed page link to a buyer who has no login. Does nothing for a full account.

    The text depends on the row: a person who deleted their data, else a purchase. Calls for one buyer, event and
    text within a minute give one email.
    """
    ticket = row.ticket
    if not ticket.user.guest:
        return
    buyer_id, event_id = ticket.user_id, ticket.event_id
    deleted = row.state == TicketDayMember.State.ERASED and row.erased_reason == TicketDayMember.ErasedReason.PERSON

    def dispatch() -> None:
        from events.tasks.day_members import send_day_member_buyer_link  # noqa: PLC0415  (the tasks import this module)

        key = f"day-member-buyer-link:{buyer_id}:{event_id}:{int(deleted)}"
        if not cache.add(key, 1, timeout=_BUYER_LINK_SECONDS):
            return
        try:
            send_day_member_buyer_link.delay(str(buyer_id), str(event_id), deleted)
        except Exception as exc:
            cache.delete(key)
            logger.error(
                "day_member_buyer_link_dispatch_failed",
                buyer_id=str(buyer_id),
                event_id=str(event_id),
                error=error_summary(exc),
                exception=traceback_without_text(exc),
            )

    transaction.on_commit(dispatch, robust=True)


# --- Rendering. Call inside ``translation.override``. ---


def contact_email_for(organization: Organization) -> str | None:
    """The address that the person can write to: the verified contact of the organizer, else our support."""
    if organization.contact_email and organization.contact_email_verified:
        return str(organization.contact_email)
    return SiteSettings.get_solo().support_email or None


def _buyer_name(buyer: RevelUser) -> str:
    """The buyer's name when it is a name, else "". Never the email or the username."""
    return safe_person_name(buyer.preferred_name) or safe_person_name(buyer.get_full_name())


def _privacy_url() -> str:
    return f"{SiteSettings.get_solo().frontend_base_url.rstrip('/')}/legal/privacy"


def _data_values(row: TicketDayMember) -> dict[str, str]:
    """The values of ``EMAIL_DATA``, without the privacy link."""
    organization = row.ticket.event.organization
    name = organization.name
    contact = contact_email_for(organization)
    if contact is None:
        controller = name
    else:
        if not (organization.contact_email_verified and contact == organization.contact_email):
            contact = str(copy.EMAIL_SUPPORT_CONTACT).format(email=contact, organizer=name)
        controller = str(copy.EMAIL_CONTROLLER).format(organizer=name, contact=contact)
    return {
        "controller": controller,
        "organizer": name,
        "buyer": _buyer_name(row.ticket.user) or str(copy.EMAIL_UNNAMED_BUYER_INLINE),
        "record": str(copy.EMAIL_RECORD_WITH_TEXTS if row.shown_texts else copy.EMAIL_RECORD_NO_TEXTS),
    }


def data_notice(row: TicketDayMember) -> str:
    """The "Your data" part of the email as markdown, in the active language, for the person's page.

    Load the row with ``ticket__user`` and ``ticket__event__organization``.
    """
    url = _privacy_url()
    text = str(copy.EMAIL_DATA).format(**_data_values(row), privacy_url=f"[{url}]({url})")
    return f"**{copy.EMAIL_DATA_HEADING}** {text}"


def _place(event: Event) -> str:
    return event.full_address() if event.visibility_flags.address_visibility in PLACE_SHOWN_TO else ""


def _title(text: str) -> str:
    """One line for a long text: its first line (usually the heading), shortened."""
    plain = html_to_text(render_markdown(text)).strip()
    return Truncator(plain.partition("\n")[0]).chars(_TEXT_TITLE_CHARS)


def render_person_email(row: TicketDayMember) -> Message:
    """The email to the person.

    Args:
        row: A waiting row, loaded with ``ticket__user``, ``ticket__event__organization`` and
            ``ticket__event__city``.
    """
    event = row.ticket.event
    organization = event.organization
    buyer = _buyer_name(row.ticket.user)
    pass_url = f"{frontend_base_url_for(organization)}/day-member-pass?token={day_member_service.make_token(row)}"
    texts = day_member_texts.shown(row)
    full = sum(map(len, texts)) <= MAX_FULL_TEXT_CHARS
    date = format_event_datetime(event.start, event)
    details = ", ".join(filter(None, [date, _place(event)]))
    intro_values = {"buyer": buyer or str(copy.EMAIL_UNNAMED_BUYER), "details": details}
    data = _data_values(row)
    privacy_url = _privacy_url()
    subject = copy.EMAIL_SUBJECT if buyer else copy.EMAIL_SUBJECT_UNNAMED_BUYER
    context: dict[str, t.Any] = {
        "frontend_base_url": SiteSettings.get_solo().frontend_base_url.rstrip("/"),
        "pass_url": pass_url,
        "intro": str(copy.EMAIL_INTRO).format(event=event.name, **intro_values),
        "open_ticket": copy.EMAIL_OPEN_TICKET,
        "membership_heading": copy.EMAIL_MEMBERSHIP_HEADING,
        "membership": str(copy.EMAIL_MEMBERSHIP if texts else copy.EMAIL_MEMBERSHIP_NO_TEXTS).format(
            organizer=organization.name
        ),
        "no_check_in": str(copy.EMAIL_NO_CHECK_IN).format(hours=settings.DAY_MEMBER_RETENTION_HOURS),
        "refuse": copy.EMAIL_REFUSE,
        "delete": copy.EMAIL_DELETE,
        "after_delete": str(copy.EMAIL_AFTER_DELETE).format(buyer=data["buyer"]),
        "texts_heading": copy.EMAIL_TEXTS_HEADING,
        "full_texts": texts if full else [],
        "plain_texts": [html_to_text(render_markdown(text)) for text in texts] if full else [],
        "text_titles": [] if full else [_title(text) for text in texts],
        "data_heading": copy.EMAIL_DATA_HEADING,
        "data": str(copy.EMAIL_DATA).format(**data, privacy_url=privacy_url),
        "service_note": copy.EMAIL_SERVICE_NOTE,
    }
    # The HTML part bolds the event name and makes the privacy address a link. ``format_html`` escapes the values.
    html_context = context | {
        "intro_html": format_html(
            str(copy.EMAIL_INTRO), event=format_html("<strong>{}</strong>", event.name), **intro_values
        ),
        "data_html": format_html(str(copy.EMAIL_DATA), privacy_url=_link(privacy_url), **data),
    }
    return Message(
        subject=" ".join(str(subject).format(event=event.name, buyer=buyer).split()),
        body=render_plain_text("events/emails/day_member_ticket_body.txt", context),
        html_body=render_to_string("events/emails/day_member_ticket_body.html", html_context),
    )


def _link(url: str) -> SafeString:
    return format_html('<a href="{}">{}</a>', url, url)


def render_buyer_email(event: Event, page_url: str, *, deleted: bool) -> Message:
    """The email to a buyer without a login. It names no person."""
    subject = str(copy.BUYER_SUBJECT).format(event=event.name)
    context = {
        "frontend_base_url": SiteSettings.get_solo().frontend_base_url.rstrip("/"),
        "subject": subject,
        "intro": str(copy.BUYER_INTRO_DELETED if deleted else copy.BUYER_INTRO_PURCHASE).format(event=event.name),
        "page_url": page_url,
        "open_page": copy.BUYER_OPEN,
        "note": copy.BUYER_NOTE,
    }
    return Message(
        subject=" ".join(subject.split()),
        body=render_plain_text("events/emails/day_member_buyer_body.txt", context),
        html_body=render_to_string("events/emails/day_member_buyer_body.html", context),
    )
