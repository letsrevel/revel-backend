# src/events/management/commands/demo_persona_helpers/community.py
# ruff: noqa: E501
"""Community personas: larp, tantra, sexpositive, queer, verein."""

import datetime as dt

from events import models as events_models

from ..demo_video_helpers.base import upsert_membership, upsert_potluck_item, upsert_rsvp
from .base import (
    FRIDAY,
    SATURDAY,
    SUNDAY,
    THURSDAY,
    Persona,
    attach_artwork,
    guests,
    seed_event,
    seed_organization,
    seed_owner,
    seed_ticket,
    seed_tier,
    weekday_ahead,
    weekday_back,
)

QUEER_SLUG = "kollektiv-regenbogen"


def seed_queer() -> None:
    """Kollektiv Regenbogen: a free community evening, a potluck, a ticketed party and two past events."""
    key = "queer"
    owner = seed_owner(key, "Toni", "Aigner")
    org = seed_organization(
        key,
        name="Kollektiv Regenbogen",
        slug=QUEER_SLUG,
        owner=owner,
        description=(
            "We are a queer collective in Vienna, run by volunteers since 2019. We host quiet evenings, shared dinners and loud parties, so that everyone finds a room that fits.\n\n"
            "New here? Come alone, come as you are. Someone at the door will say hello and show you around."
        ),
        address="Gumpendorfer Straße 71, 1060 Wien",
        tags=("community", "lgbtq"),
    )
    people = guests()
    for guest in people[:6]:
        upsert_membership(org, guest)

    evening = seed_event(
        key,
        org,
        slug="community-evening",
        name="Offener Abend: Community Evening",
        description=(
            "Tea, board games and a sofa corner. No programme and no pressure: drop in any time between seven and eleven.\n\n"
            "The first half hour is reserved for newcomers, with a host who introduces people to each other. Step-free entrance, gender-neutral toilets."
        ),
        start=weekday_ahead(THURSDAY, weeks=1, hour=19),
        duration=dt.timedelta(hours=4),
        requires_ticket=False,
        tags=("community",),
    )
    for guest in people[:7]:
        upsert_rsvp(evening, guest)
    upsert_rsvp(evening, people[7], events_models.EventRSVP.RsvpStatus.MAYBE)

    potluck = seed_event(
        key,
        org,
        slug="sunday-potluck",
        name="Sonntagstafel: Sunday Potluck",
        description=(
            "One long table, many dishes. Bring something you like to cook (or buy) and put it on the list, so we do not end up with nine bowls of hummus.\n\n"
            "Everything on the table should be vegan. Please label nuts and gluten."
        ),
        start=weekday_ahead(SUNDAY, weeks=2, hour=13),
        duration=dt.timedelta(hours=4),
        requires_ticket=False,
        potluck_open=True,
        tags=("food",),
    )
    for guest in people[2:10]:
        upsert_rsvp(potluck, guest)
    items = events_models.PotluckItem.ItemTypes
    for name, item_type, quantity, note, assignee in (
        ("Lentil and pumpkin stew", items.MAIN_COURSE, "one big pot", "Mild, chilli on the side.", people[2]),
        ("Sourdough bread", items.SIDE_DISH, "2 loaves", "Baked on Saturday night.", people[3]),
        ("Apple strudel", items.DESSERT, "2 trays", "Vegan pastry, contains walnuts.", people[4]),
        ("Elderflower lemonade", items.DRINK, "5 litres", "Home-made, no alcohol.", people[5]),
        ("Green salad", items.SIDE_DISH, "for 10", "Dressing in a separate jar, please.", None),
        ("Plates and cutlery", items.SUPPLIES, "for 25", "Reusable if you can carry it.", None),
        ("Oat milk and coffee", items.DRINK, "2 litres", "For after dessert.", None),
    ):
        upsert_potluck_item(potluck, name=name, item_type=item_type, quantity=quantity, note=note, assignee=assignee)

    party = seed_event(
        key,
        org,
        slug="regenbogen-ball",
        name="Regenbogenball",
        description=(
            "Our big night: two floors, local DJs and a drag show at midnight. Dress up as much or as little as you want.\n\n"
            "An awareness team in purple armbands is there all night. Photos only with consent, and never on the dance floor."
        ),
        start=weekday_ahead(SATURDAY, weeks=4, hour=21),
        duration=dt.timedelta(hours=7),
        tags=("party", "music"),
    )
    early = seed_tier(party, "Early Bird", "14", total_quantity=60, display_order=0)
    regular = seed_tier(party, "Regular", "20", total_quantity=200, display_order=1)
    for guest in people[:5]:
        seed_ticket(early, guest)
    for guest in people[5:9]:
        seed_ticket(regular, guest)

    museum = seed_event(
        key,
        org,
        slug="museum-afternoon",
        name="Museumsnachmittag: Gallery Afternoon",
        description="A guided walk through the collection, with a focus on the queer stories the labels leave out, and cake afterwards. Thank you to everyone who came.",
        address="Museumsplatz 1, 1070 Wien",
        start=weekday_back(SATURDAY, weeks=3, hour=14),
        duration=dt.timedelta(hours=5),
        tags=("arts",),
    )
    free = seed_tier(museum, "Free spot")
    for guest in people[3:12]:
        seed_ticket(free, guest)

    second_past = seed_event(
        key,
        org,
        slug="film-night",
        name="Filmabend: Shorts Night",
        description="Six short films by queer directors from Austria and beyond, followed by a long talk on the sofas.",
        start=weekday_back(FRIDAY, weeks=6, hour=19, minute=30),
        duration=dt.timedelta(hours=3),
        requires_ticket=False,
        tags=("film",),
    )
    for guest in people[:8]:
        upsert_rsvp(second_past, guest)

    attach_artwork(org, "summer_festival.jpg", "spring_potluck.jpg", "networking_event.jpg", "art_opening.jpg")


COMMUNITY_PERSONAS: tuple[Persona, ...] = (Persona(key="queer", org_slug=QUEER_SLUG, seed=seed_queer),)
