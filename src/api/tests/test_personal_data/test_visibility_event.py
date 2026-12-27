"""Who sees what on the pages of an event: the lists of people and what each viewer gets."""

import dataclasses
import itertools
import typing as t
import uuid
from datetime import timedelta

import pytest
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import DietaryPreference, RevelUser
from api.tests.helpers.markers import Group, Markers
from api.tests.helpers.viewers import Viewers, person, staff_with, viewers
from events.models import (
    Event,
    EventSeries,
    EventWaitList,
    Organization,
    SeriesPass,
    Ticket,
    TicketSaleSource,
    TicketTier,
)
from events.tests.access_helpers import call, client_for, give_ticket, make_event, make_free_tier
from events.tests.cart_helpers import to_cart
from events.tests.payment_step_helpers import (
    make_series_pass,
    make_stripe_ready,
    make_tier,
    pay,
    post_json,
    reserve_pass,
    session_step,
)
from oauth.models import OAuthApplication
from oauth.scopes import SCOPES
from oauth.tests.conftest import oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)
from oauth.tests.test_auth_class import make_access_token
from questionnaires.models import FreeTextQuestion, Questionnaire, QuestionnaireSubmission

pytestmark = pytest.mark.django_db

_phones = itertools.count(1)
FRIEND = "Friendqz"


@pytest.fixture
def organization() -> Organization:
    """A public organization."""
    return Organization.objects.create(
        name="Harbour Society",
        slug="harbour-society",
        owner=person("owner"),
        visibility=Organization.Visibility.PUBLIC,
    )


def make_guest(**fields: object) -> RevelUser:
    """A person with a distinctive value in every profile field."""
    values: dict[str, object] = {
        "first_name": "Firstqz",
        "last_name": "Lastqz",
        "preferred_name": "Prefqz",
        "pronouns": "xe/qzm",
        "bio": "Bioqz about me",
        "phone_number": f"+43660999{next(_phones):04d}",
        **fields,
    }
    return person("guest", **values)


def stored(user: RevelUser, *fields: str) -> Markers:
    """Markers of ``fields`` of the account, each one found in the database."""
    markers = Markers()
    for field in fields:
        markers.add(field, Group.HIDDEN, getattr(user, field))
        markers.confirm_stored(field, "accounts.RevelUser", field)
    return markers


def get(client: Client, url_name: str, **url_kwargs: t.Any) -> t.Any:
    """GET a route that must answer 200, and return the JSON."""
    response = client.get(reverse(f"api:{url_name}", kwargs=url_kwargs))
    assert response.status_code == 200, response.content
    return response.json()


def owner_of(organization: Organization) -> Client:
    """The owner's client."""
    return client_for(organization.owner)


# --- How a person gets onto each list (the person's own steps over HTTP) ---


@dataclasses.dataclass
class Listed:
    """One route, and the person who must show on it."""

    url_kwargs: dict[str, t.Any]
    holder: RevelUser


def take_ticket(event: Event, tier: TicketTier, user: RevelUser, guest_name: str = FRIEND, **extra: t.Any) -> t.Any:
    """Check out one ticket of ``tier``."""
    body = to_cart(tier, {"tickets": [{"guest_name": guest_name}], **extra})
    response = post_json(client_for(user), "multi_tier_checkout", body, event_id=event.pk)
    assert response.status_code == 200, response.content
    return response.json()


def answer_yes(event: Event, user: RevelUser, note: str = "", answer: str = "yes") -> None:
    """RSVP as ``user``."""
    response = call(client_for(user), "POST", "rsvp_event", {"note": note}, event_id=event.pk, answer=answer)
    assert response.status_code == 200, response.content


def invite(organization: Organization, event: Event, email: str, message: str = "Custommsgqz") -> None:
    """Invite an address, as the owner."""
    response = call(
        owner_of(organization),
        "POST",
        "create_direct_invitations",
        {"emails": [email], "custom_message": message},
        event_id=event.pk,
    )
    assert response.status_code == 200, response.content


def ask_for_invitation(organization: Organization, user: RevelUser) -> Event:
    """A private-type event where ``user`` asked for an invitation."""
    event = make_event(organization, event_type=Event.EventType.PRIVATE, accept_invitation_requests=True)
    response = call(
        client_for(user), "POST", "create_invitation_request", {"message": "Requestmsgqz"}, event_id=event.pk
    )
    assert response.status_code == 201, response.content
    return event


def join_full_event(organization: Organization, user: RevelUser) -> Event:
    """A full event where ``user`` is on the waitlist."""
    event = make_event(organization, max_attendees=1, waitlist_open=True)
    answer_yes(event, person("first"))
    response = call(client_for(user), "POST", "join_waitlist", event_id=event.pk)
    assert response.status_code == 200, response.content
    return event


def offer_place(organization: Organization, event: Event) -> None:
    """Offer a place to the one person on the waitlist, as the owner."""
    Event.objects.filter(pk=event.pk).update(max_attendees=2)  # a place is free again
    entry = EventWaitList.objects.get(event=event)
    response = call(
        owner_of(organization),
        "POST",
        "create_waitlist_offer",
        {"waitlist_entry_id": str(entry.pk), "expires_at": (timezone.now() + timedelta(days=1)).isoformat()},
        event_id=event.pk,
    )
    assert response.status_code == 201, response.content


def buy_pass(organization: Organization, user: RevelUser) -> SeriesPass:
    """An offline pass that ``user`` checked out."""
    series = EventSeries.objects.create(organization=organization, name="Series", slug="series")
    series_pass, _ = make_series_pass(series, TicketTier.PaymentMethod.OFFLINE)
    response = reserve_pass(user, series_pass)
    assert response.status_code == 200, response.content
    return series_pass


def _ticket_list(organization: Organization) -> Listed:
    guest = make_guest()
    event = make_event(organization, requires_ticket=True)
    take_ticket(event, make_free_tier(event), guest)
    return Listed({"event_id": event.pk}, guest)


def _one_ticket(organization: Organization) -> Listed:
    listed = _ticket_list(organization)
    listed.url_kwargs["ticket_id"] = Ticket.objects.get(user=listed.holder).pk
    return listed


def _rsvp_list(organization: Organization) -> Listed:
    guest, event = make_guest(), make_event(organization, accept_rsvp_notes=True)
    answer_yes(event, guest, note="Rsvpnoteqz")
    return Listed({"event_id": event.pk}, guest)


def _one_rsvp(organization: Organization) -> Listed:
    listed = _rsvp_list(organization)
    listed.url_kwargs["rsvp_id"] = listed.holder.rsvps.get().pk
    return listed


def _invitation_list(organization: Organization) -> Listed:
    guest, event = make_guest(), make_event(organization)
    answer_yes(event, guest)  # the person is known to the organization by their own act
    invite(organization, event, guest.email)
    return Listed({"event_id": event.pk}, guest)


def _pending_invitation_list(organization: Organization) -> Listed:
    event = make_event(organization)
    address = f"unregistered-{uuid.uuid4().hex[:8]}@example.com"
    invite(organization, event, address)
    return Listed({"event_id": event.pk}, RevelUser(email=address))


def _request_list(organization: Organization) -> Listed:
    guest = make_guest()
    event = ask_for_invitation(organization, guest)
    return Listed({"event_id": event.pk}, guest)


def _waitlist(organization: Organization) -> Listed:
    guest = make_guest()
    event = join_full_event(organization, guest)
    return Listed({"event_id": event.pk}, guest)


def _offer_list(organization: Organization) -> Listed:
    listed = _waitlist(organization)
    offer_place(organization, Event.objects.get(pk=listed.url_kwargs["event_id"]))
    return listed


def _pass_holder_list(organization: Organization) -> Listed:
    guest = make_guest()
    series_pass = buy_pass(organization, guest)
    return Listed({"series_id": series_pass.event_series_id, "pass_id": series_pass.pk}, guest)


def _submission(organization: Organization) -> Listed:
    guest = make_guest()
    submission = submit_answers(organization, guest)
    return Listed({"org_questionnaire_id": submission.org_questionnaire_id}, guest)


def _one_submission(organization: Organization) -> Listed:
    guest = make_guest()
    submission = submit_answers(organization, guest)
    ids = {"org_questionnaire_id": submission.org_questionnaire_id, "submission_id": submission.submission_id}
    return Listed(ids, guest)


@dataclasses.dataclass
class Submitted:
    """A questionnaire answer that waits for staff."""

    org_questionnaire_id: uuid.UUID
    submission_id: str


def submit_answers(organization: Organization, user: RevelUser) -> Submitted:
    """``user`` answers the admission questionnaire of an event."""
    event = make_event(organization)
    questionnaire = Questionnaire.objects.create(
        name="Admission",
        status=Questionnaire.QuestionnaireStatus.PUBLISHED,
        evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.MANUAL,
    )
    question = FreeTextQuestion.objects.create(questionnaire=questionnaire, question="Why do you come?")
    link = organization.org_questionnaires.create(questionnaire=questionnaire)
    link.events.add(event)
    body = {
        "questionnaire_id": str(questionnaire.pk),
        "free_text_answers": [{"question_id": str(question.pk), "answer": "Answerqz because"}],
        "status": "ready",
    }
    response = call(
        client_for(user),
        "POST",
        "submit_questionnaire",
        body,
        event_id=event.pk,
        questionnaire_id=questionnaire.pk,
    )
    assert response.status_code == 200, response.content
    return Submitted(link.pk, str(QuestionnaireSubmission.objects.get(user=user).pk))


# --- Who is refused: every route of V3, V5, V6, V7, V8 and V15 ---


ROUTES: list[t.Any] = [
    pytest.param(_ticket_list, "GET", "list_tickets", "manage_tickets", id="v03-tickets"),
    pytest.param(_one_ticket, "GET", "get_ticket", "manage_tickets", id="v03-one-ticket"),
    pytest.param(_rsvp_list, "GET", "list_rsvps", "invite_to_event", id="v05-rsvps"),
    pytest.param(_one_rsvp, "GET", "get_rsvp", "invite_to_event", id="v05-one-rsvp"),
    pytest.param(_invitation_list, "GET", "list_event_invitations", "invite_to_event", id="v05-invitations"),
    pytest.param(
        _pending_invitation_list, "GET", "list_pending_invitations", "invite_to_event", id="v05-pending-invitations"
    ),
    pytest.param(_request_list, "GET", "list_invitation_requests", "invite_to_event", id="v05-requests"),
    pytest.param(_waitlist, "GET", "list_waitlist", "invite_to_event", id="v05-waitlist"),
    pytest.param(_offer_list, "GET", "list_waitlist_offers", "manage_event", id="v06-offers"),
    pytest.param(_ticket_list, "POST", "export_attendees", "manage_event", id="v07-export"),
    pytest.param(_submission, "GET", "list_submissions", "evaluate_questionnaire", id="v08-list"),
    pytest.param(_one_submission, "GET", "get_submission_detail", "evaluate_questionnaire", id="v08-detail"),
    pytest.param(_submission, "POST", "export_submissions", "evaluate_questionnaire", id="v08-export"),
    pytest.param(_pass_holder_list, "GET", "list_series_pass_holders", "edit_event_series", id="v15-pass-holders"),
]


def _make_private(organization: Organization, url_name: str) -> tuple[int, int]:
    """Make what the route belongs to private; return the codes for a member and for the person listed."""
    Event.objects.filter(organization=organization).update(visibility=Event.Visibility.PRIVATE)
    if url_name not in ORGANIZATION_ROUTES:
        return 404, 404 if url_name in NOT_A_HOLDER_ROUTES else 403
    # An organization has no "private": members-only is its closed setting. A series follows its events.
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.MEMBERS_ONLY)
    return 403, 404


ORGANIZATION_ROUTES = {"list_submissions", "get_submission_detail", "export_submissions", "list_series_pass_holders"}
# The person on these lists has no ticket and no RSVP, so to a private event they are a stranger.
NOT_A_HOLDER_ROUTES = {"list_invitation_requests", "list_waitlist", "list_waitlist_offers"}


def _ticket_holder(event_id: uuid.UUID) -> Client:
    """A person who holds a ticket of the event."""
    user = person("holder")
    give_ticket(make_free_tier(Event.objects.get(pk=event_id), name="Holder tier"), user)
    return client_for(user)


@pytest.mark.parametrize("private", [False, True], ids=["public", "private"])
@pytest.mark.parametrize(("build", "method", "url_name", "permission"), ROUTES)
def test_only_the_owner_and_staff_with_the_permission_open_the_page(
    organization: Organization,
    build: t.Callable[[Organization], Listed],
    method: str,
    url_name: str,
    permission: str,
    private: bool,
) -> None:
    listed = build(organization)
    member_code, holder_code = _make_private(organization, url_name) if private else (403, 403)
    stranger_code = 404 if private else 403
    who = viewers(organization, permission)
    accepted = 202 if method == "POST" else 200

    for client in (who.owner, who.allowed):
        response = call(client, method, url_name, **listed.url_kwargs)
        assert response.status_code == accepted, response.content
        if method == "GET":
            assert listed.holder.email in response.content.decode()
    refused = {
        "staff": (who.staff, 403),
        "member": (who.member, member_code),
        "stranger": (who.stranger, stranger_code),
    }
    if RevelUser.objects.filter(pk=listed.holder.pk).exists():
        refused["holder"] = (client_for(listed.holder), holder_code)
    if private and url_name not in ORGANIZATION_ROUTES:
        refused["ticket holder"] = (_ticket_holder(listed.url_kwargs["event_id"]), 403)
    refused["anonymous"] = (who.anonymous, 401)
    answers = {
        name: call(client, method, url_name, **listed.url_kwargs).status_code for name, (client, _) in refused.items()
    }
    assert answers == {name: code for name, (_, code) in refused.items()}


# --- V1: the attendee list ---


@dataclasses.dataclass
class Audience:
    """An event and the people on it."""

    event: Event
    listed: RevelUser
    unlisted: RevelUser
    nameless: RevelUser
    staff_added: RevelUser


def _agree_to_be_listed(user: RevelUser) -> None:
    body = {"show_me_on_attendee_list": "always"}
    response = call(client_for(user), "PUT", "update_general_preferences", body)
    assert response.status_code == 200, response.content


def _audience(organization: Organization, *, show_list: bool = True) -> Audience:
    event = make_event(organization, requires_ticket=True, visibility_settings={"show_attendee_list": show_list})
    tier = make_free_tier(event)
    listed = make_guest()
    unlisted = make_guest(first_name="Quietfirst", last_name="Quietlast", preferred_name="Quietpref")
    nameless = make_guest(first_name="", last_name="", preferred_name="", pronouns="", bio="")
    with TestCase.captureOnCommitCallbacks(execute=True):  # who sees whom is computed after commit
        for each in (listed, unlisted, nameless):
            take_ticket(event, tier, each)
    staff_added = make_guest(first_name="Boxfirst", last_name="Boxlast", preferred_name="Boxpref")
    Ticket.objects.create(
        event=event,
        tier=tier,
        user=staff_added,
        guest_name="Typedqz",
        status=Ticket.TicketStatus.ACTIVE,
        sale_source=TicketSaleSource.BOX_OFFICE_COMP,
    )
    with TestCase.captureOnCommitCallbacks(execute=True):
        for each in (listed, nameless, staff_added):
            _agree_to_be_listed(each)
    return Audience(event, listed, unlisted, nameless, staff_added)


def _names(client: Client, event: Event) -> list[tuple[str, str, str, str]]:
    """``(first, last, preferred, shown name)`` of every row, sorted."""
    body = get(client, "event_attendee_list", event_id=event.pk)
    rows = [
        (row["first_name"], row["last_name"], row["preferred_name"], row["display_name"]) for row in body["results"]
    ]
    assert body["count"] == len(rows)
    return sorted(rows)


LISTED_ROW = ("Firstqz", "Lastqz", "Prefqz", "Prefqz")
UNLISTED_ROW = ("Quietfirst", "Quietlast", "Quietpref", "Quietpref")
NAMELESS_ROW = ("", "", "", "Attendee")
STAFF_ADDED_ROW = ("Boxfirst", "Boxlast", "Boxpref", "Boxpref")


def test_v01_staff_see_everyone_except_people_only_staff_added(organization: Organization) -> None:
    audience = _audience(organization, show_list=False)
    hidden = stored(audience.staff_added, "first_name", "last_name", "preferred_name", "email")
    nameless_email = stored(audience.nameless, "email")

    for client in (owner_of(organization), client_for(staff_with(organization))):
        assert _names(client, audience.event) == [NAMELESS_ROW, LISTED_ROW, UNLISTED_ROW]
        text = client.get(reverse("api:event_attendee_list", kwargs={"event_id": audience.event.pk})).content.decode()
        hidden.assert_absent(text, Group.HIDDEN)
        nameless_email.assert_absent(text, Group.HIDDEN)


def test_v01_an_attendee_sees_the_people_who_agreed_to_be_listed(organization: Organization) -> None:
    audience = _audience(organization)
    url = reverse("api:event_attendee_list", kwargs={"event_id": audience.event.pk})
    contact = stored(audience.listed, "email", "phone_number")
    nameless_email = stored(audience.nameless, "email")

    for viewer in (audience.unlisted, audience.listed):
        assert _names(client_for(viewer), audience.event) == [NAMELESS_ROW, STAFF_ADDED_ROW, LISTED_ROW]
        text = client_for(viewer).get(url).content.decode()
        nameless_email.assert_absent(text, Group.HIDDEN)
        contact.assert_absent(text, Group.HIDDEN)


def test_v01_an_attendee_sees_nobody_when_the_event_hides_the_list(organization: Organization) -> None:
    audience = _audience(organization, show_list=False)

    for viewer in (audience.unlisted, audience.listed):
        assert _names(client_for(viewer), audience.event) == []
    assert len(_names(owner_of(organization), audience.event)) == 3


def test_v01_a_stranger_gets_an_empty_list_and_a_visitor_must_sign_in(organization: Organization) -> None:
    audience = _audience(organization)
    who = viewers(organization)

    assert _names(who.stranger, audience.event) == []
    url = reverse("api:event_attendee_list", kwargs={"event_id": audience.event.pk})
    assert who.anonymous.get(url).status_code == 401
    assert len(_names(client_for(audience.unlisted), audience.event)) == 3


# --- V2: food needs ---


def _state_food_needs(user: RevelUser) -> None:
    """One public and one private restriction and preference, stated by ``user``."""
    client = client_for(user)
    for food, note, public in (("Peanutqz", "Publicnoteqz", True), ("Shellfishqz", "Privatenoteqz", False)):
        body = {"food_item_name": food, "restriction_type": "allergy", "notes": note, "is_public": public}
        response = call(client, "POST", "create-dietary-restriction", body)
        assert response.status_code == 201, response.content
    for name, comment, public in (("Vegangqz", "Publiccommentqz", True), ("Halalqz", "Privatecommentqz", False)):
        preference, _ = DietaryPreference.objects.get_or_create(name=name)
        body = {"preference_id": str(preference.pk), "comment": comment, "is_public": public}
        response = call(client, "POST", "add-dietary-preference", body)
        assert response.status_code == 201, response.content


def _restriction(food: str, note: str) -> dict[str, t.Any]:
    return {"food_item": food, "severity": "allergy", "attendee_count": 1, "notes": [note]}


def _preference(name: str, comment: str) -> dict[str, t.Any]:
    return {"name": name, "attendee_count": 1, "comments": [comment]}


PUBLIC_NEEDS = {
    "restrictions": [_restriction("Peanutqz", "Publicnoteqz")],
    "preferences": [_preference("Vegangqz", "Publiccommentqz")],
}
NO_NEEDS: dict[str, list[t.Any]] = {"restrictions": [], "preferences": []}


def _needs(client: Client, event: Event) -> dict[str, list[t.Any]]:
    body = get(client, "event_dietary_summary", event_id=event.pk)
    return {
        "restrictions": sorted(body["restrictions"], key=lambda row: row["food_item"]),
        "preferences": sorted(body["preferences"], key=lambda row: row["name"]),
    }


def _eater(organization: Organization) -> Event:
    """An RSVP event attended by a person who stated food needs."""
    event = make_event(organization)
    eater = make_guest()
    _state_food_needs(eater)
    answer_yes(event, eater)
    return event


def test_v02_any_staff_see_public_and_private_rows(organization: Organization) -> None:
    event = _eater(organization)
    everything = {
        "restrictions": [
            _restriction("Peanutqz", "Publicnoteqz"),
            _restriction("Shellfishqz", "Privatenoteqz"),
        ],
        "preferences": [_preference("Halalqz", "Privatecommentqz"), _preference("Vegangqz", "Publiccommentqz")],
    }

    assert _needs(owner_of(organization), event) == everything
    assert _needs(client_for(staff_with(organization)), event) == everything


def test_v02_people_who_attend_see_the_public_rows_only(organization: Organization) -> None:
    event = _eater(organization)
    guest = person("coming")
    answer_yes(event, guest)
    ticket_event = make_event(organization, requires_ticket=True)
    eater, holder = make_guest(first_name="Otherfirst"), person("holder")
    tier = make_free_tier(ticket_event)
    _state_food_needs(eater)
    take_ticket(ticket_event, tier, eater)
    take_ticket(ticket_event, tier, holder)

    assert _needs(client_for(guest), event) == PUBLIC_NEEDS
    assert _needs(client_for(holder), ticket_event) == PUBLIC_NEEDS


def test_v02_everybody_else_gets_an_empty_summary(organization: Organization) -> None:
    event = _eater(organization)
    who = viewers(organization)
    said_maybe, said_no = person("maybe"), person("no")
    answer_yes(event, said_maybe, answer="maybe")
    answer_yes(event, said_no, answer="no")

    for client in (who.member, who.stranger, client_for(said_maybe), client_for(said_no)):
        assert _needs(client, event) == NO_NEEDS
    url = reverse("api:event_dietary_summary", kwargs={"event_id": event.pk})
    assert who.anonymous.get(url).status_code == 401
    assert _needs(who.owner, event) != NO_NEEDS


def test_v02_a_pending_or_cancelled_ticket_does_not_count(organization: Organization) -> None:
    event = make_event(organization, requires_ticket=True)
    free, offline = make_free_tier(event), make_tier(event, TicketTier.PaymentMethod.OFFLINE)
    eater, holder, unpaid = make_guest(), person("holder"), person("unpaid")
    _state_food_needs(eater)
    take_ticket(event, free, eater)
    take_ticket(event, free, holder)
    take_ticket(event, offline, unpaid)
    assert Ticket.objects.get(user=unpaid).status == Ticket.TicketStatus.PENDING
    assert _needs(client_for(holder), event) == PUBLIC_NEEDS
    assert _needs(client_for(unpaid), event) == NO_NEEDS

    ticket = Ticket.objects.get(user=holder)
    response = call(owner_of(organization), "POST", "cancel_ticket", event_id=event.pk, ticket_id=ticket.pk)
    assert response.status_code == 200, response.content
    assert _needs(client_for(holder), event) == NO_NEEDS


# --- V3 and V4: tickets ---


def test_v03_ticket_list_and_ticket_show_the_holder_and_the_billing_data(organization: Organization) -> None:
    make_stripe_ready(organization)
    event = make_event(organization, requires_ticket=True)
    tier = make_tier(event)
    guest = make_guest()
    billing = {
        "billing_name": "Billnameqz",
        "billing_address": "Billstreetqz 7",
        "billing_email": "billqz@example.com",
    }
    reservation = take_ticket(event, tier, guest, billing_info=billing)["reservation_id"]
    session = session_step(guest, reservation)
    assert session.status_code == 200, session.content
    ticket = Ticket.objects.get(user=guest)
    assert pay(ticket.payment.stripe_session_id, 1000).status_code == 200

    listed = get(owner_of(organization), "list_tickets", event_id=event.pk)["results"]
    one = get(owner_of(organization), "get_ticket", event_id=event.pk, ticket_id=ticket.pk)

    for row in (*listed, one):
        user = row["user"]
        shown = (user["first_name"], user["last_name"], user["preferred_name"], user["pronouns"], user["bio"])
        assert shown == ("Firstqz", "Lastqz", "Prefqz", "xe/qzm", "Bioqz about me")
        assert (user["email"], user["phone_number"], user["known"]) == (guest.email, guest.phone_number, True)
        snapshot = row["payment"]["buyer_billing_snapshot"]
        assert {key: snapshot[key] for key in billing} == billing
    assert len(listed) == 1


@pytest.mark.parametrize("url_name", ["list_tickets", "get_ticket"])
def test_v03_the_phone_needs_manage_members(organization: Organization, url_name: str) -> None:
    listed = _one_ticket(organization)
    kwargs = listed.url_kwargs if url_name == "get_ticket" else {"event_id": listed.url_kwargs["event_id"]}
    without = client_for(staff_with(organization, "manage_tickets"))
    with_it = client_for(staff_with(organization, "manage_tickets", "manage_members"))
    phone = stored(listed.holder, "phone_number")

    response = without.get(reverse(f"api:{url_name}", kwargs=kwargs))

    assert response.status_code == 200 and listed.holder.email in response.content.decode()
    phone.assert_absent(response.content.decode(), Group.HIDDEN)
    assert str(listed.holder.phone_number) in with_it.get(reverse(f"api:{url_name}", kwargs=kwargs)).content.decode()


def test_v03_a_holder_only_staff_added_shows_what_staff_typed(organization: Organization) -> None:
    event = make_event(organization, requires_ticket=True)
    guest = make_guest()
    ticket = Ticket.objects.create(
        event=event,
        tier=make_free_tier(event),
        user=guest,
        guest_name="Typedqz",
        status=Ticket.TicketStatus.ACTIVE,
        sale_source=TicketSaleSource.BOX_OFFICE_SALE,
    )
    profile = stored(guest, "first_name", "last_name", "preferred_name", "pronouns", "bio", "phone_number")
    client = owner_of(organization)

    for url_name, extra in (("list_tickets", {}), ("get_ticket", {"ticket_id": ticket.pk})):
        response = client.get(reverse(f"api:{url_name}", kwargs={"event_id": event.pk, **extra}))
        assert response.status_code == 200, response.content
        body = response.json()
        user = (body["results"][0] if url_name == "list_tickets" else body)["user"]
        assert (user["display_name"], user["email"], user["known"]) == ("Typedqz", guest.email, False)
        profile.assert_absent(response.content.decode(), Group.HIDDEN)


def _noted_ticket(organization: Organization) -> Listed:
    """A ticket whose holder has a private note of the organization."""
    listed = _one_ticket(organization)
    response = call(
        owner_of(organization),
        "PUT",
        "upsert_user_note",
        {"body": "Privnoteqz"},
        slug=organization.slug,
        user_id=listed.holder.pk,
    )
    assert response.status_code == 200, response.content
    return listed


def test_v04_the_private_note_needs_check_in_attendees(organization: Organization) -> None:
    listed = _noted_ticket(organization)
    note = Markers()
    note.add("private note", Group.HIDDEN, "Privnoteqz")
    note.confirm_stored("private note", "events.OrganizationUserNote", "body")
    door = client_for(staff_with(organization, "manage_tickets", "check_in_attendees"))
    office = client_for(staff_with(organization, "manage_tickets"))

    for client in (owner_of(organization), door):
        assert get(client, "get_ticket", **listed.url_kwargs)["private_note"] == "Privnoteqz"
    response = office.get(reverse("api:get_ticket", kwargs=listed.url_kwargs))
    assert response.status_code == 200 and response.json()["private_note"] is None
    note.assert_absent(response.content.decode(), Group.HIDDEN)
    url = reverse("api:list_tickets", kwargs={"event_id": listed.url_kwargs["event_id"]})
    tickets = owner_of(organization).get(url)
    assert tickets.status_code == 200 and listed.holder.email in tickets.content.decode()
    note.assert_absent(tickets.content.decode(), Group.HIDDEN)


def test_v04_an_app_never_gets_the_private_note(organization: Organization) -> None:
    listed = _noted_ticket(organization)
    owner = organization.owner
    application = OAuthApplication.objects.create(
        user=owner,
        name="Door App",
        client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
        authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
        redirect_uris="https://app.example.com/cb",
        allowed_scopes=sorted(SCOPES),
    )
    token = make_access_token(owner, application, " ".join(sorted(SCOPES)))
    app = Client(HTTP_AUTHORIZATION=f"Bearer {token}")

    response = app.get(reverse("api:get_ticket", kwargs=listed.url_kwargs))

    assert response.status_code == 200, response.content
    assert response.json()["user"]["email"] == listed.holder.email
    assert response.json()["private_note"] is None
    assert "Privnoteqz" not in response.content.decode()
    assert get(owner_of(organization), "get_ticket", **listed.url_kwargs)["private_note"] == "Privnoteqz"


# --- V5, V6, V15: what the lists show ---


SHOWN: list[t.Any] = [
    pytest.param(_rsvp_list, "list_rsvps", "note", "Rsvpnoteqz", id="v05-rsvps"),
    pytest.param(_one_rsvp, "get_rsvp", "note", "Rsvpnoteqz", id="v05-one-rsvp"),
    pytest.param(_invitation_list, "list_event_invitations", "custom_message", "Custommsgqz", id="v05-invitations"),
    pytest.param(_request_list, "list_invitation_requests", "message", "Requestmsgqz", id="v05-requests"),
    pytest.param(_waitlist, "list_waitlist", None, None, id="v05-waitlist"),
    pytest.param(_offer_list, "list_waitlist_offers", None, None, id="v06-offers"),
]


@pytest.mark.parametrize(("build", "url_name", "text_field", "text"), SHOWN)
def test_v05_v06_lists_show_name_email_and_message_and_no_phone(
    organization: Organization,
    build: t.Callable[[Organization], Listed],
    url_name: str,
    text_field: str | None,
    text: str | None,
) -> None:
    listed = build(organization)
    phone = stored(listed.holder, "phone_number")
    url = reverse(f"api:{url_name}", kwargs=listed.url_kwargs)

    response = owner_of(organization).get(url)

    assert response.status_code == 200, response.content
    body = response.json()
    rows = body["results"] if "results" in body else [body]
    assert len(rows) == 1
    user = rows[0]["user"]
    assert (user["first_name"], user["last_name"], user["email"]) == ("Firstqz", "Lastqz", listed.holder.email)
    if text_field:
        assert rows[0][text_field] == text
    phone.assert_absent(response.content.decode(), Group.HIDDEN)


def test_v05_a_pending_invitation_shows_the_invited_address(organization: Organization) -> None:
    listed = _pending_invitation_list(organization)

    body = get(owner_of(organization), "list_pending_invitations", **listed.url_kwargs)

    [row] = body["results"]
    assert (row["email"], row["custom_message"]) == (listed.holder.email, "Custommsgqz")


def test_v15_pass_holders_show_name_and_email_and_the_phone_needs_manage_members(organization: Organization) -> None:
    listed = _pass_holder_list(organization)
    phone = stored(listed.holder, "phone_number")
    who: Viewers = viewers(organization, "edit_event_series")
    with_it = client_for(staff_with(organization, "edit_event_series", "manage_members"))
    url = reverse("api:list_series_pass_holders", kwargs=listed.url_kwargs)
    number = listed.holder.phone_number

    for client, expected in ((who.owner, number), (with_it, number), (who.allowed, None)):
        response = client.get(url)
        assert response.status_code == 200, response.content
        [row] = response.json()["results"]
        user = row["user"]
        assert (user["first_name"], user["last_name"], user["email"]) == ("Firstqz", "Lastqz", listed.holder.email)
        assert user["phone_number"] == expected
    phone.assert_absent(who.allowed.get(url).content.decode(), Group.HIDDEN)
