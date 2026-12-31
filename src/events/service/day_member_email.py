"""The emails about tickets for other people (#2072).

This module queues the emails and renders them. ``events.tasks.day_members`` sends them. The email to the person
holds their data: only row ids go to the broker and the logs.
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
from events.models import Event, Organization, Ticket, TicketDayMember
from events.service import day_member_copy as copy
from events.service import day_member_files, day_member_service, day_member_texts
from events.utils import format_event_datetime
from events.utils.day_member_names import safe_person_name
from events.utils.frontend_urls import frontend_base_url_for
from events.utils.pass_identity import person_sees_address

logger = structlog.get_logger(__name__)

# Longer required texts are not put into the email: it then lists them with a link to the page.
MAX_FULL_TEXT_CHARS = 5_000
_TEXT_TITLE_CHARS = 80
# How long one queued email blocks a second dispatch. It is far longer than all retries of the task.
_QUEUED_SECONDS = 3600


@dataclasses.dataclass(frozen=True, slots=True)
class Message:
    """One rendered email, ready for ``send_email``."""

    subject: str
    body: str
    html_body: str


# --- Queueing ---


def queued_key(row_id: UUID | str) -> str:
    """The cache key that marks the email of a person as queued."""
    return f"day-member-email-queued:{row_id}"


def _has_no_person_loaded(ticket: Ticket) -> bool:
    """Whether the loaded instance already says that the ticket has no person. No query."""
    return Ticket.day_member.is_cached(ticket) and getattr(ticket, "day_member", None) is None


def queue_for_tickets(tickets: Sequence[Ticket]) -> None:
    """Queue the email to the person of each ticket that is now ACTIVE and whose person waits for one.

    Call it in the transaction that makes the tickets ACTIVE. It locks the rows, freezes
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
            _dispatch_after_commit(row.pk, row.ticket.user_id, row.email)


def _dispatch_after_commit(row_id: UUID, buyer_id: UUID, email: str) -> None:
    def dispatch() -> None:
        from events.tasks.day_members import send_day_member_email  # noqa: PLC0415  (the tasks import this module)

        key = queued_key(row_id)
        # Claimed after the commit, so that a rollback leaves no mark. A second call sends nothing.
        if not cache.add(key, 1, timeout=_QUEUED_SECONDS):
            return
        try:
            day_member_service.charge(buyer_id, email)
            send_day_member_email.delay(str(row_id))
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


# --- Rendering. Call inside ``translation.override``. ---


def contact_email_for(organization: Organization) -> str | None:
    """The address that the person can write to: the verified contact of the organizer, else our support."""
    if organization.contact_email and organization.contact_email_verified:
        return str(organization.contact_email)
    return SiteSettings.get_solo().support_email or None


def _buyer_name(buyer: RevelUser) -> str:
    """The buyer's name when it is a name, else "". Never the email or the username. The subject uses only this."""
    return safe_person_name(buyer.preferred_name) or safe_person_name(buyer.get_full_name())


def _buyer_label(buyer: RevelUser) -> str:
    """Who bought the ticket, for the text of the email and for the page: the name, else the address of a guest.

    The address is an owner decision. It is read at each use and never stored. An account without a name gives "",
    and an erased account has only a placeholder address.
    """
    name = _buyer_name(buyer)
    if name or not buyer.guest or buyer.erased_at is not None:
        return name
    return buyer.email


def _privacy_url() -> str:
    return f"{SiteSettings.get_solo().frontend_base_url.rstrip('/')}/legal/privacy"


def data_values(row: TicketDayMember) -> dict[str, str]:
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
        "buyer": _buyer_label(row.ticket.user) or str(copy.EMAIL_UNNAMED_BUYER_INLINE),
        "record": str(copy.EMAIL_RECORD_WITH_TEXTS if row.shown_texts else copy.EMAIL_RECORD_NO_TEXTS),
    }


def data_notice(row: TicketDayMember) -> str:
    """The "Your data" part of the email as markdown, in the active language, for the person's page.

    Load the row with ``ticket__user`` and ``ticket__event__organization``.
    """
    url = _privacy_url()
    values = data_values(row)
    if "@" in values["buyer"]:  # never in a name
        # An autolink: "_" or "*" in a bare address makes emphasis or a link to a part of it.
        values["buyer"] = f"<{values['buyer']}>"
    text = str(copy.EMAIL_DATA).format(**values, privacy_url=f"[{url}]({url})")
    return f"**{copy.EMAIL_DATA_HEADING}** {text}\n\n{copy.EMAIL_FILES}"


def _place(ticket: Ticket) -> str:
    return ticket.event.full_address() if person_sees_address(ticket) else ""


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
    buyer_name = _buyer_name(row.ticket.user)
    pass_url = f"{frontend_base_url_for(organization)}/day-member-pass?token={day_member_service.make_token(row)}"
    texts = day_member_texts.shown(row)
    full = sum(map(len, texts)) <= MAX_FULL_TEXT_CHARS
    date = format_event_datetime(event.start, event)
    details = ", ".join(filter(None, [date, _place(row.ticket)]))
    intro_values = {"buyer": _buyer_label(row.ticket.user) or str(copy.EMAIL_UNNAMED_BUYER), "details": details}
    data = data_values(row)
    privacy_url = _privacy_url()
    subject = copy.EMAIL_SUBJECT if buyer_name else copy.EMAIL_SUBJECT_UNNAMED_BUYER
    context: dict[str, t.Any] = {
        "frontend_base_url": SiteSettings.get_solo().frontend_base_url.rstrip("/"),
        "pass_url": pass_url,
        "intro": str(copy.EMAIL_INTRO).format(event=event.name, **intro_values),
        "open_ticket": copy.EMAIL_OPEN_TICKET,
        "files_note": copy.EMAIL_FILES,
        # The key that the wallet badges of the buyer's ticket email read.
        "context": {
            "apple_wallet_signed_url": day_member_files.apple_url(row),
            "google_wallet_save_url": day_member_files.google_url(row),
        },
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
        subject=" ".join(str(subject).format(event=event.name, buyer=buyer_name).split()),
        body=render_plain_text("events/emails/day_member_ticket_body.txt", context),
        html_body=render_to_string("events/emails/day_member_ticket_body.html", html_context),
    )


def _link(url: str) -> SafeString:
    return format_html('<a href="{}">{}</a>', url, url)
