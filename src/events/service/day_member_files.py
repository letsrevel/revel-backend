"""The ticket files of the person of a ticket (#2072): PDF, Apple pass and Google Wallet link.

They are made when needed and never stored: not on the ticket's cached files (those are the buyer's, so
``ticket_file_service`` must never get a person's file), not in the cache and not in ``EmailLog``.
Only row ids go to the logs.
"""

import time
import typing as t
from collections.abc import Callable
from datetime import datetime

import structlog
from django.conf import settings
from django.http import Http404
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext as _
from ninja.errors import HttpError

from common.exception_logging import error_summary, traceback_without_text
from events.models import Event, Ticket, TicketDayMember
from events.service import day_member_service
from events.service.ticket_file_service import get_apple_pass_generator
from events.utils import create_ticket_pdf
from events.utils.pass_identity import PassIdentity, pass_identity
from notifications.service.templates.ticket_templates import SIGNED_LINK_GRACE_PERIOD
from wallet.google import service as google_wallet_service

logger = structlog.get_logger(__name__)

_FILE_STATUSES = (Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.PENDING)


def _is_live(row: TicketDayMember) -> bool:
    return (
        row.state == TicketDayMember.State.WAITING
        and row.ticket.status in _FILE_STATUSES
        and row.ticket.event.status != Event.EventStatus.CANCELLED
    )


def _is_expired(event: Event) -> bool:
    """As the buyer's signed wallet link: one week after the event end."""
    end: datetime = event.end + SIGNED_LINK_GRACE_PERIOD
    return end.timestamp() <= time.time()


def file_row(token: str) -> TicketDayMember:
    """The row whose files the link of a token may download.

    Raises:
        Http404: The link is not valid, or the person has no usable ticket.
        HttpError: 410, the event ended more than a week ago.
    """
    row = day_member_service.resolve_token(token)
    if row is None or not _is_live(row):
        raise Http404
    if _is_expired(row.ticket.event):
        raise HttpError(410, str(_("Link expired")))
    return row


def _load(row: TicketDayMember) -> tuple[Ticket, PassIdentity]:
    ticket = Ticket.objects.full().select_related("event__city", "event__organization__city").get(pk=row.ticket_id)
    return ticket, pass_identity(ticket, row)


def pdf(row: TicketDayMember) -> bytes:
    """The PDF ticket of the person."""
    ticket, identity = _load(row)
    with translation.override(identity.language):
        return create_ticket_pdf(ticket, identity)


def apple_pass(row: TicketDayMember) -> bytes | None:
    """The .pkpass of the person, or None when Apple Wallet is not set up."""
    ticket, identity = _load(row)
    if not ticket.apple_pass_available:
        return None
    return get_apple_pass_generator().generate_pass(ticket, identity)


def google_url(row: TicketDayMember) -> str | None:
    """The "save to Google Wallet" link of the person. None when there is none to give. Never raises."""
    if not _is_live(row) or _is_expired(row.ticket.event):
        return None
    try:
        ticket, identity = _load(row)
        if not ticket.google_pass_available:
            return None
        return google_wallet_service.ticket_save_url(ticket, identity)
    except Exception as exc:
        _log_failure("day_member_google_link_failed", row, exc)
        return None


def _route_url(name: str, row: TicketDayMember) -> str | None:
    if not _is_live(row) or _is_expired(row.ticket.event):
        return None
    return f"{settings.BASE_URL.rstrip('/')}{reverse(name)}?token={day_member_service.make_token(row)}"


def pdf_url(row: TicketDayMember) -> str | None:
    """The download link of the PDF. It needs no login."""
    return _route_url("api:download_day_member_pdf", row)


def apple_url(row: TicketDayMember) -> str | None:
    """The download link of the Apple pass, or None when there is none to give."""
    if not row.ticket.apple_pass_available:
        return None
    return _route_url("api:download_day_member_apple_pass", row)


def _log_failure(event: str, row: TicketDayMember, exc: Exception) -> None:
    logger.error(event, row_id=str(row.pk), error=error_summary(exc), exception=traceback_without_text(exc))


def email_attachments(row: TicketDayMember) -> list[tuple[str, bytes, str]]:
    """The files for the email, as ``(name, content, mimetype)``. A file that cannot be made is left out."""
    makers: tuple[tuple[str, str, Callable[[TicketDayMember], t.Any]], ...] = (
        ("ticket.pdf", "application/pdf", pdf),
        ("ticket.pkpass", "application/vnd.apple.pkpass", apple_pass),
    )
    attachments = []
    for name, mimetype, make in makers:
        try:
            content = make(row)
        except Exception as exc:
            _log_failure("day_member_file_failed", row, exc)
            continue
        if content:
            attachments.append((name, content, mimetype))
    return attachments
