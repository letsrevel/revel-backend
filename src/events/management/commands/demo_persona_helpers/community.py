# src/events/management/commands/demo_persona_helpers/community.py
# ruff: noqa: E501
"""Community personas: tantra, sexpositive, queer."""

import datetime as dt

from django.utils import timezone

from events import models as events_models
from events.schema import InvitationBaseSchema
from events.service import blacklist_service
from events.service.tokens import create_event_token
from questionnaires.schema import FileUploadQuestionCreateSchema
from questionnaires.service import QuestionnaireService

from ..demo_video_helpers.base import (
    EvaluationStatus,
    upsert_membership,
    upsert_potluck_item,
    upsert_rsvp,
)
from .base import (
    FRIDAY,
    SATURDAY,
    SUNDAY,
    THURSDAY,
    TUESDAY,
    WEDNESDAY,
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
    weekday_ahead,
    weekday_back,
)
from .features import announce, open_poll, request_membership

TANTRA_SLUG = "stiller-lotus"
SEXPOSITIVE_SLUG = "velvet-circle"
QUEER_SLUG = "kollektiv-regenbogen"


def seed_tantra() -> None:
    """Stiller Lotus: screened, small workshops with a code of conduct and one past evening."""
    key = "tantra"
    owner = seed_owner(key, "Clara", "Leitner")
    org = seed_organization(
        key,
        name="Stiller Lotus",
        slug=TANTRA_SLUG,
        owner=owner,
        description=(
            "A small tantra studio in Vienna for slow attention, breath and honest communication. Groups stay small so that nobody disappears in the room.\n\n"
            "Clothes stay on in our open formats. You choose what you take part in, and you can step out at any moment without explaining why."
        ),
        address="Neubaugasse 38, 1070 Wien",
        tags=("tantra", "mindfulness"),
    )
    people = guests()

    breath = seed_event(
        key,
        org,
        slug="breath-and-presence",
        name="Atemraum: Breath and Presence",
        description=(
            "An unhurried evening of guided breathing, gentle movement and partner listening exercises. Every exercise can be done alone.\n\n"
            "Wear soft, comfortable clothes. Tea afterwards."
        ),
        start=weekday_ahead(WEDNESDAY, weeks=2, hour=18, minute=30),
        duration=dt.timedelta(hours=3),
        max_attendees=12,
        tags=("workshop",),
    )
    boundaries = seed_event(
        key,
        org,
        slug="boundaries-workshop",
        name="Ja, Nein, Vielleicht: A Workshop on Boundaries",
        description=(
            "We practise asking, answering and changing your mind. A no is received with thanks, and nobody has to justify it.\n\n"
            "Come alone or with someone. You can stay together or work with others."
        ),
        start=weekday_ahead(SATURDAY, weeks=4, hour=14),
        duration=dt.timedelta(hours=4),
        max_attendees=14,
        tags=("workshop", "consent"),
    )
    day = seed_event(
        key,
        org,
        slug="slow-sunday",
        name="Langsamer Sonntag: A Slow Day",
        description="A full day with long pauses: meditation, mindful touch of hands and shoulders for those who wish, and a shared lunch. There is always a place to sit and watch.",
        start=weekday_ahead(SUNDAY, weeks=7, hour=11),
        duration=dt.timedelta(hours=7),
        max_attendees=10,
        tags=("workshop",),
    )

    form = seed_form(
        org,
        name="Stiller Lotus: Before Your First Visit",
        description="A short screening, read only by our two facilitators. We approve each person by hand before a place can be booked.",
        events=[breath, boundaries, day],
        section="About you",
        choices=(
            (
                "Have you read our code of conduct (ask first, a no is final, phones away, confidentiality), and do you agree to it?",
                ["Yes, I agree", "I am not sure yet"],
            ),
            (
                "Have you joined a guided group like this before?",
                ["No, this is new for me", "Once or twice", "Regularly"],
            ),
        ),
        texts=(
            "What brings you here, and what are you hoping for?",
            "Is there anything that helps you feel safe in a group, or anything we should be careful with?",
        ),
    )
    applications: tuple[tuple[int, tuple[int, int], str, str, str], ...] = (
        (
            0,
            (0, 2),
            "I want a quiet place to practise paying attention.",
            "A clear start and end time.",
            EvaluationStatus.APPROVED,
        ),
        (
            4,
            (0, 0),
            "I find it hard to say no, and I would like to practise.",
            "Please let me watch first.",
            EvaluationStatus.APPROVED,
        ),
        (
            5,
            (0, 1),
            "A friend spoke warmly about your evenings.",
            "I prefer to choose my own partner.",
            EvaluationStatus.APPROVED,
        ),
        (8, (0, 1), "Slowing down after busy weeks.", "Soft light and no surprises.", EvaluationStatus.APPROVED),
        (
            9,
            (0, 0),
            "Curiosity, and a wish to be less in my head.",
            "Knowing I can leave quietly.",
            EvaluationStatus.APPROVED,
        ),
        (
            2,
            (0, 0),
            "I would like to try something new with my partner.",
            "We would like to stay together.",
            EvaluationStatus.PENDING_REVIEW,
        ),
        (10, (0, 1), "Breath work and a calmer evening.", "Nothing in particular.", EvaluationStatus.PENDING_REVIEW),
        (11, (1, 0), "Mostly I want to meet people to date.", "Not sure.", EvaluationStatus.REJECTED),
    )
    for days_ago, (index, picks, hopes, care, verdict) in enumerate(applications, 1):
        apply(
            form,
            breath,
            people[index],
            picks=picks,
            answers=(hopes, care),
            verdict=verdict,
            days_ago=days_ago,
            comments="Thank you for being open. Our evenings are not a dating space, so this would not be the right fit."
            if verdict == EvaluationStatus.REJECTED
            else "",
        )
    sell(seed_tier(breath, "Place", "35", total_quantity=12), (people[0], people[4], people[5], people[8]))
    sell(seed_tier(boundaries, "Place", "55", total_quantity=14), (people[0], people[4], people[9]))
    sell(seed_tier(day, "Full Day", "110", total_quantity=10), (people[5], people[8]))

    past = seed_event(
        key,
        org,
        slug="open-circle",
        name="Offener Kreis: Open Circle",
        description="An evening of introductions, tea and questions about how we work. Thank you for listening to each other so carefully.",
        start=weekday_back(FRIDAY, weeks=4, hour=19),
        duration=dt.timedelta(hours=2, minutes=30),
        max_attendees=16,
        tags=("community",),
    )
    sell(
        seed_tier(past, "Place", "10", total_quantity=16),
        (people[0], people[1], people[3], people[4], people[5], people[7], people[8]),
    )

    attach_artwork(org, "wellness_retreat.jpg", "art_opening.jpg", "sold_out_workshop.jpg", "wellness_retreat.jpg")


def seed_sexpositive() -> None:
    """Velvet Circle: a screened play party at a hidden address, open evenings, a consent workshop.

    Also a friends' invitation link, a blacklist entry and an optional file question on the party form.
    """
    key = "sexpositive"
    owner = seed_owner(key, "Nico", "Berger")
    org = seed_organization(
        key,
        name="Velvet Circle",
        slug=SEXPOSITIVE_SLUG,
        owner=owner,
        description=(
            "A sex-positive community in Vienna for curious adults of every gender and orientation. We care about consent, discretion and a room where people look out for each other.\n\n"
            "Nobody is expected to do anything. Talking, dancing and watching the candles are complete evenings."
        ),
        address="1070 Wien",
        tags=("sex-positive", "community"),
    )
    people = guests()

    newcomers = seed_event(
        key,
        org,
        slug="newcomers-evening",
        name="Erster Abend: Newcomers' Evening",
        description=(
            "Meet the hosts over drinks, hear how our nights work and ask anything. No sign-up form and no dress code.\n\n"
            "Come alone if you like. Many people do."
        ),
        address="Lerchenfelder Straße 90, 1080 Wien",
        start=weekday_ahead(TUESDAY, weeks=1, hour=19),
        duration=dt.timedelta(hours=3),
        requires_ticket=False,
        max_attendees=30,
        tags=("social",),
    )
    seed_rsvps(newcomers, people[5:12])

    consent = seed_event(
        key,
        org,
        slug="consent-workshop",
        name="Frag zuerst: Consent Workshop",
        description=(
            "Asking clearly, hearing a no with grace, and checking in without breaking the mood. Fully clothed, practical and kind.\n\n"
            "Recommended before your first party."
        ),
        address="Lerchenfelder Straße 90, 1080 Wien",
        start=weekday_ahead(SUNDAY, weeks=2, hour=15),
        duration=dt.timedelta(hours=3),
        max_attendees=20,
        tags=("workshop", "consent"),
    )
    sell(seed_tier(consent, "Place", "18", total_quantity=20), (people[0], people[2], people[5], people[6], people[9]))

    party = seed_event(
        key,
        org,
        slug="velvet-night",
        name="Samtnacht: The Play Party",
        description=(
            "An evening with a lounge, a dance floor and quiet rooms. Dress in whatever makes you feel like yourself.\n\n"
            "House rules: ask before you touch, a no needs no reason, phones stay in the cloakroom. An awareness team is present all night.\n\n"
            "You need an approved application. Ticket holders see the address."
        ),
        address="Studio Samt, Kirchengasse 24, 1070 Wien",
        start=weekday_ahead(SATURDAY, weeks=5, hour=21),
        duration=dt.timedelta(hours=6),
        max_attendees=80,
        visibility_settings={"address_visibility": "attendees-only", "show_attendee_list": False},
        tags=("party",),
    )
    solo = seed_tier(party, "Single", "38", total_quantity=50, display_order=0)
    supporter = seed_tier(party, "Supporter", "55", total_quantity=20, display_order=1)

    form = seed_form(
        org,
        name="Velvet Circle: Party Application",
        description="Every guest applies once. Two hosts read your answers, and nobody else sees them.",
        events=[party],
        section="Before the night",
        choices=(
            (
                "Do you agree to our code of conduct (ask first, no means no, no photos, what happens here stays private)?",
                ["Yes, I agree", "I would like to discuss it first"],
            ),
            (
                "How familiar are you with sex-positive spaces?",
                ["Completely new", "I have visited a few events", "Part of the scene for a while"],
            ),
        ),
        texts=(
            "In your own words, what does consent look like at a party?",
            "What atmosphere are you looking for, and how will you look after yourself and others?",
        ),
    )
    applications: tuple[tuple[int, tuple[int, int], str, str, str], ...] = (
        (
            0,
            (0, 2),
            "A clear yes, given freely, that can be taken back at any time.",
            "Warm and unhurried. I check in with my friends.",
            EvaluationStatus.APPROVED,
        ),
        (
            2,
            (0, 1),
            "Asking every time, even with someone I know.",
            "Dancing and good talk. I know my limit with drinks.",
            EvaluationStatus.APPROVED,
        ),
        (
            5,
            (0, 0),
            "Asking in words and accepting the answer with a smile.",
            "I will stay near the lounge and see how I feel.",
            EvaluationStatus.APPROVED,
        ),
        (
            6,
            (0, 0),
            "Silence is not a yes.",
            "Relaxed. I am coming with a friend and we have a signal.",
            EvaluationStatus.APPROVED,
        ),
        (
            9,
            (0, 1),
            "Enthusiasm matters more than the absence of a no.",
            "A kind crowd. I will help if someone looks lost.",
            EvaluationStatus.APPROVED,
        ),
        (
            3,
            (0, 0),
            "You ask first and you listen.",
            "Curious, mostly to watch and dance.",
            EvaluationStatus.PENDING_REVIEW,
        ),
        (
            7,
            (0, 1),
            "Consent is ongoing, not a single question.",
            "Calm corners and friendly people.",
            EvaluationStatus.PENDING_REVIEW,
        ),
        (
            11,
            (1, 2),
            "People know what they signed up for by being there.",
            "Whatever happens, happens.",
            EvaluationStatus.REJECTED,
        ),
    )
    for days_ago, (index, picks, consent_answer, care, verdict) in enumerate(applications, 1):
        apply(
            form,
            party,
            people[index],
            picks=picks,
            answers=(consent_answer, care),
            verdict=verdict,
            days_ago=days_ago,
            comments="Being at a party is never consent. You are welcome to join the consent workshop and apply again."
            if verdict == EvaluationStatus.REJECTED
            else "",
        )
    QuestionnaireService(form.questionnaire.id).create_fu_question(
        FileUploadQuestionCreateSchema(
            question="Does someone from our community recommend you? You can add their short note here.",
            hint="Optional. A PDF or a picture, one file.",
            allowed_mime_types=["application/pdf", "image/jpeg", "image/png"],
            is_mandatory=False,
            max_files=1,
            order=5,
        ),
        section=form.texts[0].section,
    )
    create_event_token(
        event=party,
        issuer=owner,
        name="Friends of the house",
        grants_invitation=True,
        max_uses=10,
        duration=party.start - timezone.now(),
        invitation_payload=InvitationBaseSchema(
            waives_questionnaire=True,
            custom_message="You have been with us before, so there is no form this time. The house rules stay the same.",
        ).model_dump(),
    )
    blacklist_service.add_to_blacklist(
        org,
        owner,
        email="kasimir.niemand@example.com",
        first_name="Kasimir",
        last_name="Niemand",
        reason="Took photos on the dance floor and did not delete them when asked. (Invented person, for the demo.)",
    )
    sell(solo, (people[0], people[2], people[5], people[6]))
    sell(supporter, (people[9],))

    salon = seed_event(
        key,
        org,
        slug="salon-conversations",
        name="Salongespräch: Talking About Desire",
        description="A moderated round about wishes, limits and how to say both out loud. Thank you for the honesty and the laughter.",
        address="Lerchenfelder Straße 90, 1080 Wien",
        start=weekday_back(THURSDAY, weeks=3, hour=19),
        duration=dt.timedelta(hours=3),
        requires_ticket=False,
        tags=("social",),
    )
    seed_rsvps(salon, people[:9])

    past_consent = seed_event(
        key,
        org,
        slug="care-team-training",
        name="Achtsam: Awareness Team Training",
        description="How to notice, how to ask and when to step in. Welcome to our new awareness volunteers.",
        address="Lerchenfelder Straße 90, 1080 Wien",
        start=weekday_back(SATURDAY, weeks=8, hour=13),
        duration=dt.timedelta(hours=4),
        tags=("workshop", "consent"),
    )
    sell(
        seed_tier(past_consent, "Volunteer Place", total_quantity=12),
        (people[0], people[2], people[4], people[8], people[9]),
    )

    attach_artwork(org, "art_opening.jpg", "sold_out_workshop.jpg", "tech_workshop.jpg", "summer_festival.jpg")


def seed_queer() -> None:
    """Kollektiv Regenbogen: a free community evening, a potluck, a ticketed party and two past events.

    Also a public poll, an announcement to members and pending membership requests.
    """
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
    seed_rsvps(evening, people[:7])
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
    seed_rsvps(potluck, people[2:10])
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
    sell(early, people[:5])
    sell(regular, people[5:9])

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
    sell(free, people[3:12])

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
    seed_rsvps(second_past, people[:8])

    open_poll(
        org,
        name="Regenbogenball: Pick the theme",
        description="The ball needs a theme and we would rather not decide alone.",
        question="Which theme should the ball have?",
        options=("Disco under water", "Night at the museum", "Glitter and denim", "No theme, just come"),
        votes=[(people[index], pick) for index, pick in enumerate((1, 0, 1, 2, 1, 1, 3, 0, 1))],
        visibility=events_models.ResourceVisibility.PUBLIC,
        closes_at=weekday_ahead(SUNDAY, weeks=3, hour=20),
    )
    announce(
        org,
        title="The Regenbogenball needs you",
        body=(
            "We are looking for volunteers for the door, the cloakroom and the awareness team. "
            "A short shift is enough, and we show you everything first. Write to us if you would like to help."
        ),
    )
    request_membership(
        org,
        (
            (people[6], "I have been coming to the community evenings and would like to join properly."),
            (people[7], "I am new in Vienna and looking for people. Count me in."),
            (people[8], "I can bake and carry chairs. Can I be a member?"),
        ),
    )

    attach_artwork(org, "summer_festival.jpg", "spring_potluck.jpg", "networking_event.jpg", "art_opening.jpg")


COMMUNITY_PERSONAS: tuple[Persona, ...] = (
    Persona(key="tantra", org_slug=TANTRA_SLUG, seed=seed_tantra),
    Persona(key="sexpositive", org_slug=SEXPOSITIVE_SLUG, seed=seed_sexpositive),
    Persona(key="queer", org_slug=QUEER_SLUG, seed=seed_queer),
)
