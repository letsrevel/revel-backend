"""Organization-scope event types (#1683).

The payloads hold no attendee data by default. ``series_pass.sold``, ``membership.request_created`` and
``contact_message.received`` never hold any. ``attendee_name`` is the only PII field and goes out only under
the opt-in gate (``webhooks.attendee_names``). ``user_id`` and ``registered_at`` are internal: erasure and the
gate use them, and no destination ever receives them. Email, phone, questionnaire answers, dietary data and
free text are never in a payload.

The renderers use English text, like the operator renderers. They read PII fields with ``.get``.
"""

import datetime
import decimal
import typing as t
import zoneinfo

import pydantic

from webhooks.catalog import EventSpec, register
from webhooks.models import Destination
from webhooks.providers.discord import escape_markdown
from webhooks.providers.slack import escape_mrkdwn
from webhooks.types import Envelope, Escape, RenderedItem, plain

ORG = frozenset({Destination.Scope.ORGANIZATION})
DISCORD = Destination.Provider.DISCORD
PUSHOVER = Destination.Provider.PUSHOVER
SLACK = Destination.Provider.SLACK

TICKET_SOLD = "ticket.sold"
TICKET_CANCELLED = "ticket.cancelled"
TICKET_REFUNDED = "ticket.refunded"
PAYMENT_DISPUTED = "payment.disputed"
SERIES_PASS_SOLD = "series_pass.sold"
RSVP_UPDATED = "rsvp.updated"
MEMBERSHIP_REQUEST_CREATED = "membership.request_created"
CONTACT_MESSAGE_RECEIVED = "contact_message.received"
ORGANIZATION_SUMMARY = "organization.summary"

# The types a destination can subscribe to in ``event_types``. The summary is sent by cadence, not by subscription.
SUBSCRIBABLE_ORG_TYPES = (
    TICKET_SOLD,
    TICKET_CANCELLED,
    TICKET_REFUNDED,
    PAYMENT_DISPUTED,
    SERIES_PASS_SOLD,
    RSVP_UPDATED,
    MEMBERSHIP_REQUEST_CREATED,
    CONTACT_MESSAGE_RECEIVED,
)
PII = frozenset({"attendee_name"})
INTERNAL = frozenset({"user_id", "registered_at"})
MAX_UPCOMING_LINES = 10


class EventRef(pydantic.BaseModel):
    """A reference to an event."""

    id: str
    name: str
    slug: str


class CurrencyAmount(pydantic.BaseModel):
    """An amount of one currency. The amount is a decimal string in the JSON payload."""

    currency: str
    amount: decimal.Decimal


class _AttendeeFields(pydantic.BaseModel):
    """Fields of the types that can name an attendee. ``user_id`` and ``registered_at`` are internal."""

    attendee_name: str | None = None
    user_id: str | None = None
    registered_at: pydantic.AwareDatetime | None = None
    dashboard_url: str


class TicketLine(pydantic.BaseModel):
    """The tickets of one tier in a sale."""

    tier: str
    quantity: int
    amount: decimal.Decimal


class TicketSoldPayload(_AttendeeFields):
    """Tickets were sold in one checkout."""

    event: EventRef
    lines: list[TicketLine]
    quantity: int  # Tickets sold: a group ticket counts as 1.
    places: int  # People admitted: a group ticket counts as its size, a single ticket as 1.
    total: decimal.Decimal
    currency: str
    source: str  # For example online, free, offline, box_office or comp.


class TicketCancelledPayload(_AttendeeFields):
    """A ticket was cancelled."""

    event: EventRef
    tier: str
    source: str
    refund_amount: decimal.Decimal | None = None
    currency: str | None = None
    group_size: int | None = None  # People the group ticket admitted (#1770); None for a single ticket.


class TicketRefundedPayload(_AttendeeFields):
    """A ticket payment was refunded."""

    event: EventRef | None
    tier: str | None
    amount: decimal.Decimal
    currency: str
    partial: bool


class PaymentDisputedPayload(pydantic.BaseModel):
    """A payment dispute was opened, escalated from an inquiry to a full dispute, or closed."""

    phase: t.Literal["opened", "escalated", "closed"]
    status: str
    reason: str
    amount: decimal.Decimal
    currency: str
    evidence_due_by: pydantic.AwareDatetime | None
    event: EventRef | None
    dashboard_url: str


class _NoAttendeeFields(pydantic.BaseModel):
    """Types sent without any attendee data: the person never saw the attendee notice (#1683)."""

    dashboard_url: str


class SeriesPassSoldPayload(_NoAttendeeFields):
    """A series pass was sold. It holds no name of the buyer."""

    series_name: str
    pass_name: str
    amount: decimal.Decimal
    currency: str
    ticket_count: int


class RsvpUpdatedPayload(_AttendeeFields):
    """An RSVP changed."""

    event: EventRef
    status: t.Literal["yes", "no", "maybe", "deleted"]
    previous_status: str | None = None


class MembershipRequestCreatedPayload(_NoAttendeeFields):
    """Someone asked to join the organization. It holds no name."""

    tier: str | None = None


class ContactMessageReceivedPayload(_NoAttendeeFields):
    """A contact message arrived. The sender, the subject and the body are never in it."""


class UpcomingEvent(pydantic.BaseModel):
    """An upcoming event in the summary."""

    name: str
    starts_at: pydantic.AwareDatetime
    attending: int
    capacity: int | None


class OrganizationSummaryPayload(pydantic.BaseModel):
    """A periodic summary of the organization."""

    cadence: Destination.SummaryCadence
    period_start: pydantic.AwareDatetime
    period_end: pydantic.AwareDatetime
    timezone: str
    tickets_sold: int  # Sold in the period and still valid when the summary is sent.
    event_cancellations: int = 0  # Tickets cancelled with the event in the period (not in tickets_sold).
    # Online ticket payments of the period, also of deleted accounts. Offline amounts are not included.
    gross: list[CurrencyAmount]
    refunds: int
    # Online ticket refunds of the period, also of deleted accounts. Offline amounts are not included.
    refunded: list[CurrencyAmount]
    rsvps_yes: int
    rsvps_no: int
    rsvps_maybe: int
    membership_requests: int
    pending_evaluations: int
    upcoming: list[UpcomingEvent]
    upcoming_total: int = 0
    dashboard_url: str


def _amount(amount: t.Any, currency: t.Any) -> str:
    return f"{amount} {currency}"


def _buyer(data: dict[str, t.Any], label: str = "Buyer", esc: Escape = plain) -> str:
    name = data.get("attendee_name")
    return f"\n{label}: {esc(str(name))}" if name else ""


def _item(title: str, text: str, envelope: Envelope) -> RenderedItem:
    return RenderedItem(title=title, description=text, url=envelope["data"]["dashboard_url"])


def _render_ticket_sold_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    data = envelope["data"]
    lines = ", ".join(f"{line['quantity']}× {esc(line['tier'])}" for line in data["lines"])
    noun = "ticket" if data["quantity"] == 1 else "tickets"
    text = (
        f"🎟️ {data['quantity']} {noun} sold for **{esc(data['event']['name'])}** ({lines}): "
        f"{_amount(data['total'], data['currency'])}{_buyer(data, esc=esc)}"
    )
    return _item("Tickets sold", text, envelope)


def _render_ticket_sold_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    lines = ", ".join(f"{line['quantity']}× {line['tier']}" for line in data["lines"])
    text = (
        f"{data['quantity']} ticket(s) sold for {data['event']['name']} ({lines}): "
        f"{_amount(data['total'], data['currency'])}{_buyer(data)}"
    )
    return _item("Tickets sold", text, envelope)


def _render_ticket_cancelled_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    data = envelope["data"]
    refund = f", refund {_amount(data['refund_amount'], data['currency'])}" if data.get("refund_amount") else ""
    text = f"❌ Ticket cancelled for **{esc(data['event']['name'])}** ({esc(data['tier'])}, {data['source']}){refund}"
    return _item("Ticket cancelled", text + _buyer(data, "Attendee", esc), envelope)


def _render_ticket_cancelled_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    refund = f", refund {_amount(data['refund_amount'], data['currency'])}" if data.get("refund_amount") else ""
    text = f"Ticket cancelled for {data['event']['name']} ({data['tier']}, {data['source']}){refund}"
    return _item("Ticket cancelled", text + _buyer(data, "Attendee"), envelope)


def _refund_text(data: dict[str, t.Any], bold: str, esc: Escape = plain) -> str:
    kind = "Partial refund" if data["partial"] else "Refund"
    event = data.get("event")
    where = f" for {bold}{esc(event['name'])}{bold}" if event else ""
    tier = f" ({esc(data['tier'])})" if data.get("tier") else ""
    return f"{kind}{where}{tier}: {_amount(data['amount'], data['currency'])}{_buyer(data, 'Attendee', esc)}"


def _render_ticket_refunded_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    return _item("Ticket refunded", "💸 " + _refund_text(envelope["data"], "**", esc), envelope)


def _render_ticket_refunded_pushover(envelope: Envelope) -> RenderedItem:
    return _item("Ticket refunded", _refund_text(envelope["data"], ""), envelope)


def _dispute_text(data: dict[str, t.Any], bold: str, esc: Escape = plain) -> str:
    text = f"Dispute {data['phase']} ({data['status']}): {_amount(data['amount'], data['currency'])}, {data['reason']}"
    if data.get("event"):
        text += f", {bold}{esc(data['event']['name'])}{bold}"
    if data.get("evidence_due_by"):
        due = datetime.datetime.fromisoformat(data["evidence_due_by"])
        text += f"\nEvidence due by {due.astimezone(datetime.UTC):%Y-%m-%d %H:%M} UTC"
    return text


def _render_dispute_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    return _item("Payment dispute", "⚠️ " + _dispute_text(envelope["data"], "**", esc), envelope)


def _render_dispute_pushover(envelope: Envelope) -> RenderedItem:
    return _item("Payment dispute", _dispute_text(envelope["data"], ""), envelope)


def _render_series_pass_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    data = envelope["data"]
    text = (
        f"🎫 Series pass sold: **{esc(data['pass_name'])}** for {esc(data['series_name'])} "
        f"({data['ticket_count']} tickets): {_amount(data['amount'], data['currency'])}"
    )
    return _item("Series pass sold", text, envelope)


def _render_series_pass_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    text = (
        f"Series pass sold: {data['pass_name']} for {data['series_name']} "
        f"({data['ticket_count']} tickets): {_amount(data['amount'], data['currency'])}"
    )
    return _item("Series pass sold", text, envelope)


def _rsvp_text(data: dict[str, t.Any], bold: str, esc: Escape = plain) -> str:
    name = esc(data["event"]["name"])
    if data["status"] == "deleted":
        text = f"RSVP removed for {bold}{name}{bold}"
    else:
        text = f"RSVP {data['status']} for {bold}{name}{bold}"
    return text + _buyer(data, "Attendee", esc)


def _render_rsvp_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    return _item("RSVP", "✅ " + _rsvp_text(envelope["data"], "**", esc), envelope)


def _render_rsvp_pushover(envelope: Envelope) -> RenderedItem:
    return _item("RSVP", _rsvp_text(envelope["data"], ""), envelope)


def _membership_text(data: dict[str, t.Any], esc: Escape = plain) -> str:
    tier = f" for {esc(data['tier'])}" if data.get("tier") else ""
    return f"New membership request{tier}"


def _render_membership_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    return _item("Membership request", "🙋 " + _membership_text(envelope["data"], esc), envelope)


def _render_membership_pushover(envelope: Envelope) -> RenderedItem:
    return _item("Membership request", _membership_text(envelope["data"]), envelope)


def _contact_text(data: dict[str, t.Any]) -> str:
    return "New contact message"


def _render_contact_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    return _item("Contact message", "✉️ " + _contact_text(envelope["data"]), envelope)


def _render_contact_pushover(envelope: Envelope) -> RenderedItem:
    return _item("Contact message", _contact_text(envelope["data"]), envelope)


def _local(value: str, zone: zoneinfo.ZoneInfo) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value).astimezone(zone)


def _amounts(items: list[dict[str, t.Any]]) -> str:
    return ", ".join(_amount(i["amount"], i["currency"]) for i in items) or "0"


def _summary_text(data: dict[str, t.Any], esc: Escape = plain) -> str:
    zone = zoneinfo.ZoneInfo(data["timezone"])
    start, end = _local(data["period_start"], zone), _local(data["period_end"], zone)
    lines = [
        f"Period: {start:%Y-%m-%d} to {end:%Y-%m-%d} ({data['timezone']})",
        f"Tickets sold: {data['tickets_sold']} (gross {_amounts(data['gross'])})",
        f"Tickets cancelled with the event: {data.get('event_cancellations', 0)}",
        f"Refunds: {data['refunds']} ({_amounts(data['refunded'])})",
        f"RSVPs: {data['rsvps_yes']} yes, {data['rsvps_no']} no, {data['rsvps_maybe']} maybe",
        f"Membership requests: {data['membership_requests']}",
        f"Pending evaluations: {data['pending_evaluations']}",
    ]
    upcoming = data["upcoming"]
    if upcoming:
        lines.append("Next 7 days:")
        for event in upcoming[:MAX_UPCOMING_LINES]:
            capacity = "-" if event["capacity"] is None else event["capacity"]
            starts = _local(event["starts_at"], zone)
            lines.append(f"{esc(event['name'])}, {starts:%Y-%m-%d}, {event['attending']}/{capacity}")
        more = max(data.get("upcoming_total", 0), len(upcoming)) - MAX_UPCOMING_LINES
        if more > 0:
            lines.append(f"and {more} more")
    return "\n".join(lines)


def _summary_title(data: dict[str, t.Any]) -> str:
    return "Weekly summary" if data["cadence"] == Destination.SummaryCadence.WEEKLY else "Daily summary"


def _render_summary_chat(envelope: Envelope, esc: Escape) -> RenderedItem:
    data = envelope["data"]
    return RenderedItem(
        title=f"📊 {_summary_title(data)}",
        description=_summary_text(data, esc),
        url=data["dashboard_url"],
        standalone=True,
    )


def _render_summary_pushover(envelope: Envelope) -> RenderedItem:
    data = envelope["data"]
    return RenderedItem(
        title=_summary_title(data), description=_summary_text(data), url=data["dashboard_url"], standalone=True
    )


def _renderers(
    chat: t.Callable[[Envelope, Escape], RenderedItem], pushover: t.Callable[[Envelope], RenderedItem]
) -> dict[str, t.Any]:
    """Register the chat renderer for Discord and Slack, each with the escape filter of its format."""
    return {
        DISCORD: lambda envelope: chat(envelope, escape_markdown),
        SLACK: lambda envelope: chat(envelope, escape_mrkdwn),
        PUSHOVER: pushover,
    }


for _spec in (
    EventSpec(
        type=TICKET_SOLD,
        scopes=ORG,
        payload_schema=TicketSoldPayload,
        pii_fields=PII,
        internal_fields=INTERNAL,
        renderers=_renderers(_render_ticket_sold_chat, _render_ticket_sold_pushover),
    ),
    EventSpec(
        type=TICKET_CANCELLED,
        scopes=ORG,
        payload_schema=TicketCancelledPayload,
        pii_fields=PII,
        internal_fields=INTERNAL,
        renderers=_renderers(_render_ticket_cancelled_chat, _render_ticket_cancelled_pushover),
    ),
    EventSpec(
        type=TICKET_REFUNDED,
        scopes=ORG,
        payload_schema=TicketRefundedPayload,
        pii_fields=PII,
        internal_fields=INTERNAL,
        renderers=_renderers(_render_ticket_refunded_chat, _render_ticket_refunded_pushover),
    ),
    EventSpec(
        type=PAYMENT_DISPUTED,
        scopes=ORG,
        payload_schema=PaymentDisputedPayload,
        renderers=_renderers(_render_dispute_chat, _render_dispute_pushover),
    ),
    EventSpec(
        type=SERIES_PASS_SOLD,
        scopes=ORG,
        payload_schema=SeriesPassSoldPayload,
        renderers=_renderers(_render_series_pass_chat, _render_series_pass_pushover),
    ),
    EventSpec(
        type=RSVP_UPDATED,
        scopes=ORG,
        payload_schema=RsvpUpdatedPayload,
        pii_fields=PII,
        internal_fields=INTERNAL,
        renderers=_renderers(_render_rsvp_chat, _render_rsvp_pushover),
    ),
    EventSpec(
        type=MEMBERSHIP_REQUEST_CREATED,
        scopes=ORG,
        payload_schema=MembershipRequestCreatedPayload,
        renderers=_renderers(_render_membership_chat, _render_membership_pushover),
    ),
    EventSpec(
        type=CONTACT_MESSAGE_RECEIVED,
        scopes=ORG,
        payload_schema=ContactMessageReceivedPayload,
        renderers=_renderers(_render_contact_chat, _render_contact_pushover),
    ),
    EventSpec(
        type=ORGANIZATION_SUMMARY,
        scopes=ORG,
        payload_schema=OrganizationSummaryPayload,
        renderers=_renderers(_render_summary_chat, _render_summary_pushover),
    ),
):
    register(_spec)
