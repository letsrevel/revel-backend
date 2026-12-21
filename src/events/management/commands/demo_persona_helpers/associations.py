# src/events/management/commands/demo_persona_helpers/associations.py
# ruff: noqa: E501
"""Association personas: larp, verein. Both live from paid memberships."""

import datetime as dt
import typing as t
from decimal import Decimal

from django.utils import timezone

from accounts.models import RevelUser
from events import models as events_models

from ..demo_video_helpers.base import (
    DEFAULT_MEMBERSHIP_TIER_NAME,
    EvaluationStatus,
    upsert_membership,
)
from .base import (
    FRIDAY,
    SATURDAY,
    SUNDAY,
    THURSDAY,
    TUESDAY,
    Persona,
    apply,
    attach_artwork,
    guests,
    seed_event,
    seed_form,
    seed_organization,
    seed_owner,
    seed_rsvps,
    seed_tier,
    sell,
    session,
    weekday_ahead,
    weekday_back,
)

LARP_SLUG = "nebelreich-larp"
VEREIN_SLUG = "kulturverein-ottakring"

#: Deliberately fake: the ``00`` check digits make this IBAN invalid.
MEMBERSHIP_PAYMENT_INSTRUCTIONS = "Please pay your yearly fee by bank transfer to **AT00 0000 0000 0000 0000** (demo account, not real) and use your name as the reference."


def _membership_tiers(
    organization: events_models.Organization, *tiers: tuple[str, str]
) -> list[events_models.MembershipTier]:
    """Replace the unused default membership tier with ``(name, description)`` tiers."""
    organization.tiers.filter(name=DEFAULT_MEMBERSHIP_TIER_NAME).delete()
    return [
        events_models.MembershipTier.objects.create(
            organization=organization, name=name, description=description, display_order=order
        )
        for order, (name, description) in enumerate(tiers)
    ]


def _annual_members(tier: events_models.MembershipTier, price: str, users: t.Sequence[RevelUser]) -> None:
    """An OFFLINE yearly plan on ``tier``, with a paid, ACTIVE subscription for each user.

    Writes rows directly: the subscription services send mandatory payment emails.
    """
    plan = events_models.MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Annual",
        price=Decimal(price),
        currency="EUR",
        period_unit=events_models.MembershipSubscriptionPlan.PeriodUnit.YEAR,
        payment_method=events_models.MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
        payment_instructions=MEMBERSHIP_PAYMENT_INSTRUCTIONS,
    )
    organization = tier.organization
    for index, user in enumerate(users):
        upsert_membership(organization, user, tier)
        start = timezone.now() - dt.timedelta(days=30 + 17 * index)
        end = start + dt.timedelta(days=365)
        subscription = events_models.MembershipSubscription.objects.create(
            user=user,
            plan=plan,
            organization=organization,
            status=events_models.MembershipSubscription.SubscriptionStatus.ACTIVE,
            current_period_start=start,
            current_period_end=end,
        )
        events_models.MembershipPayment.objects.create(
            subscription=subscription,
            amount=plan.price,
            currency=plan.currency,
            status=events_models.MembershipPayment.PaymentStatus.SUCCEEDED,
            period_start=start,
            period_end=end,
            occurred_at=start,
            recorded_by=organization.owner,
        )


def _member_tier(
    event: events_models.Event,
    name: str,
    price: str,
    membership_tiers: t.Sequence[events_models.MembershipTier],
    **extra: t.Any,
) -> events_models.TicketTier:
    """A ticket tier that only members of ``membership_tiers`` can buy."""
    tier = seed_tier(event, name, price, purchasable_by=events_models.TicketTier.PurchasableBy.MEMBERS, **extra)
    tier.restricted_to_membership_tiers.set(membership_tiers)
    return tier


def seed_larp() -> None:
    """Nebelreich LARP e.V.: a paying membership, a weekend game behind a sign-up form, a tavern, a training."""
    key = "larp"
    owner = seed_owner(key, "Florian", "Brandl")
    org = seed_organization(
        key,
        name="Nebelreich LARP e.V.",
        slug=LARP_SLUG,
        owner=owner,
        description=(
            "We are a live action role-playing association from Vienna. We build a misty border country, fill it with people who want things, and see what happens.\n\n"
            "Beginners are welcome. We lend costumes and foam weapons, and somebody will walk you through the rules before the game starts."
        ),
        address="Hernalser Hauptstraße 152, 1170 Wien",
        tags=("larp", "games"),
    )
    people = guests()
    (member_tier,) = _membership_tiers(
        org,
        (
            "Vereinsmitglied",
            "Full member: reduced game fees, a vote at the general meeting and first pick of characters.",
        ),
    )
    members = people[:5]
    _annual_members(member_tier, "36", members)

    tavern = seed_event(
        key,
        org,
        slug="tavern-evening",
        name="Zum Schiefen Raben: Tavern Evening",
        description=(
            "An easy evening in character or out of it. Bring a mug, a half-finished costume or a question about the next game.\n\n"
            "The sewing table is open all night and someone will help with belts and hoods."
        ),
        start=weekday_ahead(THURSDAY, weeks=1, hour=19),
        duration=dt.timedelta(hours=4),
        requires_ticket=False,
        max_attendees=30,
        tags=("social",),
    )
    seed_rsvps(tavern, people[:6])

    training = seed_event(
        key,
        org,
        slug="combat-training",
        name="Waffenübung: Safe Combat Training",
        description=(
            "Foam weapon basics in the park: distance, control and how to lose a fight well. Nothing to read beforehand, just wear comfortable shoes.\n\n"
            "We check every weapon before it is used."
        ),
        start=weekday_ahead(SUNDAY, weeks=3, hour=14),
        duration=dt.timedelta(hours=3),
        requires_ticket=False,
        max_attendees=20,
        tags=("training",),
    )
    seed_rsvps(training, people[2:9])

    game = seed_event(
        key,
        org,
        slug="the-salt-crown",
        name="Die Salzkrone: A Weekend in the Nebelreich",
        description=(
            "Friday evening to Sunday afternoon. The old queen is gone, the salt crown is missing and three factions each believe they should keep it safe.\n\n"
            "Sleeping is in shared cabins. Meals are included in every ticket and are vegetarian, with a vegan option.\n\n"
            "Please fill in the sign-up form first. We confirm your place after we read it."
        ),
        address="Waldwiese am Stadtrand, 3400 Klosterneuburg",
        start=weekday_ahead(FRIDAY, weeks=7, hour=17),
        duration=dt.timedelta(hours=45),
        max_attendees=60,
        schedule=[
            session("Arrival and check-in", 0, 120, "Gate house"),
            session("Safety briefing and rules walkthrough", 120, 60, "Main hall", required=True),
            session("Game opens: the council of the three houses", 240, 240, "Main hall"),
            session("Breakfast", 960, 60, "Kitchen"),
            session("Expeditions into the fog", 1050, 360, "Forest trail"),
            session("Feast and the night market", 1560, 240, "Main hall"),
            session("Final act", 2460, 120, "Lake meadow"),
            session("Debrief and clean-up", 2580, 120, "Main hall", required=True),
        ],
        tags=("larp", "weekend"),
    )
    player = seed_tier(game, "Player", "95", total_quantity=36, display_order=0)
    crew = seed_tier(game, "NPC Crew", "35", total_quantity=14, display_order=1)
    member = _member_tier(game, "Member Price", "75", [member_tier], total_quantity=10, display_order=2)

    form = seed_form(
        org,
        name="Die Salzkrone: Sign-up",
        description="Tell us how you want to play and what we need to know to keep you safe. We reply within a week.",
        events=[game],
        section="Your character and your safety",
        choices=(
            (
                "Which faction do you want to join?",
                ["House of the Heron", "The Salt Guild", "Wardens of the Fog", "NPC crew: put me where I am needed"],
            ),
            (
                "How much LARP experience do you have?",
                ["This is my first game", "A few one-day games", "Several weekends or more"],
            ),
        ),
        texts=(
            "Is there anything we should know for your safety (allergies, injuries, medication you carry)? Write 'nothing' if there is nothing.",
            "What kind of scenes are you hoping for, and is there anything you would rather avoid?",
        ),
    )
    applications: tuple[tuple[int, tuple[int, int], str, str, str], ...] = (
        (
            0,
            (0, 2),
            "Hazelnut allergy, I carry my own emergency pen.",
            "Politics and long bargaining. No jump scares at night, please.",
            EvaluationStatus.APPROVED,
        ),
        (1, (1, 1), "Nothing.", "Trade, forged seals and a good rumour.", EvaluationStatus.APPROVED),
        (
            2,
            (2, 2),
            "A weak left knee, so I will not run downhill.",
            "Patrols and campfire stories.",
            EvaluationStatus.APPROVED,
        ),
        (3, (3, 2), "Nothing.", "I love playing monsters and messengers.", EvaluationStatus.APPROVED),
        (
            5,
            (0, 0),
            "Mild asthma, inhaler in my belt pouch.",
            "Court intrigue, but gently. I am new to this.",
            EvaluationStatus.APPROVED,
        ),
        (6, (3, 0), "Nothing.", "I want to see how a game works from behind the curtain.", EvaluationStatus.APPROVED),
        (
            7,
            (1, 0),
            "Lactose intolerant.",
            "A small secret to keep and someone to share it with.",
            EvaluationStatus.PENDING_REVIEW,
        ),
        (8, (2, 1), "Nothing.", "Exploring the forest. I would skip combat.", EvaluationStatus.PENDING_REVIEW),
        (
            9,
            (0, 1),
            "Nothing.",
            "I only want to come on Saturday and skip the safety briefing.",
            EvaluationStatus.REJECTED,
        ),
    )
    for days_ago, (index, picks, safety, wishes, verdict) in enumerate(applications, 1):
        apply(
            form,
            game,
            people[index],
            picks=picks,
            answers=(safety, wishes),
            verdict=verdict,
            days_ago=days_ago,
            comments="The briefing is required for everyone, so we cannot offer a partial place this time."
            if verdict == EvaluationStatus.REJECTED
            else "",
        )
    sell(member, people[:3])
    sell(crew, (people[3], people[6]))
    sell(player, (people[5],))

    past = seed_event(
        key,
        org,
        slug="ferry-at-dusk",
        name="Die Fähre: A One-day Game",
        description="Twelve travellers, one ferry and a ferryman who would not take coins. Thank you for a wonderful day, and for carrying the boat back.",
        start=weekday_back(SATURDAY, weeks=5, hour=11),
        duration=dt.timedelta(hours=9),
        tags=("larp",),
    )
    sell(seed_tier(past, "Player", "30", total_quantity=24), people[:9])

    workshop = seed_event(
        key,
        org,
        slug="costume-workshop",
        name="Nähstube: Costume Workshop",
        description="We made hoods, pouches and one very ambitious cloak. Fabric offcuts went into the lending box.",
        start=weekday_back(SUNDAY, weeks=10, hour=13),
        duration=dt.timedelta(hours=5),
        requires_ticket=False,
        tags=("craft",),
    )
    seed_rsvps(workshop, people[1:8])

    attach_artwork(
        org,
        "wellness_retreat.jpg",
        "tech_workshop.jpg",
        "wine_tasting.jpg",
        "networking_event.jpg",
        "wellness_retreat.jpg",
    )


def seed_verein() -> None:
    """Kulturverein Ottakring: three paid membership tiers, a members' assembly, a concert with a member price."""
    key = "verein"
    owner = seed_owner(key, "Gerhard", "Winkler")
    org = seed_organization(
        key,
        name="Kulturverein Ottakring",
        slug=VEREIN_SLUG,
        owner=owner,
        description=(
            "A neighbourhood cultural association in Vienna's 16th district. We put on readings, small concerts and exhibitions by people who live around the corner.\n\n"
            "Members keep the lights on and decide what comes next. Guests are always welcome."
        ),
        address="Ottakringer Straße 112, 1160 Wien",
        tags=("culture", "neighbourhood"),
    )
    people = guests()
    regular, supporting, youth = _membership_tiers(
        org,
        ("Ordentliches Mitglied", "Full member with a vote at the general assembly and reduced prices."),
        ("Fördermitglied", "Supporting member: a higher fee that funds the free formats."),
        ("Jugend", "For members up to 26, at a small fee."),
    )
    _annual_members(regular, "40", people[:4])
    _annual_members(supporting, "120", people[4:6])
    _annual_members(youth, "15", people[6:8])

    assembly = seed_event(
        key,
        org,
        slug="general-assembly",
        name="Generalversammlung",
        description=(
            "Our yearly members' meeting: annual report, accounts, election of the board and your ideas for the programme.\n\n"
            "Members only. Please send motions to the board a week before."
        ),
        start=weekday_ahead(TUESDAY, weeks=3, hour=18, minute=30),
        duration=dt.timedelta(hours=2, minutes=30),
        event_type=events_models.Event.EventType.MEMBERS_ONLY,
        requires_ticket=False,
        max_attendees=60,
        schedule=[
            session("Welcome and agenda", 0, 15, "Saal"),
            session("Annual report and accounts", 15, 45, "Saal"),
            session("Election of the board", 60, 30, "Saal", required=True),
            session("Ideas for the programme, with snacks", 90, 60, "Foyer"),
        ],
        tags=("members",),
    )
    seed_rsvps(assembly, people[:7])

    concert = seed_event(
        key,
        org,
        slug="chamber-concert",
        name="Hinterhofkonzert: Piano and Strings",
        description=(
            "A short programme of chamber music by young musicians from the neighbourhood, followed by a glass of something in the courtyard.\n\n"
            "Doors open half an hour before. The room is step-free."
        ),
        start=weekday_ahead(FRIDAY, weeks=5, hour=19, minute=30),
        duration=dt.timedelta(hours=2, minutes=30),
        max_attendees=90,
        tags=("music",),
    )
    public = seed_tier(concert, "Regular", "18", total_quantity=60, display_order=0)
    reduced = _member_tier(
        concert, "Member Price", "12", [regular, supporting, youth], total_quantity=30, display_order=1
    )
    sell(reduced, (people[0], people[1], people[4], people[6]))
    sell(public, (people[8], people[9], people[10]))

    reading = seed_event(
        key,
        org,
        slug="neighbourhood-reading",
        name="Grätzllesung: Voices from the District",
        description="Five neighbours read their own short stories. Thank you for filling every chair.",
        start=weekday_back(THURSDAY, weeks=3, hour=19),
        duration=dt.timedelta(hours=2),
        requires_ticket=False,
        max_attendees=50,
        tags=("literature",),
    )
    seed_rsvps(reading, people[:10])

    exhibition = seed_event(
        key,
        org,
        slug="courtyard-exhibition",
        name="Hofausstellung: Opening Night",
        description="Photographs and prints from members' kitchens, balconies and stairwells. The opening ran long, which we take as a compliment.",
        start=weekday_back(SATURDAY, weeks=9, hour=17),
        duration=dt.timedelta(hours=4),
        tags=("arts",),
    )
    sell(seed_tier(exhibition, "Free Entry"), people[1:9])

    attach_artwork(
        org, "seated_concert.jpg", "art_opening.jpg", "wine_tasting.jpg", "networking_event.jpg", "seated_concert.jpg"
    )


ASSOCIATION_PERSONAS: tuple[Persona, ...] = (
    Persona(key="larp", org_slug=LARP_SLUG, seed=seed_larp),
    Persona(key="verein", org_slug=VEREIN_SLUG, seed=seed_verein),
)
