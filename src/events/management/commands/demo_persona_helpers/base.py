# src/events/management/commands/demo_persona_helpers/base.py
"""Shared helpers for the demo persona seed (one demo organization per sales persona).

A persona is seeded once: the command skips it when its organization slug exists, so
these helpers only need to create. Each persona module calls them in this order:
``seed_owner`` -> ``seed_organization`` -> venues / series -> ``seed_event`` ->
``seed_tier`` -> ``seed_ticket`` -> ``attach_artwork``.

Memberships and potluck items come from ``demo_video_helpers.base`` (``upsert_membership``,
``upsert_potluck_item``): import them from there. Paid memberships, polls, announcements
and membership requests come from ``.features``.
"""

import datetime as dt
import typing as t
from dataclasses import dataclass
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib.auth.hashers import make_password
from django.contrib.gis.geos import Point
from django.db.models import F
from django.utils import timezone

from accounts.models import RevelUser
from events import models as events_models
from events.service import organization_service
from events.service.ticket_number_service import assign_ticket_numbers
from events.tasks.attendees import dispatch_attendee_rebuild
from events.utils.tier_pricing import effective_category_price, parse_price_map
from geo.models import City
from notifications.enums import DeliveryChannel
from questionnaires import models as questionnaires_models

from ..bootstrap_helpers.cover_art import _attach_cover
from ..bootstrap_helpers.logos import attach_logo
from ..bootstrap_helpers.venues import _build_grid_seats
from ..demo_video_helpers.base import (
    DEMO_PASSWORD,
    EvaluationStatus,
    drop_default_ticket_tier,
    upsert_choice_question,
    upsert_event,
    upsert_free_text_question,
    upsert_questionnaire,
    upsert_rsvp,
    upsert_section,
    upsert_submission,
    upsert_ticket_tier,
    vienna,
)

VIENNA_TZ = ZoneInfo("Europe/Vienna")

#: Deliberately fake: the ``00`` check digits make this IBAN invalid.
PAYMENT_INSTRUCTIONS = (
    "Please pay by bank transfer to **AT00 0000 0000 0000 0000** (demo account, not real) and use your name "
    "as the reference. We confirm your ticket when the money arrives."
)

MONDAY, TUESDAY, WEDNESDAY, THURSDAY, FRIDAY, SATURDAY, SUNDAY = range(7)

_GUESTS: tuple[tuple[str, str], ...] = (
    ("Anna", "Gruber"),
    ("Mehmet", "Yilmaz"),
    ("Jelena", "Petrović"),
    ("Lukas", "Steiner"),
    ("Amara", "Okafor"),
    ("Sophie", "Wagner"),
    ("Tomasz", "Nowak"),
    ("Leila", "Haddad"),
    ("David", "Hofbauer"),
    ("Mei", "Chen"),
    ("Katharina", "Pichler"),
    ("Rafael", "Santos"),
)


@dataclass(frozen=True)
class Persona:
    """One sales persona and the function that seeds its demo organization."""

    key: str
    org_slug: str
    seed: t.Callable[[], None]


@dataclass(frozen=True)
class SeatedVenue:
    """A seeded one-sector venue, with its categories by name and its seats by label."""

    venue: events_models.Venue
    sector: events_models.VenueSector
    categories: dict[str, events_models.PriceCategory]
    seats: dict[str, events_models.VenueSeat]


def owner_email(key: str) -> str:
    """The login of the persona's organization owner."""
    return f"{key}.owner@example.com"


def _user(email: str, first_name: str, last_name: str) -> RevelUser:
    """Get or create a verified demo account with the shared password.

    Its notifications are in-app only, so that a reseed does not flood the demo mailbox.
    """
    user, created = RevelUser.objects.get_or_create(
        username=email,
        defaults={
            "email": email,
            "first_name": first_name,
            "last_name": last_name,
            "email_verified": True,
            "password": make_password(DEMO_PASSWORD),
        },
    )
    if created:
        preferences = user.notification_preferences
        preferences.disable_channel(DeliveryChannel.EMAIL)
        preferences.save(update_fields=["enabled_channels", "notification_type_settings"])
    return user


def seed_owner(key: str, first_name: str, last_name: str) -> RevelUser:
    """The persona's owner account, ``<key>.owner@example.com``."""
    return _user(owner_email(key), first_name, last_name)


def guests() -> list[RevelUser]:
    """The 12 guests that all personas share, always in the same order."""
    return [_user(f"{first.lower()}.guest@example.com", first, last) for first, last in _GUESTS]


def seed_staff(
    key: str,
    organization: events_models.Organization,
    first_name: str,
    last_name: str,
    permissions: events_models.PermissionMap,
) -> None:
    """Add the account ``<key>.staff@example.com`` to the organization's staff."""
    user = _user(f"{key}.staff@example.com", first_name, last_name)
    organization_service.add_staff(organization, user, events_models.PermissionsSchema(default=permissions))


def linz() -> City:
    """The Linz city row. The bundled city list has only the largest cities, so it is created when missing."""
    city = City.objects.filter(name="Linz", country="Austria").first()
    return city or City.objects.create(
        name="Linz",
        ascii_name="Linz",
        country="Austria",
        iso2="AT",
        iso3="AUT",
        admin_name="Oberösterreich",
        capital="admin",
        population=204846,
        city_id=-1,  # not a real worldcities id, so it cannot clash with one
        location=Point(14.2861, 48.3058, srid=4326),
    )


def seed_organization(
    key: str,
    *,
    name: str,
    slug: str,
    owner: RevelUser,
    description: str,
    address: str,
    city: City | None = None,
    tags: t.Sequence[str] = (),
    contact_email: str | None = None,
) -> events_models.Organization:
    """Create the persona's public organization, tagged with ``key`` and ``tags``.

    ``city`` defaults to Vienna.
    """
    # Create, not upsert: an organization that someone else made with this slug must never change hands.
    organization = events_models.Organization.objects.create(
        name=name,
        slug=slug,
        owner=owner,
        description=description,
        visibility=events_models.Organization.Visibility.PUBLIC,
        city=city or vienna(),
        address=address,
        accept_membership_requests=True,
        contact_email=contact_email or f"hello@{slug}.example.com",
        contact_email_verified=True,
    )
    organization.add_tags(key, *tags)
    return organization


def seed_series(
    key: str,
    organization: events_models.Organization,
    *,
    name: str,
    slug: str,
    description: str,
    tags: t.Sequence[str] = (),
) -> events_models.EventSeries:
    """Create an event series tagged with ``key`` and ``tags``.

    Put events in it with ``seed_event(..., event_series=series)``.
    """
    series = events_models.EventSeries.objects.create(
        organization=organization, name=name, slug=slug, description=description
    )
    series.add_tags(key, *tags)
    return series


def seed_event(
    key: str,
    organization: events_models.Organization,
    *,
    slug: str,
    name: str,
    description: str,
    start: dt.datetime,
    duration: dt.timedelta,
    address: str | None = None,
    tags: t.Sequence[str] = (),
    **extra: t.Any,
) -> events_models.Event:
    """Create a public event tagged with ``key`` and ``tags``.

    A past ``start`` makes the event CLOSED. Address and city default to the organization's.
    Events require a ticket by default: the paused tier that the signal creates is removed,
    so add tiers with ``seed_tier``. Pass ``requires_ticket=False`` for an RSVP event.
    ``extra`` sets any other ``Event`` field.
    """
    if start < timezone.now():
        extra.setdefault("status", events_models.Event.EventStatus.CLOSED)
    extra.setdefault("city", organization.city)
    event = upsert_event(
        organization=organization,
        slug=slug,
        name=name,
        description=description,
        address=address or organization.address or "",
        start=start,
        duration=duration,
        **extra,
    )
    drop_default_ticket_tier(event)
    event.add_tags(key, *tags)
    return event


def weekday_ahead(weekday: int, *, weeks: int, hour: int, minute: int = 0) -> dt.datetime:
    """The first ``weekday`` (Monday = 0) at least ``weeks`` (>= 1) weeks from today, Vienna wall-clock time."""
    earliest = timezone.localdate(timezone=VIENNA_TZ) + dt.timedelta(weeks=weeks)
    day = earliest + dt.timedelta(days=(weekday - earliest.weekday()) % 7)
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=VIENNA_TZ)


def weekday_back(weekday: int, *, weeks: int, hour: int, minute: int = 0) -> dt.datetime:
    """The last ``weekday`` (Monday = 0) at least ``weeks`` (>= 1) weeks before today, Vienna wall-clock time."""
    latest = timezone.localdate(timezone=VIENNA_TZ) - dt.timedelta(weeks=weeks)
    day = latest - dt.timedelta(days=(latest.weekday() - weekday) % 7)
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=VIENNA_TZ)


def seed_tier(
    event: events_models.Event, name: str, price: str | Decimal = "0", **extra: t.Any
) -> events_models.TicketTier:
    """Create a EUR tier on sale: FREE for price 0, else OFFLINE bank transfer (never ONLINE, no Stripe account).

    ``extra`` sets any other ``TicketTier`` field (``total_quantity``, ``display_order``, seating, ...).
    """
    amount = Decimal(price)
    methods = events_models.TicketTier.PaymentMethod
    return upsert_ticket_tier(
        event,
        name,
        price=amount,
        currency="EUR",
        payment_method=methods.OFFLINE if amount else methods.FREE,
        manual_payment_instructions=PAYMENT_INSTRUCTIONS if amount else None,
        **extra,
    )


def seed_ticket(
    tier: events_models.TicketTier,
    user: RevelUser,
    *,
    seat: events_models.VenueSeat | None = None,
    status: events_models.Ticket.TicketStatus | None = None,
    guest_name: str | None = None,
) -> events_models.Ticket:
    """Issue one ticket to ``user`` and count it on ``tier.quantity_sold``.

    ``status`` defaults to CHECKED_IN for a past event (checked in by the owner at the start
    time) and ACTIVE otherwise. ``guest_name`` defaults to the user's display name.
    A seat on a category-priced tier stamps ``price_paid``.
    """
    event = tier.event
    statuses = events_models.Ticket.TicketStatus
    status = status or (statuses.CHECKED_IN if event.start < timezone.now() else statuses.ACTIVE)
    checked_in = status == statuses.CHECKED_IN
    price_paid = None
    if seat and tier.category_prices:
        price_paid = effective_category_price(
            parse_price_map(tier.category_prices), seat.default_price_category_id, tier.price
        )
    ticket = events_models.Ticket(
        event=event,
        tier=tier,
        user=user,
        guest_name=guest_name or user.get_display_name(),
        status=status,
        seat=seat,
        price_paid=price_paid,
        checked_in_at=event.start if checked_in else None,
        checked_in_by=event.organization.owner if checked_in else None,
    )
    ticket.full_clean()
    # bulk_create skips the signals: "ticket created" is a mandatory email, and a reseed would send hundreds.
    # The other two signal effects that a new ticket needs follow by hand.
    events_models.Ticket.objects.bulk_create([ticket])
    assign_ticket_numbers([ticket])
    dispatch_attendee_rebuild(event.pk, ticket_id=str(ticket.pk))
    # No signal maintains the counter; checkout moves it itself, and so does the seed.
    events_models.TicketTier.objects.filter(pk=tier.pk).update(quantity_sold=F("quantity_sold") + 1)
    tier.quantity_sold += 1
    return ticket


def sell(tier: events_models.TicketTier, users: t.Iterable[RevelUser]) -> None:
    """One ticket on ``tier`` for each user."""
    for user in users:
        seed_ticket(tier, user)


def seed_rsvps(event: events_models.Event, users: t.Iterable[RevelUser]) -> None:
    """One YES RSVP to ``event`` for each user."""
    for user in users:
        upsert_rsvp(event, user)


def session(
    title: str, offset: int, minutes: int, location: str, description: str | None = None, *, required: bool = False
) -> dict[str, t.Any]:
    """One ``Event.schedule`` entry, ``offset`` minutes after the event start."""
    return {
        "title": title,
        "description": description,
        "offset_minutes": offset,
        "duration_minutes": minutes,
        "location": location,
        "is_required": required,
    }


class Form(t.NamedTuple):
    """An admission questionnaire with its choice questions and free-text questions."""

    questionnaire: questionnaires_models.Questionnaire
    choices: list[tuple[questionnaires_models.MultipleChoiceQuestion, list[questionnaires_models.MultipleChoiceOption]]]
    texts: list[questionnaires_models.FreeTextQuestion]


def seed_form(
    organization: events_models.Organization,
    *,
    name: str,
    description: str,
    events: list[events_models.Event],
    section: str,
    choices: t.Sequence[tuple[str, list[str]]],
    texts: t.Sequence[str],
) -> Form:
    """A published, manually reviewed questionnaire gating ``events``: choice questions first, then free text."""
    questionnaire = upsert_questionnaire(organization=organization, name=name, description=description, events=events)
    part = upsert_section(questionnaire, section)
    return Form(
        questionnaire,
        [
            upsert_choice_question(part, question, options, order=order)
            for order, (question, options) in enumerate(choices, 1)
        ],
        [upsert_free_text_question(part, question, order=order) for order, question in enumerate(texts, 1)],
    )


def apply(
    form: Form,
    event: events_models.Event,
    user: RevelUser,
    *,
    picks: t.Sequence[int],
    answers: t.Sequence[str],
    verdict: str,
    days_ago: int,
    comments: str = "",
) -> None:
    """Submit ``form`` for ``user``. ``picks`` are option indices, one per choice question."""
    scores: dict[str, Decimal] = {EvaluationStatus.APPROVED: Decimal("85"), EvaluationStatus.REJECTED: Decimal("30")}
    upsert_submission(
        user=user,
        event=event,
        questionnaire=form.questionnaire,
        free_text=dict(zip(form.texts, answers, strict=True)),
        choices={question: options[pick] for (question, options), pick in zip(form.choices, picks, strict=True)},
        submitted_days_ago=days_ago,
        status=verdict,
        score=scores.get(verdict),
        comments=comments,
    )


def seed_seated_venue(
    organization: events_models.Organization,
    *,
    name: str,
    zones: t.Sequence[tuple[str, str, str]],
    seats_per_row: int,
    aisles: t.Sequence[int] = (),
    accessible: t.Collection[str] = (),
    sector_name: str = "Stalls",
) -> SeatedVenue:
    """Create a venue with one seated sector at the organization's address.

    ``zones`` are ``(category name, hex colour, row letters)``, front to back, for example
    ``("Front", "#dc2626", "AB")``. Seat labels are row letter plus number (``"A1"``).
    ``aisles`` are the seat numbers after which a gap is drawn. ``accessible`` are seat labels.
    """
    rows = [row for _, _, letters in zones for row in letters]
    capacity = len(rows) * seats_per_row
    venue = events_models.Venue.objects.create(
        organization=organization,
        name=name,
        city=organization.city,
        address=organization.address,
        capacity=capacity,
    )
    sector = events_models.VenueSector.objects.create(venue=venue, name=sector_name, capacity=capacity)
    categories = {
        zone: events_models.PriceCategory.objects.create(venue=venue, name=zone, color=color, display_order=order)
        for order, (zone, color, _) in enumerate(zones)
    }
    seats = events_models.VenueSeat.objects.bulk_create(
        _build_grid_seats(
            sector,
            rows,
            seats_per_row,
            list(aisles),
            accessible=set(accessible),
            category_by_row={row: categories[zone] for zone, _, letters in zones for row in letters},
        )
    )
    return SeatedVenue(venue, sector, categories, {seat.label: seat for seat in seats})


def attach_artwork(organization: events_models.Organization, *covers: str) -> None:
    """Give the organization a logo and cover art, and every event of it cover art.

    ``covers`` are file names in ``bootstrap_helpers/assets/covers``. The organization gets the
    first one; events get them in turn, by start date. Call it after all events exist.
    """
    attach_logo(organization, key=organization.slug, name=organization.name)
    _attach_cover(organization, covers[0])
    for index, event in enumerate(events_models.Event.objects.filter(organization=organization).order_by("start")):
        _attach_cover(event, covers[index % len(covers)])


__all__ = [
    "FRIDAY",
    "MONDAY",
    "SATURDAY",
    "SUNDAY",
    "THURSDAY",
    "TUESDAY",
    "VIENNA_TZ",
    "WEDNESDAY",
    "Form",
    "Persona",
    "SeatedVenue",
    "apply",
    "attach_artwork",
    "guests",
    "linz",
    "owner_email",
    "seed_event",
    "seed_form",
    "seed_organization",
    "seed_owner",
    "seed_rsvps",
    "seed_seated_venue",
    "seed_series",
    "seed_staff",
    "seed_ticket",
    "seed_tier",
    "sell",
    "session",
    "weekday_ahead",
    "weekday_back",
]
