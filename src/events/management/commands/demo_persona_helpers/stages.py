# src/events/management/commands/demo_persona_helpers/stages.py
# ruff: noqa: E501
"""Stage personas: theatre, venue, conference, comedy."""

import datetime as dt
import typing as t
from decimal import Decimal

from django.db.models import F

from accounts.models import RevelUser
from events import models as events_models
from events.schema import DiscountCodeCreateSchema
from events.service import discount_code_service, recurrence_service, series_pass_holder_service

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
    seed_staff,
    seed_ticket,
    seed_tier,
    sell,
    session,
    weekday_ahead,
    weekday_back,
)
from .features import annual_members, member_tier, membership_tiers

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


def _seed_pass(
    series: events_models.EventSeries,
    tiers: t.Sequence[events_models.TicketTier],
    *,
    name: str,
    description: str,
    price: str,
    pro_rata_discount: str,
    total_quantity: int,
) -> events_models.SeriesPass:
    """An OFFLINE EUR pass on ``series`` that holds one ticket on each of ``tiers``."""
    series_pass = events_models.SeriesPass.objects.create(
        event_series=series,
        name=name,
        description=description,
        price=Decimal(price),
        pro_rata_discount=Decimal(pro_rata_discount),
        currency="EUR",
        payment_method=events_models.TicketTier.PaymentMethod.OFFLINE,
        total_quantity=total_quantity,
    )
    for tier in tiers:
        events_models.SeriesPassTierLink.objects.create(series_pass=series_pass, event=tier.event, tier=tier)
    return series_pass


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
            session("Registration and coffee", 0, 60, "Foyer"),
            session("Your first pull request, without the panic", 60, 180, "Room Ada", "With Nadia Feretti."),
            session("Packaging that other people can install", 60, 180, "Room Grace", "With Oskar Lindqvist."),
            session("Lunch", 240, 60, "Foyer"),
            session("Profiling before guessing", 300, 180, "Room Ada", "With Priya Raman."),
            session("Writing documentation people finish reading", 300, 180, "Room Grace", "With Benedikt Auer."),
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
            session("Doors and coffee", 0, 60, "Foyer"),
            session("Keynote: the maintainer is a person", 60, 60, "Main Hall", "With Dr. Ilse Varga."),
            session("Reproducible builds in a small team", 135, 45, "Main Hall", "With Tarek Mansour."),
            session("Accessibility is not a plugin", 135, 45, "Room Ada", "With Johanna Kirchner."),
            session("Who pays for the boring parts?", 300, 45, "Main Hall", "With Lucia Benetti."),
            session("Threat modelling for volunteers", 360, 45, "Room Ada", "With Kwame Asante."),
            session("Lightning talks", 450, 60, "Main Hall", "Five minutes each. The gong is real."),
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
            session("Pitch your session", 0, 45, "Main Hall", "Hosted by Marek Sobotka."),
            session("Contribution sprints", 60, 180, "Room Ada", "Maintainers bring issues, you bring curiosity."),
            session("Open tables", 60, 180, "Room Grace"),
            session("Running a project without burning out", 300, 90, "Main Hall", "Circle with Theresa Moser."),
            session("Show and tell, then tidy up", 420, 60, "Main Hall"),
        ],
    )
    days = (workshops, talks, community)

    series_pass = _seed_pass(
        series,
        [tiers["Regular"] for tiers in days],
        name="All three days",
        description="A regular ticket for the workshop day, the conference day and community day, for less than the three separately.",
        price="135.00",
        pro_rata_discount="40.00",
        total_quantity=80,
    )
    people = guests()
    _hold_passes(series_pass, people[:3])
    sell(workshops["Early bird"], people[3:6])
    sell(talks["Early bird"], people[3:9])
    sell(talks["Student"], people[9:11])
    sell(community["Regular"], people[6:10])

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
    sell(seed_tier(last_edition, "Regular", "65.00", total_quantity=150), people[:8])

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
        sell(regular, sold[:-2])
        sell(night.ticket_tiers.get(name="Student seat"), sold[-2:])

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
        sell(_comedy_tiers(event)[0], sold)

    attach_artwork(org, "art_opening.jpg", "summer_festival.jpg")


def _seed_nachtschicht(
    org: events_models.Organization,
    floor: events_models.Venue,
    member: events_models.MembershipTier,
    people: t.Sequence[RevelUser],
) -> None:
    """Three club nights in one series, with a member price, a pass for all three and a discount code."""
    series = seed_series(
        "venue",
        org,
        name="Nachtschicht",
        slug="nachtschicht",
        description="Our club night, every four weeks on a Friday. One hall, local DJs and a crane that has seen worse.",
        tags=("music",),
    )
    ending = "Standing only. Ages 18 and over.\n\nComing for the first time? The code **HAFEN20** takes 20 % off any ticket of this series."
    nights = (
        (
            "nachtschicht",
            "Nachtschicht: Club night",
            "Four local DJs, one very large room and a sound system that was not borrowed from a school.",
            1,
        ),
        (
            "nachtschicht-maschinenraum",
            "Nachtschicht: Maschinenraum",
            "House and techno from ten at night until four, when the machines here used to think about starting. Two DJs, long sets, no requests.",
            5,
        ),
        (
            "nachtschicht-letzte-schicht",
            "Nachtschicht: Letzte Schicht",
            "The last night before the hall closes for repairs. The roof has been patient long enough, and on Monday the people with ladders arrive.",
            9,
        ),
    )
    events: list[events_models.Event] = []
    tiers: list[tuple[events_models.TicketTier, events_models.TicketTier, events_models.TicketTier]] = []
    for slug, name, description, weeks in nights:
        event = seed_event(
            "venue",
            org,
            slug=slug,
            name=name,
            description=f"{description}\n\n{ending}",
            start=weekday_ahead(FRIDAY, weeks=weeks, hour=22),
            duration=dt.timedelta(hours=6),
            venue=floor,
            event_series=series,
            tags=("music",),
        )
        events.append(event)
        tiers.append(
            (
                seed_tier(event, "Early entry", "12.00", total_quantity=100, display_order=0),
                seed_tier(event, "Regular", "18.00", total_quantity=300, display_order=1),
                member_tier(event, "Hallenfreunde", "10.00", [member], total_quantity=50, display_order=2),
            )
        )

    (early1, regular1, friends1), (early2, _, friends2), (early3, _, _) = tiers
    sell(friends1, people[:3])
    sell(early1, people[3:6])
    sell(regular1, people[6:9])
    sell(friends2, people[:2])
    sell(early2, people[4:7])
    sell(early3, people[5:7])

    series_pass = _seed_pass(
        series,
        [regular for _, regular, _ in tiers],
        name="All three nights",
        description="A regular ticket for each of the three nights, for less than the three separately. The crane stays on for all of them.",
        price="45.00",
        pro_rata_discount="15.00",
        total_quantity=60,
    )
    _hold_passes(series_pass, people[9:11])

    discount_code_service.create_discount_code(
        org,
        DiscountCodeCreateSchema(
            code="HAFEN20",
            discount_type=events_models.DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("20"),
            min_purchase_amount=Decimal("0"),
            series_ids=[series.id],
            valid_until=events[-1].end,
            max_uses=50,
            max_uses_per_user=2,
        ),
    )


def _seed_sold_out_night(org: events_models.Organization, people: t.Sequence[RevelUser]) -> None:
    """A small listening session with every place sold and a waitlist."""
    room = events_models.Venue.objects.create(
        organization=org, name="Kesselraum", city=org.city, address=org.address, capacity=16
    )
    session_event = seed_event(
        "venue",
        org,
        slug="kesselraum-session",
        name="Kesselraum: Listening session",
        description=(
            "Sixteen chairs in the old boiler room, one turntable and one record played from start to end.\n\n"
            "Sold out. Join the waitlist: when a place is free, the next person gets 24 hours to take it."
        ),
        start=weekday_ahead(THURSDAY, weeks=2, hour=20),
        duration=dt.timedelta(hours=3),
        venue=room,
        max_attendees=16,
        max_tickets_per_user=2,
        waitlist_open=True,
        waitlist_time_window=dt.timedelta(hours=24),
    )
    chair = seed_tier(session_event, "Chair", "15.00", total_quantity=16)
    for holder in people[:8]:
        seed_ticket(chair, holder)
        seed_ticket(chair, holder, guest_name=f"Guest of {holder.get_display_name()}")
    for waiting in people[8:12]:
        events_models.EventWaitList.objects.create(event=session_event, user=waiting)


def seed_venue() -> None:
    """Werk Halle: an industrial hall in Linz.

    Seated concerts with accessible seats, a club night series (member price, series pass, discount code),
    a sold-out session with a waitlist, two markets, a membership and a staff account.
    """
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
        accessible=("A1", "A2", "A11", "A12"),
    )
    floor = events_models.Venue.objects.create(
        organization=org, name="Große Halle", city=org.city, address=org.address, capacity=450
    )
    prices = {"Front": "36.00", "Middle": "28.00", "Rear": "19.00"}
    category_prices = {str(house.categories[zone].id): price for zone, price in prices.items()}
    people = guests()
    (member,) = membership_tiers(
        org,
        (
            "Hallenfreunde",
            "Friends of the hall: a reduced price on every Nachtschicht and an invitation to the summer clean-up, which is more fun than it sounds.",
        ),
    )
    annual_members(member, "48", people[:4])
    seed_staff(
        key,
        org,
        "Paul",
        "Wimmer",
        events_models.PermissionMap(
            create_event=True, create_event_series=True, edit_event_series=True, manage_subscriptions=False
        ),
    )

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
            weekday_ahead(SATURDAY, weeks=6, hour=19, minute=30),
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

    _seed_nachtschicht(org, floor, member, people)
    _seed_sold_out_night(org, people)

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
        sell(seed_tier(market, "Free entry", total_quantity=400), visitors)

    attach_artwork(
        org,
        "art_opening.jpg",
        "seated_concert.jpg",
        "summer_festival.jpg",
        "sold_out_workshop.jpg",
        "art_opening.jpg",
        "networking_event.jpg",
        "seated_concert.jpg",
        "tech_workshop.jpg",
    )


STAGE_PERSONAS: tuple[Persona, ...] = (
    Persona(key="theatre", org_slug=THEATRE_SLUG, seed=seed_theatre),
    Persona(key="conference", org_slug=CONFERENCE_SLUG, seed=seed_conference),
    Persona(key="comedy", org_slug=COMEDY_SLUG, seed=seed_comedy),
    Persona(key="venue", org_slug=VENUE_SLUG, seed=seed_venue),
)
