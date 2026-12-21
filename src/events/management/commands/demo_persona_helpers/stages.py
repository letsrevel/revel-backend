# src/events/management/commands/demo_persona_helpers/stages.py
# ruff: noqa: E501
"""Stage personas: theatre, venue, conference, comedy."""

import datetime as dt

from .base import (
    FRIDAY,
    SATURDAY,
    SUNDAY,
    Persona,
    attach_artwork,
    guests,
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


STAGE_PERSONAS: tuple[Persona, ...] = (Persona(key="theatre", org_slug=THEATRE_SLUG, seed=seed_theatre),)
