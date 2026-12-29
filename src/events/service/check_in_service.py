"""Door check-in: scanned-code resolution and the check-in transition itself.

Extracted verbatim from ``ticket_service`` (which had reached the 1000-line ceiling);
the behaviour and the public names are unchanged.
"""

from __future__ import annotations

import typing as t
from datetime import datetime
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

import structlog
from django.db import transaction
from django.db.models import OuterRef, QuerySet, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import formats, timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.exceptions import CheckInWindowCode, CheckInWindowError
from events.models import (
    Event,
    HeldSeriesPass,
    OrganizationUserNote,
    Payment,
    Ticket,
    TicketDayMember,
    TicketTier,
)
from events.models.ticket import COMP_SALE_SOURCES
from events.models.ticket_day_member import DAY_MEMBER_QR_PREFIX
from events.service import day_member_check_in, day_membership_service, ticket_group
from events.service.banned_buyers import with_holder_banned
from events.service.holder_visibility import annotate_holder_known
from events.service.seating.pricing import price_paid_is_admin_entered
from events.service.ticket_group import lock_tier_then_ticket
from events.service.ticket_service import confirm_ticket_payment
from webhooks.service import org_events


def _format_in_event_tz(dt: datetime, event: Event) -> str:
    """Format ``dt`` in the event's local timezone (via its city), falling back to Django's active timezone.

    The tz abbreviation (``CET``, ``UTC``, …) is appended so the user can't misread an ambiguous local time.
    """
    tz: ZoneInfo | t.Any
    if event.city and event.city.timezone:
        try:
            tz = ZoneInfo(event.city.timezone)
        except KeyError:
            tz = timezone.get_current_timezone()
    else:
        tz = timezone.get_current_timezone()
    local = dt.astimezone(tz)
    return f"{formats.date_format(local, 'DATETIME_FORMAT', use_l10n=True)} {local.tzname() or ''}".rstrip()


logger = structlog.get_logger(__name__)


def _check_in_closed_message(tier: TicketTier, opens_at: datetime, closes_at: datetime) -> str:
    """Build a localized error message for a closed check-in window, surfacing the open/close time.

    When the tier sets its own window, the message names the tier so door staff can tell a
    "Sunday-only" ticket apart from an event-wide closure.
    """
    event = tier.event
    now = timezone.now()
    has_tier_window = tier.check_in_opens_offset is not None or tier.check_in_closes_offset is not None
    if now < opens_at:
        opens = _format_in_event_tz(opens_at, event)
        if has_tier_window:
            return str(_("Check-in for {tier} is not open yet. It will open at {opens_at}.")).format(
                tier=tier.name, opens_at=opens
            )
        return str(_("Check-in is not open yet. It will open at {opens_at}.")).format(opens_at=opens)
    if now > closes_at:
        ended = _format_in_event_tz(closes_at, event)
        if has_tier_window:
            return str(_("Check-in for {tier} has closed. It ended at {ended_at}.")).format(
                tier=tier.name, ended_at=ended
            )
        return str(_("Check-in has closed for this event. It ended at {ended_at}.")).format(ended_at=ended)
    return str(_("Check-in is not currently open for this event."))


def _ensure_check_in_open(event: Event, tier: TicketTier, *, force: bool = False) -> bool:
    """Require an OPEN event and ``now`` inside the tier's window (which falls back to the event's).

    ``force`` skips the window check only, never the event status.

    Returns:
        ``True`` when ``force`` let the request past a closed window, so the caller can log the override
        once the check-in has really happened.

    Raises:
        HttpError: The event is not OPEN.
        CheckInWindowError: ``now`` is outside the window and ``force`` is not set.
    """
    if event.status != Event.EventStatus.OPEN:
        raise HttpError(400, str(_("Check-in is not currently open for this event.")))
    opens_at, closes_at = tier.effective_check_in_window()
    now = timezone.now()
    if opens_at <= now <= closes_at:
        return False
    if force:
        return True
    has_tier_window = tier.check_in_opens_offset is not None or tier.check_in_closes_offset is not None
    raise CheckInWindowError(
        CheckInWindowCode.NOT_OPEN if now < opens_at else CheckInWindowCode.CLOSED,
        _check_in_closed_message(tier, opens_at, closes_at),
        opens_at,
        closes_at,
        tier.name if has_tier_window else None,
    )


def _log_window_override(overridden: bool, event: Event, ticket: Ticket, checked_in_by: RevelUser) -> None:
    """Audit a forced check-in outside the window (#1959): who, which ticket, when, and the window it missed.

    Does nothing when ``overridden`` is false (the scan was inside the window).
    """
    if not overridden:
        return
    opens_at, closes_at = ticket.tier.effective_check_in_window()
    logger.info(
        "check_in_window_overridden",
        event_id=str(event.pk),
        ticket_id=str(ticket.pk),
        checked_in_by_id=str(checked_in_by.pk),
        now=ticket.checked_in_at.isoformat() if ticket.checked_in_at else None,
        opens_at=opens_at.isoformat(),
        closes_at=closes_at.isoformat(),
    )


def resolve_check_in_ticket_id(event: Event, code: str) -> UUID:
    """Resolve a scanned code to a ticket id: a ticket UUID, ``series:<held-pass-uuid>`` or ``guest:<uuid>``.

    ``guest:`` is the own code of the person whom a ticket was bought for (#2072). It ends with a deletion or a
    change of person, and then it is a 404.

    Malformed UUIDs 404 here so the ORM never raises on a bad lookup value.
    """
    if code.startswith(HeldSeriesPass.QR_PREFIX):
        try:
            held_pass_id = UUID(code[len(HeldSeriesPass.QR_PREFIX) :])
        except ValueError:
            raise Http404("Invalid pass code.") from None
        ticket = get_object_or_404(
            Ticket.objects.exclude(status=Ticket.TicketStatus.CANCELLED),
            held_pass_id=held_pass_id,
            event=event,
        )
        return ticket.id
    if code.startswith(DAY_MEMBER_QR_PREFIX):
        try:
            person_code = UUID(code[len(DAY_MEMBER_QR_PREFIX) :])
        except ValueError:
            raise Http404("Invalid ticket code.") from None
        return get_object_or_404(TicketDayMember, code=person_code, ticket__event=event).ticket_id
    try:
        return UUID(code)
    except ValueError:
        raise Http404("Invalid ticket code.") from None


def _pending_check_in_allowed(ticket: Ticket) -> bool:
    """Whether a PENDING ticket may be checked in (payment collected at the door).

    For series-pass tickets the PASS's payment method is authoritative, not the
    mapped tier's — a pass paid online can be mapped to an offline tier and vice versa.
    """
    if ticket.held_pass is not None:
        return ticket.held_pass.series_pass.payment_method == TicketTier.PaymentMethod.OFFLINE
    return ticket.tier.payment_method == TicketTier.PaymentMethod.OFFLINE


def _group_already_checked_in_message(lead: Ticket) -> str:
    """The 400 text for a group whose lead is checked in: when, and how many people (#1770)."""
    count = Ticket.objects.filter(group_id=lead.group_id, status=Ticket.TicketStatus.CHECKED_IN).count()
    when = _format_in_event_tz(lead.checked_in_at or timezone.now(), lead.tier.event)
    return str(_("This group ticket was already checked in at {time} ({count} people).")).format(time=when, count=count)


def _ensure_status_allows_check_in(ticket: Ticket) -> None:
    """Refuse a ticket whose status does not allow check-in.

    ACTIVE tickets can be checked in directly. PENDING tickets are only allowed when payment is
    collected at the door (see ``_pending_check_in_allowed`` for the series-pass vs tier distinction).
    AT_THE_DOOR tickets are created as ACTIVE, so they need no special handling.
    """
    if ticket.status == Ticket.TicketStatus.ACTIVE:
        return
    if ticket.status == Ticket.TicketStatus.PENDING and _pending_check_in_allowed(ticket):
        return
    if ticket.status == Ticket.TicketStatus.CHECKED_IN:
        if ticket.group_id is not None:
            error_message = _group_already_checked_in_message(ticket)
        else:
            error_message = str(_("This ticket has already been checked in."))
    elif ticket.status == Ticket.TicketStatus.CANCELLED:
        error_message = str(_("This ticket has been cancelled."))
    elif ticket.status == Ticket.TicketStatus.PENDING:
        error_message = str(_("This ticket is pending payment confirmation."))
    else:
        error_message = str(_("Invalid ticket status: {status}")).format(status=ticket.status)
    raise HttpError(400, error_message)


def annotate_private_note(ticket_qs: QuerySet[Ticket], organization_id: UUID) -> QuerySet[Ticket]:
    """Annotate tickets with the organization's private note about the holder (``private_note``).

    Read-only for door staff; a subquery, so no extra round trip. Callers decide who may read it:
    never OAuth app tokens, and only staff with ``check_in_attendees``.
    """
    return ticket_qs.annotate(
        private_note=Subquery(
            OrganizationUserNote.objects.filter(organization_id=organization_id, user_id=OuterRef("user_id")).values(
                "body"
            )[:1]
        )
    )


def _lock_for_check_in(ticket: Ticket) -> list[Ticket]:
    """Lock the scanned ticket in the global order; a group (``ticket`` is its lead) locks the whole group (#1770).

    Copies the locked status, price and check-in stamp onto ``ticket``: our instance carries the annotations,
    and another scan may have changed the row while we waited.

    Args:
        ticket: The scanned ticket (the lead for a group), read without a lock.

    Returns:
        The group's locked companions (none for a single ticket).

    Raises:
        Http404: The ticket (or its group's lead) is gone.
    """
    if ticket.group_id is None:
        list(
            Payment.objects.select_for_update(of=("self",))
            .filter(ticket_id=ticket.pk)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        locked = lock_tier_then_ticket(Ticket.objects.filter(pk=ticket.pk).only("pk", "tier_id", "status"))
        if not locked:  # a reclaim deleted the ticket while we waited on the lock
            raise Http404("Ticket not found.")
        ticket.status = locked[0].status
        return []
    _payments, lead, companions = ticket_group.lock_group(ticket)
    if lead is None:  # the group's lead (and its money) is gone: nothing to check in against
        raise Http404("Ticket not found.")
    ticket.status = lead.status
    ticket.price_paid = lead.price_paid  # another scan may have recorded the price meanwhile
    ticket.checked_in_at = lead.checked_in_at
    return companions


def _check_in_companions(companions: list[Ticket], checked_in_by: RevelUser, now: datetime) -> None:
    """Move the group's companions that are not CANCELLED to CHECKED_IN (#1770).

    A queryset ``update()``: the lead's ``save()`` is the one event of the group (one ``post_save``), like
    ``ticket_group.cancel_companions``. The day-membership hook keeps the bulk write honest (#1320).
    Call it under the group lock.
    """
    moving = [c for c in companions if c.status != Ticket.TicketStatus.CANCELLED]
    if not moving:
        return
    Ticket.objects.filter(pk__in=[c.pk for c in moving]).update(
        status=Ticket.TicketStatus.CHECKED_IN, checked_in_at=now, checked_in_by=checked_in_by, updated_at=now
    )
    for companion in moving:
        previous_status = companion.status
        companion.status = Ticket.TicketStatus.CHECKED_IN
        day_membership_service.on_ticket_status_change(companion, previous_status)


def _price_to_record(
    ticket: Ticket, price_paid: Decimal | None, *, is_pwyc_offsite: bool, is_comp: bool
) -> Decimal | None:
    """The ``price_paid`` a check-in writes, or None to leave it as it is.

    A PWYC offsite ticket takes the price door staff typed. A comp keeps its 0.00 (#1961): a typed price is
    ignored, and a comp an older release unconfirmed (PENDING, price cleared) gets its 0.00 back.
    """
    if is_pwyc_offsite and price_paid is not None:
        return price_paid
    if is_comp and ticket.price_paid is None:
        return Decimal("0.00")
    return None


def check_in_ticket(
    event: Event,
    ticket_id: UUID,
    checked_in_by: RevelUser,
    price_paid: Decimal | None = None,
    *,
    include_note: bool = False,
    force: bool = False,
    code: str | None = None,
    confirm_person: bool = False,
    without_membership: bool = False,
    show_person: bool = False,
) -> Ticket:
    """Check in an attendee by scanning their ticket.

    Args:
        event: The event the ticket belongs to.
        ticket_id: UUID of the ticket to check in.
        checked_in_by: The user performing the check-in.
        price_paid: Amount paid. Required for PWYC offline/at-the-door tickets
            that don't have a price recorded yet. Optional as an override for
            PWYC offline/at-the-door tickets that already have a price.
            Forbidden for non-PWYC or online tickets.
        include_note: Annotate the ticket with the organization's private note about the
            attendee (``private_note``). Off by default; callers must pass ``False`` for
            OAuth app tokens, which never read private notes.
        force: Check in outside the check-in window. Covers the window only: event status,
            ticket status and the price rules still apply. The override is logged.
        code: The scanned string. It tells whether the person of a ticket showed their own code (#2072).
        confirm_person: Staff checked that the person of the ticket is there.
        without_membership: Let the person of the ticket in without a membership.
        show_person: Put the person of the ticket in the answer and in a refusal. Callers must pass
            ``False`` for OAuth app tokens.

    Note:
        price_paid is intentionally not validated against the tier's pwyc_min/pwyc_max
        bounds. Admins are trusted to override these limits at check-in.
    """
    # tier__* + the M2M prefetch cover CheckInResponseSchema's nested TicketTierSchema;
    # seat/sector feed the seat display. Trims ~4 queries per scan.
    ticket_qs: QuerySet[Ticket] = (
        Ticket.objects.with_group_members()
        .select_related(
            "user",
            "tier__grants_membership_tier",
            "tier__event__organization__city",
            "tier__event__city",
            "tier__event__venue__city",
            "tier__venue",
            "tier__sector",
            "held_pass__series_pass",
            "seat",
            "sector",
            "day_member",
        )
        .prefetch_related("tier__restricted_to_membership_tiers", "tier__excluded_membership_tiers")
    )
    if include_note:
        ticket_qs = annotate_private_note(ticket_qs, event.organization_id)
    # ``holder_known`` lets CheckInResponseSchema mask an account staff alone linked to the event.
    ticket_qs = annotate_holder_known(ticket_qs, event.organization_id)
    ticket = get_object_or_404(ticket_qs, pk=ticket_id, event=event)
    if ticket.is_group_companion and ticket.status != Ticket.TicketStatus.CANCELLED:
        # A group is one ticket at the door (#1770): a scan of any member checks in the lead, the whole group.
        ticket = get_object_or_404(ticket_qs, pk=ticket.group_id, event=event)

    _ensure_status_allows_check_in(ticket)

    window_overridden = _ensure_check_in_open(event, ticket.tier, force=force)

    # May door staff type a price onto this ticket? Same authority as confirm/unconfirm
    # (spec §5.5), narrowed twice: pass tickets never carry a per-ticket price (the pass
    # itself was paid), and online tickets are settled by Payment.amount. Narrowing is
    # allowed; widening is not — a resolved price_paid must never be typed over here, and
    # any future undo-check-in must clear only what this predicate owns.
    # A comp's 0.00 is resolved (#1961): a typed price is ignored, not refused, because the door UI asks for a
    # price on every PWYC ticket and a refusal would block the comp's check-in.
    is_comp = ticket.sale_source in COMP_SALE_SOURCES
    is_pwyc_offsite = (
        ticket.held_pass_id is None
        and not is_comp
        and price_paid_is_admin_entered(ticket.tier)
        and ticket.tier.payment_method
        in (
            TicketTier.PaymentMethod.OFFLINE,
            TicketTier.PaymentMethod.AT_THE_DOOR,
        )
    )

    if not is_pwyc_offsite and not is_comp and price_paid is not None:
        raise HttpError(400, str(_("Price paid is not allowed for this ticket.")))

    if is_pwyc_offsite and price_paid is None and ticket.price_paid is None:
        raise HttpError(400, str(_("Price paid is required for Pay What You Can tickets without a recorded payment.")))

    update_fields = ["status", "checked_in_at", "checked_in_by"]

    # The status above was read without a lock. Lock in the global order (docs/engineering-notes.md,
    # "Lock order"), read the status again and check it before the write. No network calls in here.
    # ``ticket`` is a single ticket or a group's lead (#1770): a group locks all its members, and the confirm
    # below locks them again.
    with transaction.atomic():
        companions = _lock_for_check_in(ticket)
        _ensure_status_allows_check_in(ticket)
        was_pending = ticket.status == Ticket.TicketStatus.PENDING
        now = timezone.now()
        person = day_member_check_in.admit(  # for another person (#2072): refuses before any write
            ticket,
            event,
            now,
            code=code,
            confirm_person=confirm_person,
            without_membership=without_membership,
            show_person=show_person,
        )

        if was_pending and ticket.group_id is not None:
            # A PENDING group confirms as one first, as the organizer's confirm does, decided from the LOCKED
            # status: a scan that lost a race finds the group already confirmed and just checks in. The lead
            # holds the money, so a typed price goes to the lead there.
            confirmed = confirm_ticket_payment(ticket, price_paid=price_paid)
            ticket.price_paid = confirmed.price_paid  # keep our instance (it carries annotations)
            for companion in companions:
                if companion.status == Ticket.TicketStatus.PENDING:
                    companion.status = Ticket.TicketStatus.ACTIVE
            was_pending = False  # the confirm announced the sale
        elif (
            recorded := _price_to_record(ticket, price_paid, is_pwyc_offsite=is_pwyc_offsite, is_comp=is_comp)
        ) is not None:
            ticket.price_paid = recorded
            update_fields.append("price_paid")

        ticket.status = Ticket.TicketStatus.CHECKED_IN
        ticket.checked_in_at = now
        ticket.checked_in_by = checked_in_by
        ticket.save(update_fields=update_fields)
        _check_in_companions(companions, checked_in_by, now)
        if was_pending:  # Checking in an unconfirmed offline ticket confirms the sale (same key as the confirm).
            org_events.emit_tickets_sold([ticket])

    # Logged only once the check-in is committed (the request transaction, not just this block): a refused
    # scan, or a request that rolls back after this point, leaves no record.
    transaction.on_commit(lambda: _log_window_override(window_overridden, event, ticket, checked_in_by))

    return _with_door_standing(ticket, event, person, show_person=show_person)


def _with_door_standing(
    ticket: Ticket, event: Event, person: day_member_check_in.Admission | None, *, show_person: bool
) -> Ticket:
    """Set what the door shows about the standing of the one who came in.

    For a ticket of another person (#2072) nothing may describe the buyer.
    """
    if person is not None:
        ticket.membership = person.membership  # type: ignore[attr-defined]
        ticket.private_note = None  # type: ignore[attr-defined]
        ticket.holder_banned = False  # type: ignore[attr-defined]  # ``day_member.banned`` is about the person
        if show_person:
            ticket.door_day_member = person.person  # type: ignore[attr-defined]
        return ticket
    # After the transition, so a PENDING -> CHECKED_IN day-membership grant is already visible. Read by
    # ``CheckInResponseSchema.membership``.
    ticket.membership = day_membership_service.membership_summary(  # type: ignore[attr-defined]
        event.organization_id, ticket.user_id, ticket=ticket
    )
    return with_holder_banned(ticket, event.organization)
