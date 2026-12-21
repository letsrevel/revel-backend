# src/events/management/commands/demo_persona_helpers/stages.py
# ruff: noqa: E501
"""Stage personas: theatre, venue, conference, comedy."""

import datetime as dt
import typing as t
from decimal import Decimal

from django.db.models import F

from accounts.models import RevelUser
from events import models as events_models
from events.service import recurrence_service, series_pass_holder_service

from ..demo_video_helpers.base import drop_default_ticket_tier
from .base import (
    FRIDAY,
    SATURDAY,
    SUNDAY,
    THURSDAY,
    Persona,
    attach_artwork,
    guests,
    linz,
    seed_event,
    seed_organization,
    seed_owner,
    seed_seated_venue,
    seed_series,
    seed_ticket,
    seed_tier,
    weekday_ahead,
    weekday_back,
)

THEATRE_SLUG = "theater-am-guertel"


def seed_theatre() -> None:
    """Theater am Gürtel: a seated house, one running production and a closed-out premiere."""
    key = "theatre"
    owner = seed_owner(key, "Miriam", "Lechner")
    org = seed_organization(
        key,
        name="Theater am Gürtel",
        slug=THEATRE_SLUG,
        owner=owner,
        description=(
            "A small independent theatre in a converted railway arch under the U6. Eighty seats, a bar that opens an hour before the show, and new writing from Vienna.\n\n"
            "The trains are part of the sound design. We have stopped apologising for them."
        ),
        address="Währinger Gürtel 180, 1180 Wien",
        tags=("theatre", "culture"),
    )
    house = seed_seated_venue(
        org,
        name="Bogensaal",
        zones=(("Front", "#dc2626", "AB"), ("Middle", "#f59e0b", "CDE"), ("Rear", "#7c3aed", "FGH")),
        seats_per_row=10,
        aisles=(5,),
    )
    prices = {"Front": "28.00", "Middle": "22.00", "Rear": "16.00"}
    category_prices = {str(house.categories[zone].id): price for zone, price in prices.items()}
    series = seed_series(
        key,
        org,
        name="Die letzte Straßenbahn",
        slug="die-letzte-strassenbahn",
        description="A night-shift tram driver, three passengers and a route that no longer exists. Our current production, in German with English surtitles.",
        tags=("theatre",),
    )
    people = guests()
    description = (
        "Line 8 stopped running in 1989. Tonight it takes one more trip, and nobody on board wants to say where they get off.\n\n"
        "In German with English surtitles. 95 minutes, no interval. The bar opens one hour before the show."
    )
    performances = (
        (
            "premiere",
            "Premiere",
            weekday_back(FRIDAY, weeks=2, hour=19, minute=30),
            ("A3", "A4", "B5", "C1", "C2", "E7", "F4", "G6"),
        ),
        (
            "friday",
            "Friday performance",
            weekday_ahead(FRIDAY, weeks=1, hour=19, minute=30),
            ("A5", "A6", "B4", "D5", "D6", "F1"),
        ),
        (
            "saturday",
            "Saturday performance",
            weekday_ahead(SATURDAY, weeks=2, hour=19, minute=30),
            ("B1", "B2", "C5", "C6", "H9"),
        ),
        ("matinee", "Sunday matinee", weekday_ahead(SUNDAY, weeks=3, hour=15), ("A1", "E5", "E6")),
    )
    for slug, label, start, sold in performances:
        event = seed_event(
            key,
            org,
            slug=f"die-letzte-strassenbahn-{slug}",
            name=f"Die letzte Straßenbahn: {label}",
            description=description,
            start=start,
            duration=dt.timedelta(hours=2),
            venue=house.venue,
            event_series=series,
            tags=("theatre",),
        )
        tier = seed_tier(
            event,
            "Reserved seating",
            prices["Middle"],
            venue=house.venue,
            sector=house.sector,
            seat_assignment_mode="user_choice",
            category_prices=category_prices,
        )
        for guest, seat in zip(people, sold):
            seed_ticket(tier, guest, seat=house.seats[seat])

    attach_artwork(org, "art_opening.jpg", "seated_concert.jpg")


CONFERENCE_SLUG = "vienna-open-source-days"
COMEDY_SLUG = "lachkeller"
VENUE_SLUG = "werk-halle"


def _sell(tier: events_models.TicketTier, people: t.Sequence[RevelUser]) -> None:
    """One ticket per person on ``tier``."""
    for person in people:
        seed_ticket(tier, person)


def _session(offset: int, minutes: int, title: str, room: str, description: str | None = None) -> dict[str, t.Any]:
    """One ``Event.schedule`` entry, ``offset`` minutes after the event start."""
    return {
        "title": title,
        "description": description,
        "offset_minutes": offset,
        "duration_minutes": minutes,
        "location": room,
        "is_required": False,
    }


def _conference_day(
    org: events_models.Organization,
    series: events_models.EventSeries,
    *,
    slug: str,
    name: str,
    description: str,
    start: dt.datetime,
    schedule: list[dict[str, t.Any]],
    prices: tuple[str, str, str],
) -> dict[str, events_models.TicketTier]:
    """One day of the conference with its early bird, regular and student tiers, by name."""
    event = seed_event(
        "conference",
        org,
        slug=slug,
        name=name,
        description=description,
        start=start,
        duration=dt.timedelta(hours=9),
        event_series=series,
        schedule=schedule,
        max_attendees=250,
        tags=("tech",),
    )
    early, regular, student = prices
    return {
        "Early bird": seed_tier(
            event,
            "Early bird",
            early,
            total_quantity=60,
            display_order=0,
            sales_end_at=start - dt.timedelta(weeks=2),
        ),
        "Regular": seed_tier(event, "Regular", regular, total_quantity=150, display_order=1),
        "Student": seed_tier(event, "Student", student, total_quantity=40, display_order=2),
    }


def _hold_passes(series_pass: events_models.SeriesPass, holders: t.Sequence[RevelUser]) -> None:
    """Give each holder a paid, ACTIVE pass with its tickets and move the counters, as a purchase does.

    No purchase service call: it notifies the holder by email. ``materialize_tickets`` numbers the tickets and
    sends nothing.
    """
    links = list(series_pass.tier_links.all())
    for holder in holders:
        held = events_models.HeldSeriesPass.objects.create(
            series_pass=series_pass,
            user=holder,
            price_paid=series_pass.price,
            status=events_models.HeldSeriesPass.HeldSeriesPassStatus.ACTIVE,
        )
        series_pass_holder_service.materialize_tickets(
            held, links, events_models.Ticket.TicketStatus.ACTIVE, price_paid=series_pass.price / len(links)
        )
        events_models.TicketTier.objects.filter(pk__in=[link.tier_id for link in links]).update(
            quantity_sold=F("quantity_sold") + 1
        )
        events_models.SeriesPass.objects.filter(pk=series_pass.pk).update(quantity_sold=F("quantity_sold") + 1)
    series_pass_holder_service.rebuild_attendee_visibility(link.event_id for link in links)


def seed_conference() -> None:
    """Vienna Open Source Days: three days in one series, a pass for all of them and last edition's main day."""
    key = "conference"
    owner = seed_owner(key, "Jonas", "Brandstätter")
    org = seed_organization(
        key,
        name="Vienna Open Source Days",
        slug=CONFERENCE_SLUG,
        owner=owner,
        description=(
            "A community-run conference about open source software and the people who maintain it, usually on their own time.\n\n"
            "Three days of workshops, talks and unconference sessions in Vienna. No booth bingo, decent coffee, and a quiet room that is really quiet."
        ),
        address="Erdberger Lände 90, 1030 Wien",
        tags=("tech", "community"),
    )
    series = seed_series(
        key,
        org,
        name="Open Source Days",
        slug="open-source-days",
        description="Workshop day, conference day and community day. Book one day or take the pass for all three.",
        tags=("tech",),
    )
    first_day = weekday_ahead(FRIDAY, weeks=6, hour=9)
    workshops = _conference_day(
        org,
        series,
        slug="open-source-days-workshops",
        name="Open Source Days: Workshops",
        description="Small rooms, laptops open. Pick one morning and one afternoon workshop.\n\nBring a charger. The sockets are plentiful but not infinite.",
        start=first_day,
        prices=("45.00", "65.00", "20.00"),
        schedule=[
            _session(0, 60, "Registration and coffee", "Foyer"),
            _session(60, 180, "Your first pull request, without the panic", "Room Ada", "With Nadia Feretti."),
            _session(60, 180, "Packaging that other people can install", "Room Grace", "With Oskar Lindqvist."),
            _session(240, 60, "Lunch", "Foyer"),
            _session(300, 180, "Profiling before guessing", "Room Ada", "With Priya Raman."),
            _session(300, 180, "Writing documentation people finish reading", "Room Grace", "With Benedikt Auer."),
        ],
    )
    talks = _conference_day(
        org,
        series,
        slug="open-source-days-conference",
        name="Open Source Days: Conference",
        description="The main day: two tracks of talks on maintaining, funding and securing open software.\n\nQuestions are welcome. Comments disguised as questions are tolerated once.",
        start=first_day + dt.timedelta(days=1),
        prices=("55.00", "75.00", "25.00"),
        schedule=[
            _session(0, 60, "Doors and coffee", "Foyer"),
            _session(60, 60, "Keynote: the maintainer is a person", "Main Hall", "With Dr. Ilse Varga."),
            _session(135, 45, "Reproducible builds in a small team", "Main Hall", "With Tarek Mansour."),
            _session(135, 45, "Accessibility is not a plugin", "Room Ada", "With Johanna Kirchner."),
            _session(300, 45, "Who pays for the boring parts?", "Main Hall", "With Lucia Benetti."),
            _session(360, 45, "Threat modelling for volunteers", "Room Ada", "With Kwame Asante."),
            _session(450, 60, "Lightning talks", "Main Hall", "Five minutes each. The gong is real."),
        ],
    )
    community = _conference_day(
        org,
        series,
        slug="open-source-days-community",
        name="Open Source Days: Community Day",
        description="An unconference and contribution sprints. The programme is written on a wall in the morning.\n\nBeginners are welcome at every table.",
        start=first_day + dt.timedelta(days=2),
        prices=("15.00", "25.00", "5.00"),
        schedule=[
            _session(0, 45, "Pitch your session", "Main Hall", "Hosted by Marek Sobotka."),
            _session(60, 180, "Contribution sprints", "Room Ada", "Maintainers bring issues, you bring curiosity."),
            _session(60, 180, "Open tables", "Room Grace"),
            _session(300, 90, "Running a project without burning out", "Main Hall", "Circle with Theresa Moser."),
            _session(420, 60, "Show and tell, then tidy up", "Main Hall"),
        ],
    )
    days = (workshops, talks, community)

    series_pass = events_models.SeriesPass.objects.create(
        event_series=series,
        name="All three days",
        description="A regular ticket for the workshop day, the conference day and community day, for less than the three separately.",
        price=Decimal("135.00"),
        pro_rata_discount=Decimal("40.00"),
        currency="EUR",
        payment_method=events_models.TicketTier.PaymentMethod.OFFLINE,
        total_quantity=80,
    )
    for tiers in days:
        events_models.SeriesPassTierLink.objects.create(
            series_pass=series_pass, event=tiers["Regular"].event, tier=tiers["Regular"]
        )
    people = guests()
    _hold_passes(series_pass, people[:3])
    _sell(workshops["Early bird"], people[3:6])
    _sell(talks["Early bird"], people[3:9])
    _sell(talks["Student"], people[9:11])
    _sell(community["Regular"], people[6:10])

    last_edition = seed_event(
        key,
        org,
        slug="open-source-days-last-edition",
        name="Open Source Days: Last edition, conference day",
        description="One day, two tracks, one projector that needed persuading. Thank you for coming.",
        start=weekday_back(SATURDAY, weeks=45, hour=9),
        duration=dt.timedelta(hours=9),
        event_series=series,
        tags=("tech",),
    )
    _sell(seed_tier(last_edition, "Regular", "65.00", total_quantity=150), people[:8])

    attach_artwork(org, "tech_workshop.jpg", "tech_talk_may.jpg", "sold_out_workshop.jpg", "spring_potluck.jpg")


def _comedy_tiers(event: events_models.Event) -> tuple[events_models.TicketTier, events_models.TicketTier]:
    """The two tiers of a club night: regular and student."""
    return (
        seed_tier(event, "Cellar seat", "14.00", total_quantity=55, display_order=0),
        seed_tier(event, "Student seat", "9.00", total_quantity=15, display_order=1),
    )


def seed_comedy() -> None:
    """Lachkeller: a cellar club with a real weekly series and two past nights."""
    key = "comedy"
    owner = seed_owner(key, "Fabian", "Holzer")
    org = seed_organization(
        key,
        name="Lachkeller",
        slug=COMEDY_SLUG,
        owner=owner,
        description=(
            "Stand-up in a vaulted cellar in Margareten. Seventy seats, one microphone and a ceiling that is lower than you think.\n\n"
            "The walls are two hundred years old and have heard better jokes. They are keeping quiet about it."
        ),
        address="Margaretenstraße 71, 1050 Wien",
        tags=("culture",),
    )
    description = (
        "Three comedians, one host and a room close enough to see them sweat. Sets in English, heckling in any language is discouraged in all of them.\n\n"
        "Doors open at 19:15. The front row is not a safe space."
    )
    duration = dt.timedelta(hours=2)
    first_night = weekday_ahead(THURSDAY, weeks=1, hour=20)

    # Occurrences copy the template's tiers and tags, so both must exist before generation. The first rule
    # starts beyond the window, which generates nothing; the real start date follows once the template is ready.
    series = recurrence_service.create_recurring_event_series(
        org,
        recurrence_data={
            "frequency": events_models.RecurrenceRule.Frequency.WEEKLY,
            "weekdays": [THURSDAY],
            "dtstart": first_night + dt.timedelta(weeks=52),
            "timezone": "Europe/Vienna",
        },
        series_name="Donnerstags im Keller",
        series_description="Our weekly stand-up night. Same cellar, same day, mostly new material.",
        auto_publish=True,
        generation_window_weeks=1,
        event_data={
            "name": "Donnerstags im Keller",
            "description": description,
            "start": first_night,
            "end": first_night + duration,
            "address": org.address,
            "city": org.city,
            "visibility": events_models.Event.Visibility.PUBLIC,
            "event_type": events_models.Event.EventType.PUBLIC,
            "requires_ticket": True,
            "max_attendees": 70,
        },
    )
    series.add_tags(key)
    template = t.cast(events_models.Event, series.template_event)
    drop_default_ticket_tier(template)
    _comedy_tiers(template)
    template.add_tags(key)

    # Three weeks give two or three nights, whichever weekday the seed runs.
    series = recurrence_service.update_series_recurrence(
        series, generation_window_weeks=3, recurrence_data={"dtstart": first_night}
    )
    recurrence_service.generate_series_events(series)

    people = guests()
    nights = events_models.Event.objects.filter(event_series=series, is_template=False).order_by("start")
    for night, sold in zip(nights, (people[:9], people[5:10], people[2:5])):
        regular = night.ticket_tiers.get(name="Cellar seat")
        _sell(regular, sold[:-2])
        _sell(night.ticket_tiers.get(name="Student seat"), sold[-2:])

    past = (("open-mic", "Open mic", 1, people[:7]), ("new-material", "New material night", 2, people[4:12]))
    for slug, label, weeks, sold in past:
        event = seed_event(
            key,
            org,
            slug=f"donnerstags-im-keller-{slug}",
            name=f"Donnerstags im Keller: {label}",
            description="Comedians testing jokes on live humans. Some of the jokes survived.",
            start=weekday_back(THURSDAY, weeks=weeks, hour=20),
            duration=duration,
            event_series=series,
            max_attendees=70,
        )
        _sell(_comedy_tiers(event)[0], sold)

    attach_artwork(org, "art_opening.jpg", "summer_festival.jpg")


def seed_venue() -> None:
    """Werk Halle: an industrial hall in Linz with a seated concert, a standing night, a market and two past events."""
    key = "venue"
    owner = seed_owner(key, "Verena", "Mayrhofer")
    org = seed_organization(
        key,
        name="Werk Halle",
        slug=VENUE_SLUG,
        owner=owner,
        description=(
            "A former machine works by the Linz harbour, now an event hall with a crane rail, a concrete floor and excellent acoustics by accident.\n\n"
            "Concerts, club nights and markets. Bring a layer: the building has opinions about heating."
        ),
        address="Industriezeile 89, 4020 Linz",
        city=linz(),
        tags=("music", "culture"),
    )
    house = seed_seated_venue(
        org,
        name="Gießerei",
        zones=(("Front", "#dc2626", "AB"), ("Middle", "#f59e0b", "CDE"), ("Rear", "#7c3aed", "FGH")),
        seats_per_row=12,
        aisles=(6,),
    )
    floor = events_models.Venue.objects.create(
        organization=org, name="Große Halle", city=org.city, address=org.address, capacity=450
    )
    prices = {"Front": "36.00", "Middle": "28.00", "Rear": "19.00"}
    category_prices = {str(house.categories[zone].id): price for zone, price in prices.items()}
    people = guests()

    def hall_event(
        slug: str, name: str, description: str, start: dt.datetime, hours: int, **extra: t.Any
    ) -> events_models.Event:
        return seed_event(
            key,
            org,
            slug=slug,
            name=name,
            description=description,
            start=start,
            duration=dt.timedelta(hours=hours),
            **extra,
        )

    concerts = (
        (
            "quartett-stahlblau",
            "Quartett Stahlblau: Strings under the crane",
            weekday_ahead(SATURDAY, weeks=5, hour=19, minute=30),
            ("A5", "A6", "A7", "B3", "C8", "C9", "E1", "F11", "G4"),
        ),
        (
            "piano-in-the-foundry",
            "Piano in the foundry",
            weekday_back(SATURDAY, weeks=2, hour=19, minute=30),
            ("A4", "B6", "B7", "D2", "D3", "F5", "H10"),
        ),
    )
    for slug, name, start, sold in concerts:
        concert = hall_event(
            slug,
            name,
            "A seated evening in the old foundry, with numbered seats and three price categories.\n\nThe music is chosen for a room with a long echo. Please let the last note finish.",
            start,
            2,
            venue=house.venue,
        )
        tier = seed_tier(
            concert,
            "Reserved seating",
            prices["Middle"],
            venue=house.venue,
            sector=house.sector,
            seat_assignment_mode="user_choice",
            category_prices=category_prices,
        )
        for guest, seat in zip(people, sold):
            seed_ticket(tier, guest, seat=house.seats[seat])

    club = hall_event(
        "nachtschicht",
        "Nachtschicht: Club night",
        "Four local DJs, one very large room and a sound system that was not borrowed from a school.\n\nStanding only. Ages 18 and over.",
        weekday_ahead(FRIDAY, weeks=1, hour=22),
        6,
        venue=floor,
    )
    _sell(seed_tier(club, "Early entry", "12.00", total_quantity=100, display_order=0), people[:5])
    _sell(seed_tier(club, "Regular", "18.00", total_quantity=300, display_order=1), people[5:9])

    markets = (
        ("design-market", "Hafen design market", weekday_ahead(SUNDAY, weeks=3, hour=11), people[2:12]),
        ("flea-market", "Flea market in the hall", weekday_back(SUNDAY, weeks=6, hour=10), people[:8]),
    )
    for slug, name, start, visitors in markets:
        market = hall_event(
            slug,
            name,
            "Sixty tables of prints, ceramics, second-hand finds and at least one box of cables nobody can identify.\n\nEntry is free. Register so that we know how much coffee to make.",
            start,
            6,
            venue=floor,
        )
        _sell(seed_tier(market, "Free entry", total_quantity=400), visitors)

    attach_artwork(
        org, "art_opening.jpg", "seated_concert.jpg", "summer_festival.jpg", "art_opening.jpg", "seated_concert.jpg"
    )


STAGE_PERSONAS: tuple[Persona, ...] = (
    Persona(key="theatre", org_slug=THEATRE_SLUG, seed=seed_theatre),
    Persona(key="conference", org_slug=CONFERENCE_SLUG, seed=seed_conference),
    Persona(key="comedy", org_slug=COMEDY_SLUG, seed=seed_comedy),
    Persona(key="venue", org_slug=VENUE_SLUG, seed=seed_venue),
)
