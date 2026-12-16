# src/events/management/commands/bootstrap_helpers/couples.py
# Seed descriptions keep each markdown paragraph on one line: hard wraps render as line breaks in the web app.
# ruff: noqa: E501
"""A couples' event with group ticket tiers (#1770) for the bootstrap process."""

import datetime
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import structlog
from django.utils import timezone

from events import models as events_models

from .base import BootstrapState

logger = structlog.get_logger(__name__)

_TIER = events_models.TicketTier
_DESCRIPTION = """# Candlelight Supper & Dance for Couples

An evening for two: a three-course candlelight supper, then a live swing band and an open dance floor until late.

## The Evening
- **19:00** Welcome glass and seating
- **19:30** Three-course supper
- **21:30** Beginner dance lesson (no experience needed)
- **22:00** Live band and open floor

## Tickets
One ticket admits your whole group: book a **Couple** ticket for two, or a **Table for Four** to come with friends. Every guest's name is needed at checkout for the couple tickets.
"""


def create_couples_event(state: BootstrapState) -> None:
    """Create the couples' event, its group tiers and one group ticket.

    Run it after ``create_ticket_tiers``: the event then gets no "comprehensive" single tiers.
    """
    logger.info("Creating the couples' event with group tickets...")
    now = timezone.now()
    city = state.cities["vienna"]
    tz = ZoneInfo(city.timezone) if city.timezone else timezone.get_current_timezone()
    start = (now.astimezone(tz) + timedelta(days=21)).replace(hour=19, minute=0, second=0, microsecond=0)

    event = events_models.Event.objects.create(
        organization=state.orgs["alpha"],
        name="Candlelight Supper & Dance for Couples",
        slug="candlelight-supper-dance-couples",
        event_type=events_models.Event.EventType.PUBLIC,
        visibility=events_models.Event.Visibility.PUBLIC,
        status=events_models.Event.EventStatus.OPEN,
        city=city,
        requires_ticket=True,
        start=start,
        end=start + timedelta(hours=5),
        max_attendees=80,
        max_tickets_per_user=8,  # places per user: room for a table of four (#1770)
        description=_DESCRIPTION,
        address="Palais Ferstel, Strauchgasse 4, 1010 Vienna, Austria",
    )
    event.add_tags("food", "music", "social")
    _TIER.objects.filter(event=event, name=events_models.DEFAULT_TICKET_TIER_NAME).delete()
    state.events["couples_night"] = event

    couple = _create_tiers(event, now)
    _sell_couple_ticket(state, event, couple)


def _create_tiers(event: events_models.Event, now: datetime.datetime) -> _TIER:
    """Create three group tiers and one single tier; return the couple tier."""
    common: dict[str, object] = {
        "event": event,
        "visibility": _TIER.Visibility.PUBLIC,
        "purchasable_by": _TIER.PurchasableBy.PUBLIC,
        "currency": "EUR",
        "sales_start_at": now - timedelta(days=7),
        "sales_end_at": event.start,
    }
    couple = _TIER.objects.create(
        **common,
        name="Couple (2 people)",
        payment_method=_TIER.PaymentMethod.FREE,
        price=Decimal("0.00"),
        people_per_ticket=2,
        require_guest_names=True,
        total_quantity=40,
        description="One free ticket for two people. Both names are needed at checkout.",
    )
    _TIER.objects.create(
        **common,
        name="Table for Four",
        payment_method=_TIER.PaymentMethod.OFFLINE,
        price=Decimal("120.00"),
        people_per_ticket=4,
        total_quantity=20,
        description="One ticket for a table of four, €120 for the whole table. Pay by bank transfer.",
        manual_payment_instructions="Transfer **120.00 EUR** to IBAN AT12 3456 7890 1234 5678 (Revel Events Bank). Reference: your ticket number.",
    )
    _TIER.objects.create(
        **common,
        name="Pay What You Can (Pair)",
        payment_method=_TIER.PaymentMethod.ONLINE,
        price_type=_TIER.PriceType.PWYC,
        price=Decimal("40.00"),
        pwyc_min=Decimal("20.00"),
        pwyc_max=Decimal("100.00"),
        people_per_ticket=2,
        total_quantity=10,
        description="One ticket for two people. Pay what you can for the pair, from €20.",
    )
    _TIER.objects.create(
        **common,
        name="Single Ticket",
        payment_method=_TIER.PaymentMethod.ONLINE,
        price=Decimal("35.00"),
        total_quantity=10,
        description="One person. Come alone and meet a dance partner on the floor.",
    )
    return couple


def _sell_couple_ticket(state: BootstrapState, event: events_models.Event, tier: _TIER) -> None:
    """Give Hannah one couple ticket: a lead row and one named companion that share ``group_id``."""
    buyer = state.users["attendee_2"]
    lead = events_models.Ticket(
        event=event,
        tier=tier,
        user=buyer,
        status=events_models.Ticket.TicketStatus.ACTIVE,
        guest_name=buyer.get_display_name(),
    )
    lead.group_id = lead.id
    lead.save()
    events_models.Ticket.objects.create(
        event=event,
        tier=tier,
        user=buyer,
        status=events_models.Ticket.TicketStatus.ACTIVE,
        guest_name="Sam Partner",
        group_id=lead.id,
    )
    # quantity_sold counts places (people), not tickets (#1770).
    tier.quantity_sold = tier.people_per_ticket
    tier.save(update_fields=["quantity_sold"])
