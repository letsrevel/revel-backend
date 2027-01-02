"""Emit the organization-scope events (#1683).

Each helper does nothing when ``WEBHOOKS_ORG_ENABLED`` is off. The callers write money, tickets and RSVPs,
so an emit failure must never roll them back: each helper builds the payload and emits inside a savepoint,
and an error is logged. No payload holds an email address, a phone number, answers, notes, a subject or a body.
"""

import functools
import typing as t
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import F

from common.exception_logging import error_summary, traceback_without_text
from common.models import SiteSettings
from webhooks import catalog_org as co
from webhooks.models import OutboundEvent
from webhooks.service.emit import emit

logger = structlog.get_logger(__name__)

P = t.ParamSpec("P")

if t.TYPE_CHECKING:
    from accounts.models import RevelUser
    from events.models import (
        Dispute,
        Event,
        EventRSVP,
        HeldSeriesPass,
        Organization,
        OrganizationContactMessage,
        OrganizationMembershipRequest,
        Refund,
        Ticket,
    )


def _when_enabled(func: t.Callable[P, None]) -> t.Callable[P, None]:
    """Make a public helper return at once, before any query, while ``WEBHOOKS_ORG_ENABLED`` is off."""

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
        if settings.WEBHOOKS_ORG_ENABLED:
            func(*args, **kwargs)

    return wrapper


def _url(organization: "Organization", path: str) -> str:
    base = SiteSettings.get_solo().frontend_base_url.rstrip("/")
    return f"{base}/org/{organization.slug}/admin{path}"


def _event_ref(event: "Event") -> co.EventRef:
    return co.EventRef(id=str(event.id), name=event.name, slug=event.slug)


def _who(
    user: "RevelUser | None", registered_at: t.Any, staff_made_in: "Organization | None" = None
) -> dict[str, t.Any]:
    """The attendee fields. ``user`` can be None for a deleted sender.

    Only the account holder's name is sent. A guest name typed by a buyer for a third party is never sent: that
    person never saw the notice and cannot object. A name that holds ``@`` is dropped.
    ``staff_made_in`` is the organization of a staff-made row (a box-office ticket, a staff RSVP). Such a row
    shows staff only what staff supplied (ADR-0020), so the account's own name is used only when the holder is
    known to that organization through their own acts.
    """
    account_name = user.get_display_name() if user else ""
    if user and staff_made_in is not None:
        from events.service.holder_visibility import is_known_holder

        if not is_known_holder(staff_made_in, user):
            account_name = ""
    return {
        "attendee_name": account_name if account_name and "@" not in account_name else None,
        "user_id": str(user.id) if user else None,
        "registered_at": registered_at,
    }


def _staff_sold(ticket: "Ticket") -> bool:
    """Whether the box office issued the ticket (a sale or a comp): a staff-made row."""
    from events.utils.holder_visibility import STAFF_SALE_SOURCES

    return ticket.sale_source in STAFF_SALE_SOURCES


def _safe_emit(
    type_: str, organization: "Organization", build: t.Callable[[], t.Any], dedup_key: str, **log: t.Any
) -> None:
    """Build the payload and emit it in a savepoint. Log an error and carry on when anything fails."""
    try:
        with transaction.atomic():
            emit(type_, organization, build(), dedup_key)
    except Exception as exc:
        logger.error(
            "org_event_emit_failed",
            type=type_,
            dedup_key=dedup_key,
            error=error_summary(exc),
            exception=traceback_without_text(exc),
            **log,
        )


def _ticket_amounts(tickets: Sequence["Ticket"]) -> dict[t.Any, tuple[Decimal, str]]:
    """The amount and currency of each ticket: the price paid, else the payment, else the tier price."""
    from events.models import Payment

    missing = [tk.id for tk in tickets if tk.price_paid is None]
    paid = {
        p["ticket_id"]: (p["amount"], p["currency"])
        for p in Payment.objects.filter(ticket_id__in=missing, status=Payment.PaymentStatus.SUCCEEDED).values(
            "ticket_id", "amount", "currency"
        )
    }
    result: dict[t.Any, tuple[Decimal, str]] = {}
    for tk in tickets:
        if tk.price_paid is not None:
            result[tk.id] = (tk.price_paid, tk.tier.currency)
        else:
            result[tk.id] = paid.get(tk.id) or (tk.tier.price, tk.tier.currency)
    return result


@_when_enabled
def emit_tickets_sold(tickets: Sequence["Ticket"], source: str | None = None) -> None:
    """Emit ``ticket.sold``: one event for each event in the cart. Series-pass tickets are skipped.

    A group ticket counts once (its lead); its companion rows are dropped (#1770).

    Args:
        tickets: The tickets that became active in one checkout. The tier and the user should be loaded.
        source: For example ``online``, ``free``, ``offline``, ``at_the_door``, ``box_office`` or ``comp``.
            None: the payment method of the tier of the first ticket (read only while the flag is on).
    """
    source = source or tickets[0].tier.payment_method
    by_event: dict[t.Any, list[Ticket]] = defaultdict(list)
    key_ids: dict[t.Any, list[str]] = defaultdict(list)
    for ticket in tickets:
        if ticket.held_pass_id is None:
            # The key is the lowest id of every row, companions included, so ``was_sold`` finds it from the group.
            key_ids[ticket.event_id].append(str(ticket.id))
            if not ticket.is_group_companion:
                by_event[ticket.event_id].append(ticket)
    for event_id, group in by_event.items():
        first = min(group, key=lambda tk: str(tk.id))
        event = first.event
        _safe_emit(
            co.TICKET_SOLD,
            event.organization,
            functools.partial(_tickets_sold_payload, group, first, event, source),
            f"{co.TICKET_SOLD}:{min(key_ids[event_id])}",
        )


def was_sold(ticket: "Ticket") -> bool:
    """Return True when a ``ticket.sold`` was emitted for the ticket (a PENDING ticket can be un-confirmed)."""
    # ponytail: the key is one row of the cart, so a ticket that is not that row (nor in its group) reads as
    # not sold; #1904 tracks a per-ticket record.
    if not settings.WEBHOOKS_ORG_ENABLED:
        return False
    # The sold key uses the lowest id of the sold rows, which may be any member of a group (#1770).
    ids = [ticket.id]
    if ticket.group_id is not None:
        ids = list(type(ticket).objects.filter(group_id=ticket.group_id).values_list("id", flat=True)) or ids
    return OutboundEvent.objects.filter(dedup_key__in=[f"{co.TICKET_SOLD}:{i}" for i in ids]).exists()


def _companion_count(leads: "Sequence[Ticket]") -> int:
    """The number of companion rows of the group leads in ``leads``: one query for the whole batch."""
    from events.models import Ticket

    lead_ids = [tk.id for tk in leads if tk.group_id is not None]
    if not lead_ids:
        return 0
    return Ticket.objects.filter(group_id__in=lead_ids).exclude(pk=F("group_id")).count()


def _tickets_sold_payload(group: "list[Ticket]", first: "Ticket", event: "Event", source: str) -> co.TicketSoldPayload:
    amounts = _ticket_amounts(group)
    lines: dict[str, list[t.Any]] = {}
    for tk in group:
        line = lines.setdefault(tk.tier.name, [0, Decimal(0)])
        line[0] += 1
        line[1] += amounts[tk.id][0]
    places = len(group) + _companion_count(group)
    return co.TicketSoldPayload(
        event=_event_ref(event),
        lines=[co.TicketLine(tier=name, quantity=q, amount=a) for name, (q, a) in lines.items()],
        quantity=len(group),
        places=places,
        total=sum((a for a, _c in amounts.values()), Decimal(0)),
        currency=amounts[first.id][1],
        source=source,
        dashboard_url=_url(event.organization, f"/events/{event.id}/tickets"),
        **_who(
            first.user,
            min(tk.created_at for tk in group),
            event.organization if _staff_sold(first) else None,
        ),
    )


def _group_size(ticket: "Ticket") -> int | None:
    """The member count of the group of ``ticket``; None for a single ticket."""
    if ticket.group_id is None:
        return None
    return type(ticket).objects.filter(group_id=ticket.group_id).count()


@_when_enabled
def emit_ticket_cancelled(
    ticket: "Ticket", source: str, refund_amount: Decimal | None = None, currency: str | None = None
) -> None:
    """Emit ``ticket.cancelled``. A series-pass ticket is skipped.

    A group ticket is cancelled once, from its lead; ``group_size`` says how many people it admitted (#1770).
    """
    if ticket.held_pass_id is not None:
        return
    hint = getattr(ticket, "_refund_amount", None)  # The pre-save hint of the organizer's cancel with a refund.
    if refund_amount is None and hint is not None:
        refund_amount, currency = Decimal(hint), getattr(ticket, "_refund_currency", None)
    event = ticket.event
    _safe_emit(
        co.TICKET_CANCELLED,
        event.organization,
        lambda: co.TicketCancelledPayload(
            event=_event_ref(event),
            tier=ticket.tier.name,
            source=source,
            refund_amount=refund_amount,
            currency=currency,
            group_size=_group_size(ticket),
            dashboard_url=_url(event.organization, f"/events/{event.id}/tickets"),
            **_who(ticket.user, ticket.created_at, event.organization if _staff_sold(ticket) else None),
        ),
        f"{co.TICKET_CANCELLED}:{ticket.id}",
    )


def _refunded(ticket: "Ticket", amount: Decimal, money: t.Callable[[], tuple[str, bool]], key: str) -> None:
    """Emit ``ticket.refunded``. ``money`` returns ``(currency, partial)`` and runs inside the emit savepoint."""
    if ticket.held_pass_id is not None:
        return  # A series-pass refund has one pass-level notice.
    event = ticket.event

    def build() -> co.TicketRefundedPayload:
        currency, partial = money()
        return co.TicketRefundedPayload(
            event=_event_ref(event),
            tier=ticket.tier.name,
            amount=amount,
            currency=currency,
            partial=partial,
            dashboard_url=_url(event.organization, f"/events/{event.id}/tickets"),
            **_who(ticket.user, ticket.created_at, event.organization if _staff_sold(ticket) else None),
        )

    _safe_emit(co.TICKET_REFUNDED, event.organization, build, key)


@_when_enabled
def emit_ticket_refunded(refund: "Refund") -> None:
    """Emit ``ticket.refunded`` for a Stripe refund row that is SUCCEEDED. Call it after the payment totals sync."""
    payment = refund.payment
    partial = (payment.refund_amount or Decimal(0)) < payment.amount
    _refunded(payment.ticket, refund.amount, lambda: (payment.currency, partial), f"{co.TICKET_REFUNDED}:{refund.id}")


@_when_enabled
def emit_offline_ticket_refunded(ticket: "Ticket", amount: Decimal | None) -> None:
    """Emit ``ticket.refunded`` for an offline refund that the organizer marked. Nothing when ``amount`` is 0 or None.

    An offline ticket has no ``Payment`` row, so the amount comes from the refund the organizer recorded.
    """
    if not amount:
        return

    def money() -> tuple[str, bool]:
        paid, currency = _ticket_amounts([ticket])[ticket.id]
        return currency, amount < paid

    _refunded(ticket, amount, money, f"{co.TICKET_REFUNDED}:offline:{ticket.id}")


@_when_enabled
def emit_payment_disputed(dispute: "Dispute", phase: t.Literal["opened", "escalated", "closed"]) -> None:
    """Emit ``payment.disputed``. Nothing is emitted when the dispute has no organization."""
    organization = dispute.organization
    if organization is None:
        return
    _safe_emit(
        co.PAYMENT_DISPUTED,
        organization,
        lambda: co.PaymentDisputedPayload(
            phase=phase,
            status=dispute.status,
            reason=dispute.reason,
            amount=dispute.amount,
            currency=dispute.currency,
            evidence_due_by=dispute.evidence_due_by,
            event=None,
            dashboard_url=_url(organization, "/financials"),
        ),
        f"{co.PAYMENT_DISPUTED}:{dispute.stripe_dispute_id}:{phase}",
    )


@_when_enabled
def emit_series_pass_sold(held_pass: "HeldSeriesPass") -> None:
    """Emit ``series_pass.sold`` for a pass that became active. ``ticket_count`` leaves out cancelled tickets."""
    from events.models import Ticket

    series_pass = held_pass.series_pass
    series = series_pass.event_series
    _safe_emit(
        co.SERIES_PASS_SOLD,
        series.organization,
        lambda: co.SeriesPassSoldPayload(
            series_name=series.name,
            pass_name=series_pass.name,
            amount=held_pass.price_paid,
            currency=series_pass.currency,
            ticket_count=held_pass.tickets.exclude(status=Ticket.TicketStatus.CANCELLED).count(),
            dashboard_url=_url(series.organization, "/event-series"),
        ),
        f"{co.SERIES_PASS_SOLD}:{held_pass.id}",
    )


@_when_enabled
def emit_rsvp_updated(rsvp: "EventRSVP", previous_status: str | None) -> None:
    """Emit ``rsvp.updated`` when the status changed. ``previous_status`` is None for a new row."""
    if rsvp.status is None or rsvp.status == previous_status:
        return
    event = rsvp.event
    _safe_emit(
        co.RSVP_UPDATED,
        event.organization,
        lambda: _rsvp_payload(rsvp, str(rsvp.status), previous_status),
        f"{co.RSVP_UPDATED}:{rsvp.id}:{rsvp.status}:{int(rsvp.updated_at.timestamp() * 1_000_000)}",
    )


@_when_enabled
def emit_rsvp_deleted(rsvp: "EventRSVP") -> None:
    """Emit ``rsvp.updated`` with the status ``deleted``. Call it before the row is deleted."""
    if rsvp.status is None:
        return
    _safe_emit(
        co.RSVP_UPDATED,
        rsvp.event.organization,
        lambda: _rsvp_payload(rsvp, "deleted", rsvp.status),
        f"{co.RSVP_UPDATED}:{rsvp.id}:deleted",
    )


def _rsvp_payload(rsvp: "EventRSVP", status: str, previous_status: str | None) -> co.RsvpUpdatedPayload:
    from events.models import EventRSVP

    event = rsvp.event
    staff_made = rsvp.source == EventRSVP.Source.STAFF
    return co.RsvpUpdatedPayload(
        event=_event_ref(event),
        status=t.cast(t.Any, status),
        previous_status=previous_status,
        dashboard_url=_url(event.organization, f"/events/{event.id}/attendees"),
        **_who(rsvp.user, rsvp.created_at, staff_made_in=event.organization if staff_made else None),
    )


@_when_enabled
def emit_membership_request_created(request: "OrganizationMembershipRequest") -> None:
    """Emit ``membership.request_created``. The message of the request is never in the payload."""
    organization = request.organization
    _safe_emit(
        co.MEMBERSHIP_REQUEST_CREATED,
        organization,
        lambda: co.MembershipRequestCreatedPayload(
            tier=request.tier.name if request.tier else None,
            dashboard_url=_url(organization, "/members/requests"),
        ),
        f"{co.MEMBERSHIP_REQUEST_CREATED}:{request.id}",
    )


@_when_enabled
def emit_contact_message_received(message: "OrganizationContactMessage") -> None:
    """Emit ``contact_message.received``. The sender can be None. The subject and the body are never in it."""
    organization = message.organization
    _safe_emit(
        co.CONTACT_MESSAGE_RECEIVED,
        organization,
        lambda: co.ContactMessageReceivedPayload(
            dashboard_url=_url(organization, ""),
        ),
        f"{co.CONTACT_MESSAGE_RECEIVED}:{message.id}",
    )
