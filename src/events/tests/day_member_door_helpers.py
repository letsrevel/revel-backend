"""Shared fixtures of the day-member door tests (#2072)."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    MembershipRecord,
    MembershipTier,
    Organization,
    Ticket,
    TicketDayMember,
    TicketTier,
)
from events.service import day_member_service, day_member_texts

NAME, EMAIL = "Ada Person", "ada.person@example.org"
EVENT_RULE, TIER_RULE, OPTIONAL = "I accept the house rules.", "I am over 18.", "Send me news."
QUEUE = "events.service.day_member_email.queue_for_tickets"


@pytest.fixture
def door_event(organization: Organization) -> Event:
    """An event under way, with one required and one optional box."""
    start = timezone.now() - timedelta(minutes=5)
    event = Event.objects.create(
        organization=organization,
        name="Door Event",
        slug="door-event",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        max_attendees=100,
        start=start,
        end=start + timedelta(hours=5),
        status=Event.EventStatus.OPEN,
        requires_ticket=True,
        checkboxes=[{"text": EVENT_RULE, "required": True}, {"text": OPTIONAL, "required": False}],
    )
    event.ticket_tiers.update(sales_paused=False)
    return event


@pytest.fixture
def day_member_tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(
        organization=organization, name="Day Member", kind=MembershipTier.Kind.TEMPORARY
    )


@pytest.fixture
def tier(door_event: Event, day_member_tier: MembershipTier) -> TicketTier:
    """A granting OFFLINE tier that takes other people."""
    return TicketTier.objects.create(
        event=door_event,
        name="Day Tier",
        price=Decimal("5.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.OFFLINE,
        grants_membership_tier=day_member_tier,
        max_tickets_per_user=10,
        checkboxes=[{"text": TIER_RULE, "required": True}],
    )


@pytest.fixture
def buyer(public_user: RevelUser) -> RevelUser:
    public_user.first_name, public_user.last_name = "Bruno", "Buyer"
    public_user.save()
    return public_user


@pytest.fixture
def make_ticket(tier: TicketTier, buyer: RevelUser) -> t.Callable[..., Ticket]:
    """A ticket without signals, so that no hook runs before the person exists."""

    def _make(status: str = Ticket.TicketStatus.ACTIVE, **kwargs: t.Any) -> Ticket:
        kwargs.setdefault("tier", tier)
        ticket = Ticket(event=kwargs["tier"].event, user=buyer, status=status, guest_name="", **kwargs)
        return Ticket.objects.bulk_create([ticket])[0]

    return _make


@pytest.fixture
def person_ticket(make_ticket: t.Callable[..., Ticket]) -> t.Callable[..., Ticket]:
    """A ticket of another person, by default emailed with the frozen texts."""

    def _make(
        status: str = Ticket.TicketStatus.ACTIVE,
        *,
        emailed: bool = True,
        name: str = NAME,
        email: str = EMAIL,
        **kwargs: t.Any,
    ) -> Ticket:
        ticket = make_ticket(status, **kwargs)
        row, _changed = day_member_service.set_person(ticket, name, email)
        if emailed:
            day_member_texts.freeze(row, ticket.event, ticket.tier)
            row.emailed_at = timezone.now()
            row.save()
        return ticket

    return _make


def row_of(ticket: Ticket) -> TicketDayMember:
    return TicketDayMember.objects.get(ticket=ticket)


def own_code(ticket: Ticket) -> str:
    return f"guest:{row_of(ticket).code}"


def written_state(ticket: Ticket) -> tuple[t.Any, ...]:
    """Everything that a refused check-in must leave alone."""
    fresh = Ticket.objects.values("status", "checked_in_at", "checked_in_by", "price_paid", "ticket_number").get(
        pk=ticket.pk
    )
    row = TicketDayMember.objects.filter(ticket=ticket).values().first()
    return fresh, row, MembershipRecord.objects.count()
