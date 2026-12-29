"""Tests for the ``bootstrap_demo_personas`` management command."""

import datetime as dt
import typing as t
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Model
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.models import TagAssignment
from events.management.commands.demo_persona_helpers import PERSONAS, Persona, owner_email
from events.models import (
    Announcement,
    Blacklist,
    DiscountCode,
    Event,
    EventRSVP,
    EventSeries,
    EventToken,
    EventWaitList,
    HeldSeriesPass,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationStaff,
    SeriesPass,
    Ticket,
    TicketTier,
    VenueSeat,
)
from events.schema import TicketPurchaseItem
from events.service import discount_code_service
from events.service.batch_ticket_service import BatchTicketService
from events.service.event_manager import EventManager, NextStep
from events.service.tokens import claim_invitation
from events.service.waitlist_service import process_waitlist_for_event
from notifications.enums import DeliveryChannel, NotificationType
from notifications.models import Notification, NotificationDelivery
from polls.models import Poll
from polls.service import eligibility as poll_eligibility
from questionnaires.models import FileUploadQuestion, Questionnaire, QuestionnaireSubmission
from webhooks.models import OutboundEvent

pytestmark = pytest.mark.django_db

COUNTED_MODELS: tuple[type[Model], ...] = (
    Organization,
    RevelUser,
    Event,
    TicketTier,
    Ticket,
    EventRSVP,
    OrganizationMember,
    Questionnaire,
    EventSeries,
    TagAssignment,
    Poll,
    QuestionnaireSubmission,
    Announcement,
    OrganizationMembershipRequest,
    DiscountCode,
    Blacklist,
    EventToken,
    EventWaitList,
    OrganizationStaff,
    SeriesPass,
    HeldSeriesPass,
    MembershipSubscription,
    FileUploadQuestion,
)

#: The upcoming ``venue`` events, by start date.
VENUE_UPCOMING = [
    "nachtschicht",
    "kesselraum-session",
    "design-market",
    "nachtschicht-maschinenraum",
    "quartett-stahlblau",
    "nachtschicht-letzte-schicht",
]


@pytest.fixture(autouse=True)
def demo_mode(settings: t.Any, tmp_path: t.Any) -> None:
    """Enable DEMO_MODE and keep the seeded artwork out of the repo's media directory."""
    settings.DEMO_MODE = True
    settings.MEDIA_ROOT = tmp_path


def _run() -> str:
    out = StringIO()
    call_command("bootstrap_demo_personas", stdout=out)
    return out.getvalue()


def _seed(key: str) -> Organization:
    """Seed one persona and return its organization."""
    persona = next(persona for persona in PERSONAS if persona.key == key)
    persona.seed()
    return Organization.objects.get(slug=persona.org_slug)


def _fresh_user(email: str = "fresh.buyer@example.com") -> RevelUser:
    return RevelUser.objects.create_user(username=email, email=email, password="pass", email_verified=True)


def _counts() -> dict[str, int]:
    return {model.__name__: model._default_manager.count() for model in COUNTED_MODELS}


def _tag_names(instance: Organization | Event | EventSeries) -> set[str]:
    assignments = TagAssignment.objects.filter(
        content_type=ContentType.objects.get_for_model(instance), object_id=instance.pk
    )
    return set(assignments.values_list("tag__name", flat=True))


def test_persona_keys_match_the_frontend_contract() -> None:
    """The frontend demo links use these exact keys, so they are spelled out here."""
    assert sorted(persona.key for persona in PERSONAS) == [
        "comedy",
        "conference",
        "larp",
        "queer",
        "sexpositive",
        "tantra",
        "theatre",
        "venue",
        "verein",
    ]


def test_refuses_to_run_outside_demo_mode(settings: t.Any) -> None:
    settings.DEMO_MODE = False
    before = _counts()

    with pytest.raises(CommandError, match="DEMO_MODE"):
        _run()

    assert _counts() == before


@pytest.mark.parametrize("persona", PERSONAS, ids=lambda persona: persona.key)
def test_persona_contract(persona: Persona) -> None:
    """Every persona: a working owner login, key tags, upcoming and past events, attendees."""
    persona.seed()

    org = Organization.objects.get(slug=persona.org_slug)
    owner = org.owner
    assert owner.email == owner.username == f"{persona.key}.owner@example.com"
    assert owner.check_password("password123")
    assert owner.email_verified

    events = list(Event.objects.filter(organization=org, is_template=False))
    now = timezone.now()
    upcoming = [event for event in events if event.start > now]
    past = [event for event in events if event.start <= now]
    assert 2 <= len(upcoming) <= (6 if persona.key == "venue" else 4)
    assert 1 <= len(past) <= 2
    assert all(event.status == Event.EventStatus.OPEN for event in upcoming)
    assert all(event.status == Event.EventStatus.CLOSED for event in past)

    assert persona.key in _tag_names(org)
    tagged_rows: list[Event | EventSeries] = [
        *Event.objects.filter(organization=org),
        *EventSeries.objects.filter(organization=org),
    ]
    for tagged in tagged_rows:
        assert persona.key in _tag_names(tagged), tagged

    assert (
        Ticket.objects.filter(event__organization=org).exists()
        or EventRSVP.objects.filter(event__organization=org).exists()
    )


def test_full_seed(
    subtests: pytest.Subtests, django_capture_on_commit_callbacks: t.Any, mailoutbox: list[t.Any]
) -> None:
    """One seed of all personas for the checks on its result. The second run is last: it is the only write."""
    before = set(RevelUser.objects.values_list("pk", flat=True))

    with django_capture_on_commit_callbacks(execute=True):
        _run()

    with subtests.test("sends no email"):
        _check_no_email(mailoutbox)
    with subtests.test("users, tiers and counters are consistent"):
        _check_users_tiers_and_counters(before)
    with subtests.test("seated tickets and passes carry their price and count"):
        _check_seated_tickets_and_passes()
    with subtests.test("attaches real artwork"):
        _check_artwork()
    with subtests.test("second run changes nothing"):
        _check_second_run_changes_nothing()


def _check_second_run_changes_nothing() -> None:
    first = _counts()
    sold = dict(TicketTier.objects.values_list("pk", "quantity_sold"))

    output = _run()

    assert all(owner_email(persona.key) in output for persona in PERSONAS)
    assert _counts() == first
    assert dict(TicketTier.objects.values_list("pk", "quantity_sold")) == sold
    assert output.count("skipped, exists") == len(PERSONAS)


def test_leaves_existing_rows_alone() -> None:
    """Its own world: the account exists before the seed, so it keeps its email channel."""
    owner = RevelUser.objects.create_user(
        username="alice.owner@example.com", email="alice.owner@example.com", password="pass"
    )
    org = Organization.objects.create(name="Legacy Org", slug="legacy-org", owner=owner)
    # An account at an address that the seed uses: it is reused as it is.
    guest = RevelUser.objects.create_user(
        username="anna.guest@example.com", email="anna.guest@example.com", password="pass", first_name="Existing"
    )
    channels = list(guest.notification_preferences.enabled_channels)
    org_row = Organization.objects.filter(pk=org.pk).values()
    user_row = RevelUser.objects.filter(pk__in=[owner.pk, guest.pk]).order_by("pk").values()
    before = (list(org_row), list(user_row))
    venue = [persona for persona in PERSONAS if persona.key == "venue"]

    with patch("events.management.commands.bootstrap_demo_personas.PERSONAS", venue):
        _run()

    assert Ticket.objects.filter(user=guest, event__organization__slug=venue[0].org_slug).exists()  # it was used
    assert (list(org_row.all()), list(user_row.all())) == before
    assert not org.events.exists()
    assert not org.members.exists()
    guest.notification_preferences.refresh_from_db()
    assert guest.notification_preferences.enabled_channels == channels


def test_never_takes_over_an_organization_with_a_persona_slug() -> None:
    """The write itself refuses: an organization can appear after the command's own existence check."""
    owner = RevelUser.objects.create_user(username="other@example.com", email="other@example.com", password="pass")
    org = Organization.objects.create(name="Someone Else", slug=PERSONAS[0].org_slug, owner=owner)

    with pytest.raises(ValidationError):
        PERSONAS[0].seed()

    org.refresh_from_db()
    assert (org.owner, org.name) == (owner, "Someone Else")


def _check_users_tiers_and_counters(before: set[t.Any]) -> None:
    created = RevelUser.objects.exclude(pk__in=before)
    assert created.exists()
    assert all(user.email.endswith("@example.com") for user in created)
    assert not TicketTier.objects.filter(payment_method=TicketTier.PaymentMethod.ONLINE).exists()
    assert not SeriesPass.objects.filter(payment_method=TicketTier.PaymentMethod.ONLINE).exists()
    assert not TicketTier.objects.filter(sales_paused=True).exists()
    assert Ticket.objects.exists()
    for tier in TicketTier.objects.all():
        assert tier.quantity_sold == tier.tickets.filter(status__in=Ticket.ATTENDING_STATUSES).count(), tier


def _check_seated_tickets_and_passes() -> None:
    front_seat = Ticket.objects.filter(event__organization__slug="theater-am-guertel", seat__row_label="A").first()
    rear_seat = Ticket.objects.filter(event__organization__slug="theater-am-guertel", seat__row_label="H").first()
    assert front_seat and front_seat.price_paid == Decimal("28.00")
    assert rear_seat and rear_seat.price_paid == Decimal("16.00")
    assert set(SeriesPass.objects.values_list("name", flat=True)) == {"All three days", "All three nights"}
    for series_pass in SeriesPass.objects.all():
        assert series_pass.quantity_sold == series_pass.held_passes.count() > 0, series_pass


def _check_no_email(mailoutbox: list[t.Any]) -> None:
    """A reseed issues many tickets at once: notifications stay in-app, also the mandatory types."""
    assert Notification.objects.exists()  # the callbacks ran
    by_email = Notification.objects.filter(deliveries__channel=DeliveryChannel.EMAIL)
    assert set(by_email.values_list("notification_type", flat=True)) == set()
    assert set(NotificationDelivery.objects.values_list("channel", flat=True)) == {DeliveryChannel.IN_APP}
    for sent in (NotificationType.ORG_ANNOUNCEMENT, NotificationType.MEMBERSHIP_REQUEST_CREATED):
        assert Notification.objects.filter(notification_type=sent).exists(), sent
    assert mailoutbox == []
    assert not Ticket.objects.filter(status__in=Ticket.ATTENDING_STATUSES, ticket_number__isnull=True).exists()
    for event in Event.objects.filter(is_template=False):
        attending = event.tickets.filter(status__in=Ticket.ATTENDING_STATUSES).count()
        going = event.rsvps.filter(status=EventRSVP.RsvpStatus.YES).count()
        assert event.attendee_count == attending + going > 0, event


@pytest.mark.django_db(transaction=True)
def test_emits_no_webhook_events(settings: t.Any) -> None:
    """Real commits: ``user.registered`` is emitted by a commit callback, which must run inside the suppression."""
    settings.WEBHOOKS_ORG_ENABLED = True
    queer = [persona for persona in PERSONAS if persona.key == "queer"]

    with patch("events.management.commands.bootstrap_demo_personas.PERSONAS", queer):
        _run()

    assert Notification.objects.filter(notification_type=NotificationType.MEMBERSHIP_REQUEST_CREATED).exists()
    assert set(OutboundEvent.objects.values_list("type", flat=True)) == set()


def _check_artwork() -> None:
    for persona in PERSONAS:
        org = Organization.objects.get(slug=persona.org_slug)
        assert org.logo.name and default_storage.exists(org.logo.name)
        assert org.cover_art.name and default_storage.exists(org.cover_art.name)
        for event in org.events.all():
            assert event.cover_art.name and default_storage.exists(event.cover_art.name), event
            assert event.cover_art_social.name, event


def test_reset_events_reseeds_the_personas() -> None:
    """A real reset deletes the persona rows and seeds them again, also over the rows of an earlier reset."""
    _run()
    first = _counts()

    def without_bootstrap_events(name: str, *args: t.Any, **options: t.Any) -> None:
        if name != "bootstrap_events":
            call_command(name, *args, **options)

    for _ in range(2):
        old_ids = set(Organization.objects.values_list("pk", flat=True))
        with patch("events.management.commands.reset_events.call_command", side_effect=without_bootstrap_events):
            call_command("reset_events", "--no-input", stdout=StringIO())

        assert _counts() == first
        assert not old_ids & set(Organization.objects.values_list("pk", flat=True))


@pytest.mark.parametrize("demo", [True, False])
def test_bootstrap_runs_the_personas_only_in_demo_mode(settings: t.Any, demo: bool) -> None:
    settings.DEMO_MODE = demo

    with patch("common.management.commands.bootstrap.call_command") as mocked_call:
        call_command("bootstrap", stdout=StringIO())

    called = [call.args[0] for call in mocked_call.call_args_list]
    assert "bootstrap_events" in called
    assert ("bootstrap_demo_personas" in called) is demo


def test_venue_persona(subtests: pytest.Subtests, client: Client, django_capture_on_commit_callbacks: t.Any) -> None:
    """One venue seed. The read-only checks come first; the discount code is last because it sells a ticket."""
    with django_capture_on_commit_callbacks(execute=True):
        org = _seed("venue")

    with subtests.test("members get a cheaper Nachtschicht and a pass"):
        _check_members_price_and_pass(org)
    with subtests.test("accessible seats stay free"):
        _check_accessible_seats_free(org)
    with subtests.test("sold out night offers the waitlist"):
        _check_sold_out_night_waitlist(org)
    with subtests.test("staff logs in with limited permissions"):
        _check_staff_login(org, client)
    with subtests.test("discount code works at checkout and only for the series"):
        _check_discount_code(org)


def _check_members_price_and_pass(org: Organization) -> None:
    tier = MembershipTier.objects.get(organization=org, name="Hallenfreunde")
    members = OrganizationMember.objects.filter(tier=tier, status=OrganizationMember.MembershipStatus.ACTIVE)
    subscriptions = MembershipSubscription.objects.filter(
        plan__tier=tier,
        plan__payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
    )
    assert members.count() == 4
    assert set(subscriptions.values_list("user_id", flat=True)) == set(members.values_list("user_id", flat=True))

    series = EventSeries.objects.get(organization=org, slug="nachtschicht")
    assert series.recurrence_rule is None
    nights = list(Event.objects.filter(event_series=series))
    assert len(nights) == 3
    for night in nights:
        member_only = night.ticket_tiers.get(purchasable_by=TicketTier.PurchasableBy.MEMBERS)
        assert list(member_only.restricted_to_membership_tiers.all()) == [tier]
        assert member_only.price < night.ticket_tiers.get(name="Regular").price

    series_pass = SeriesPass.objects.get(event_series=series, name="All three nights")
    links = list(series_pass.tier_links.select_related("tier"))
    assert sorted(link.event_id for link in links) == sorted(night.pk for night in nights)
    assert all(link.tier.name == "Regular" and link.tier.event_id == link.event_id for link in links)
    assert series_pass.price < sum(link.tier.price for link in links)


def _check_accessible_seats_free(org: Organization) -> None:
    seats = VenueSeat.objects.filter(sector__venue__organization=org, is_accessible=True)
    assert sorted(seats.values_list("label", flat=True)) == ["A1", "A11", "A12", "A2"]
    assert Ticket.objects.filter(event__organization=org, seat__isnull=False).exists()
    assert not Ticket.objects.filter(seat__in=seats).exists()


def _check_sold_out_night_waitlist(org: Organization) -> None:
    night = Event.objects.with_venue().get(organization=org, slug="kesselraum-session")
    assert night.is_full
    assert night.waitlist_open
    waiting = set(EventWaitList.objects.filter(event=night).values_list("user_id", flat=True))
    assert len(waiting) == 4
    assert not Ticket.objects.filter(event=night, user_id__in=waiting).exists()

    eligibility = EventManager(_fresh_user("late.buyer@example.com"), night).check_eligibility()
    assert (eligibility.allowed, eligibility.next_step) == (False, NextStep.JOIN_WAITLIST)
    assert process_waitlist_for_event(night.pk).status == "no_spots"

    first = Event.objects.filter(organization=org, start__gt=timezone.now()).order_by("start").first()
    assert first != night


def _check_staff_login(org: Organization, client: Client) -> None:
    response = client.post(
        reverse("api:token_obtain_pair"),
        data={"username": "venue.staff@example.com", "password": "password123"},
        content_type="application/json",
    )

    assert response.status_code == 200, response.content
    assert response.json()["access"]
    staff = RevelUser.objects.get(username="venue.staff@example.com")
    assert org.has_org_permission(staff.pk, "create_event")
    assert org.has_org_permission(staff.pk, "check_in_attendees")
    assert not org.has_org_permission(staff.pk, "edit_organization")
    assert not org.has_org_permission(staff.pk, "manage_members")
    assert not org.has_org_permission(staff.pk, "manage_subscriptions")


def _check_discount_code(org: Organization) -> None:
    user = _fresh_user()
    night = Event.objects.get(organization=org, slug="nachtschicht")
    regular = night.ticket_tiers.get(name="Regular")
    assert regular.payment_method == TicketTier.PaymentMethod.OFFLINE

    code = discount_code_service.validate_discount_code("HAFEN20", org, regular, user, 1)
    tickets = BatchTicketService(night, regular, user, discount_code=code).create_batch(
        [TicketPurchaseItem(guest_name="Fresh Buyer")]
    )

    assert isinstance(tickets, list)
    ticket = Ticket.objects.get(pk=tickets[0].pk)
    assert (ticket.price_paid, ticket.discount_amount) == (Decimal("14.40"), Decimal("3.60"))
    code.refresh_from_db()
    assert code.times_used == 1

    concert = TicketTier.objects.get(event__organization=org, event__slug="quartett-stahlblau")
    with pytest.raises(HttpError) as refused:
        discount_code_service.validate_discount_code("HAFEN20", org, concert, user, 1)
    assert refused.value.status_code == 400
    assert "not valid for this" in str(refused.value)


@pytest.mark.parametrize("day", range(7))
def test_venue_upcoming_events_keep_their_order_and_distinct_covers(day: int) -> None:
    """Covers go out by start date, so the order must not depend on the weekday of the seed."""
    with freeze_time(dt.datetime(2030, 3, 4, 12, tzinfo=dt.UTC) + dt.timedelta(days=day)):
        org = _seed("venue")
        upcoming = list(Event.objects.filter(organization=org, start__gt=timezone.now()).order_by("start"))

    assert [event.slug for event in upcoming] == VENUE_UPCOMING
    # The storage path is one per source file, so distinct names are distinct pictures.
    assert len({event.cover_art.name for event in upcoming}) == len(VENUE_UPCOMING)


@pytest.mark.parametrize(
    ("key", "votes", "members", "public"),
    [("queer", 9, 6, True), ("verein", 7, 8, False)],
)
def test_community_poll_announcement_and_join_requests(key: str, votes: int, members: int, public: bool) -> None:
    org = _seed(key)
    active = OrganizationMember.objects.filter(organization=org, status=OrganizationMember.MembershipStatus.ACTIVE)
    member_ids = set(active.values_list("user_id", flat=True))
    assert len(member_ids) == members

    poll = Poll.objects.get(organization=org)
    assert poll.status == Poll.PollStatus.OPEN
    assert poll.closes_at and poll.closes_at > timezone.now()
    voters = set(
        QuestionnaireSubmission.objects.filter(questionnaire=poll.questionnaire).values_list("user_id", flat=True)
    )
    assert len(voters) == votes

    fresh = _fresh_user()
    assert not poll_eligibility.can_see_results(fresh, poll)
    if public:
        assert poll.vote_visibility == poll.result_visibility == "public"
        outsider = RevelUser.objects.filter(pk__in=voters - member_ids).first()
        assert outsider and poll_eligibility.can_see_results(outsider, poll)
    else:
        assert not poll_eligibility.can_vote(fresh, poll)
        assert not poll_eligibility.can_see_poll(fresh, poll)
        member = RevelUser.objects.get(pk=next(iter(voters & member_ids)))
        assert poll_eligibility.can_vote(member, poll)

    announcement = Announcement.objects.get(organization=org)
    assert announcement.status == Announcement.AnnouncementStatus.SENT
    assert announcement.recipient_count == members

    requests = OrganizationMembershipRequest.objects.filter(
        organization=org, status=OrganizationMembershipRequest.Status.PENDING
    )
    assert requests.count() == 3
    assert not member_ids & set(requests.values_list("user_id", flat=True))


def test_sexpositive_invitation_link_blacklist_and_file_question() -> None:
    org = _seed("sexpositive")
    party = Event.objects.get(organization=org, slug="velvet-night")

    invitation = claim_invitation(_fresh_user(), EventToken.objects.get(event=party).pk)

    assert invitation and invitation.event == party
    assert invitation.waives_questionnaire

    entry = Blacklist.objects.get(organization=org)
    assert entry.user is None
    assert entry.email
    assert not RevelUser.objects.filter(email__iexact=entry.email).exists()

    question = FileUploadQuestion.objects.get(questionnaire__org_questionnaires__events=party)
    assert not question.is_mandatory
