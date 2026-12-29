"""Banned people and the name check: what each way in answers, and what staff see.

"Banned" is a blacklist entry or the status "banned" on the member page.
"""

import typing as t
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import (
    act,
    assert_accepted,
    assert_active_tickets,
    assert_guest_left_no_trace,
    assert_no_place,
    assert_refused,
    buy,
    claim,
    confirm_from_email,
    guest_buy,
    guest_rsvp,
    join_waitlist,
    places,
    rsvp,
)
from api.tests.helpers.organizer import Hall, Organizer
from api.tests.helpers.viewers import person
from events.models import (
    Event,
    EventRSVP,
    EventToken,
    EventWaitList,
    OrganizationMember,
    OrganizationStaff,
    OrganizationToken,
    Ticket,
    TicketTier,
    WaitlistOffer,
)

pytestmark = pytest.mark.django_db

_BY_ENTRY = ["blacklist", "member_page"]
_OFFER_PENDING = WaitlistOffer.WaitlistOfferStatus.PENDING


def _ban(organizer: Organizer, user: RevelUser, how: str) -> None:
    """Ban a person with an account: by email, by account, or on the member page."""
    if how == "blacklist":
        organizer.ban(user.email)
    elif how == "account":
        payload = {"user_id": str(user.pk), "reason": "House rules"}
        organizer.do("POST", "create_blacklist_entry", payload, slug=organizer.slug)
    else:
        if not OrganizationMember.objects.filter(organization=organizer.organization, user=user).exists():
            organizer.add_member(user)
        organizer.set_member(user, status="banned")


def _ticketed(organizer: Organizer, **event_fields: t.Any) -> TicketTier:
    """A ticketed event with one free tier and no limit for each person."""
    event = organizer.event(requires_ticket=True, max_tickets_per_user=None, **event_fields)
    return organizer.tier(event)


def _ticket_of(user: RevelUser, tier: TicketTier) -> Ticket:
    assert_accepted(buy(user, tier))
    return Ticket.objects.get(user=user, event=tier.event_id)


def _event_page(user: RevelUser, event: Event) -> int:
    return int(act(user, "GET", "get_event", event_id=event.pk).status_code)


# ---- what a banned person can still do ----


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a12_banned_ticket_holder_buys_no_more(organizer: Organizer, how: str) -> None:
    """A banned person who holds a ticket still sees the event, but cannot buy, wait or RSVP."""
    tier = _ticketed(organizer, max_attendees=3, waitlist_open=True)
    banned, other = person("ana"), person("ben")
    for user in (banned, other):
        _ticket_of(user, tier)
    _ban(organizer, banned, how)

    assert _event_page(banned, tier.event) == 200
    assert_refused(buy(banned, tier), "blacklisted")
    assert_active_tickets(banned, tier.event, 1)
    assert_accepted(buy(other, tier))
    assert_active_tickets(other, tier.event, 2)

    # The event is full now.
    assert_refused(join_waitlist(banned, tier.event), "blacklisted")
    assert not EventWaitList.objects.filter(event=tier.event, user=banned).exists()
    assert_accepted(join_waitlist(person("cleo"), tier.event))

    # An RSVP needs an event without tickets. No route turns them off after creation, so write it directly.
    Event.objects.filter(pk=tier.event_id).update(requires_ticket=False, max_attendees=0)
    tier.event.refresh_from_db()
    assert_refused(rsvp(banned, tier.event), "blacklisted")
    assert places(banned, tier.event) == (1, 0)
    assert_accepted(rsvp(other, tier.event))


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a13_banned_person_without_a_ticket_finds_no_event(organizer: Organizer, how: str) -> None:
    """A banned person without a ticket gets "not found" for the event and for the checkout."""
    tier = _ticketed(organizer)
    banned, other = person("ana"), person("ben")
    assert _event_page(banned, tier.event) == 200
    _ban(organizer, banned, how)

    assert _event_page(banned, tier.event) == 404
    assert buy(banned, tier).status_code == 404
    assert_no_place(banned, tier.event)
    assert _event_page(other, tier.event) == 200
    assert_accepted(buy(other, tier))


@pytest.mark.parametrize("how", ["blacklist", "account", "member_page"])
def test_a32_banned_person_cannot_check_out(organizer: Organizer, how: str) -> None:
    """A ban by email, by account or on the member page refuses the checkout."""
    tier = _ticketed(organizer)
    banned, other = person("ana"), person("ben")
    for user in (banned, other):
        _ticket_of(user, tier)
    _ban(organizer, banned, how)

    assert_refused(buy(banned, tier), "blacklisted")
    assert_active_tickets(banned, tier.event, 1)
    assert_accepted(buy(other, tier))


def test_a32_banned_email_cannot_check_out_as_a_guest(organizer: Organizer) -> None:
    """A guest with a banned email address is refused at once."""
    tier = _ticketed(organizer, can_attend_without_login=True)
    banned, other = "banned-guest@example.com", "welcome-guest@example.com"
    organizer.ban(banned)

    assert_refused(guest_buy(banned, tier), "blacklisted")
    assert_guest_left_no_trace(banned, tier.event)
    assert_accepted(guest_buy(other, tier))
    assert_accepted(confirm_from_email(other))
    assert_active_tickets(other, tier.event)


# ---- the name check ----


def _ban_name(organizer: Organizer, first_name: str, last_name: str) -> None:
    """Put a name, without any address, on the blacklist."""
    payload = {"first_name": first_name, "last_name": last_name, "reason": "House rules"}
    organizer.do("POST", "create_blacklist_entry", payload, slug=organizer.slug)


def _namesake_and_stranger(organizer: Organizer) -> tuple[RevelUser, RevelUser]:
    """A person whose name is similar to a blacklisted name, and a person with a clearly different one."""
    _ban_name(organizer, "Zebulon", "Quakenbush")
    namesake = person("zeb", first_name="Zebulon", last_name="Quackenbush")
    stranger = person("ola", first_name="Olamide", last_name="Ferreira")
    return namesake, stranger


def _approve_name(organizer: Organizer, user: RevelUser) -> None:
    """The person asks for verification and staff approve it."""
    asked = act(user, "POST", "create_whitelist_request", {"message": "It is me"}, slug=organizer.slug)
    assert asked.status_code == 201, asked.content
    approved = act(
        organizer.owner, "POST", "approve_whitelist_request", slug=organizer.slug, request_id=asked.json()["id"]
    )
    assert approved.status_code == 204, approved.content


@pytest.mark.parametrize("step", ["rsvp", "checkout"])
def test_a33_similar_name_must_be_verified_first(organizer: Organizer, step: str) -> None:
    """A name like a blacklisted one asks for verification. After the approval the person gets in."""
    tier = _ticketed(organizer) if step == "checkout" else None
    event = tier.event if tier else organizer.event()
    namesake, stranger = _namesake_and_stranger(organizer)

    def join(user: RevelUser) -> t.Any:
        return buy(user, tier) if tier else rsvp(user, event)

    assert_refused(join(namesake), "verification_required", "request_whitelist")
    assert_no_place(namesake, event)
    assert_accepted(join(stranger))

    _approve_name(organizer, namesake)

    assert_accepted(join(namesake))
    assert places(namesake, event) == ((1, 0) if tier else (0, 1))


def _open_link(organizer: Organizer, **grants: t.Any) -> str:
    """A link to the organization that anyone may use; return its code."""
    level = organizer.membership_tier(f"Linked {OrganizationToken.objects.count()}")
    payload = {"max_uses": 5, "grants_membership": True, "membership_tier_id": str(level.pk), **grants}
    return str(organizer.do("POST", "create_organization_token", payload, slug=organizer.slug)["id"])


def _claim_organization(user: RevelUser, code: str) -> t.Any:
    return act(user, "POST", "organization_claim_invitation", token=code)


def _assert_name_check(response: t.Any) -> None:
    """The membership side of the name check."""
    assert_refused(response, "requires_verification", "requires_invitation")


def _is_member(organizer: Organizer, user: RevelUser) -> bool:
    return OrganizationMember.objects.filter(organization=organizer.organization, user=user).exists()


def test_a34_refused_open_link_does_not_clear_the_name_check(organizer: Organizer) -> None:
    """A refused membership link keeps its use, and the event still asks for verification."""
    event = organizer.event()
    namesake, stranger = _namesake_and_stranger(organizer)
    code = _open_link(organizer)

    _assert_name_check(_claim_organization(namesake, code))
    assert OrganizationToken.objects.get(pk=code).uses == 0
    assert not _is_member(organizer, namesake)
    assert_refused(rsvp(namesake, event), "verification_required", "request_whitelist")
    assert_no_place(namesake, event)

    assert_accepted(_claim_organization(stranger, code))
    assert OrganizationToken.objects.get(pk=code).uses == 1
    assert _is_member(organizer, stranger)
    assert_accepted(rsvp(stranger, event))


@pytest.mark.parametrize("kind", ["personal", "staff"])
def test_a104_personal_and_staff_links_need_no_name_check(organizer: Organizer, kind: str) -> None:
    """A personal invitation or a staff link lets a person with a similar name join."""
    event = organizer.event()
    namesake, _ = _namesake_and_stranger(organizer)
    _assert_name_check(_claim_organization(namesake, _open_link(organizer)))
    assert not _is_member(organizer, namesake)

    if kind == "staff":
        code = _open_link(organizer, grants_staff_status=True, max_uses=1)
    else:
        # Staff can invite a person who is known to the organization.
        EventRSVP.objects.create(event=event, user=namesake, status=EventRSVP.RsvpStatus.NO)
        level = organizer.membership_tier("Invited")
        payload = {"user_id": str(namesake.pk), "tier_id": str(level.pk)}
        code = organizer.do("POST", "create_member_invitation", payload, slug=organizer.slug)["id"]

    assert_accepted(_claim_organization(namesake, code))

    assert _is_member(organizer, namesake)
    staff = OrganizationStaff.objects.filter(organization=organizer.organization, user=namesake).exists()
    assert staff is (kind == "staff")


# ---- event links ----


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a35_banned_person_cannot_claim_an_event_link(organizer: Organizer, how: str) -> None:
    """A banned person's claim is refused and the link keeps its use."""
    tier = _ticketed(organizer, visibility="private", event_type="private")
    code = organizer.link(tier.event, uses=1)
    banned, other = person("ana"), person("ben")
    _ban(organizer, banned, how)

    refused = claim(banned, code)

    assert refused.status_code == 400, refused.content
    assert refused.json()["message"] == "The token is invalid or expired."
    assert EventToken.objects.get(pk=code).uses == 0
    assert_accepted(claim(other, code))
    assert EventToken.objects.get(pk=code).uses == 1
    assert_accepted(buy(other, tier))
    assert_active_tickets(other, tier.event)


def test_a35_banned_email_cannot_use_an_event_link_as_a_guest(organizer: Organizer) -> None:
    """A banned guest is refused with the link and the link keeps its use."""
    event = organizer.event(event_type="private", can_attend_without_login=True)
    code = organizer.link(event, uses=1)
    banned, other = "banned-guest@example.com", "welcome-guest@example.com"
    organizer.ban(banned)

    assert_refused(guest_rsvp(banned, event, link=code), "blacklisted")
    assert_guest_left_no_trace(banned, event)
    assert EventToken.objects.get(pk=code).uses == 0
    assert_accepted(guest_rsvp(other, event, link=code))
    assert_accepted(confirm_from_email(other))
    assert places(other, event) == (0, 1)


# ---- the waitlist and a yes that was given before ----


def _full_evening(organizer: Organizer, holder: RevelUser) -> Event:
    """An RSVP event with one place, which ``holder`` has, and an open waitlist."""
    event = organizer.event(max_attendees=1)
    organizer.open_waitlist(event)
    assert_accepted(rsvp(holder, event))
    return event


def _has_offer(user: RevelUser, event: Event) -> bool:
    return WaitlistOffer.objects.filter(event=event, user=user, status=_OFFER_PENDING).exists()


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a36_ban_moves_the_waitlist_offer_to_the_next_person(organizer: Organizer, how: str) -> None:
    """A ban ends the offer of a waiting person, and the next person can say yes."""
    holder, first, second = person("hal"), person("ana"), person("ben")
    event = _full_evening(organizer, holder)
    assert_accepted(join_waitlist(first, event))
    assert_accepted(join_waitlist(second, event))
    assert_accepted(rsvp(holder, event, "no"))
    assert _has_offer(first, event)
    assert rsvp(second, event).status_code == 400
    assert_no_place(second, event)

    _ban(organizer, first, how)

    assert list(EventWaitList.objects.filter(event=event).values_list("user_id", flat=True)) == [second.pk]
    assert not _has_offer(first, event)
    assert _has_offer(second, event)
    assert rsvp(first, event).status_code == 404
    assert_no_place(first, event)
    assert_accepted(rsvp(second, event))
    assert places(second, event) == (0, 1)


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a38_ban_ends_a_yes_and_the_place_goes_to_the_next_person(organizer: Organizer, how: str) -> None:
    """A ban ends the yes of a person on a full event, and the next person gets the place."""
    banned, next_person = person("ana"), person("ben")
    event = _full_evening(organizer, banned)
    assert_accepted(join_waitlist(next_person, event))
    assert places(banned, event) == (0, 1)
    assert not _has_offer(next_person, event)

    _ban(organizer, banned, how)

    assert places(banned, event) == (0, 0)
    assert _has_offer(next_person, event)


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a38_ban_leaves_the_tickets_of_a_person(organizer: Organizer, how: str) -> None:
    """A banned ticket holder keeps the active ticket."""
    tier = _ticketed(organizer, max_attendees=1)
    holder = person("ana")
    _ticket_of(holder, tier)

    _ban(organizer, holder, how)

    assert_active_tickets(holder, tier.event)


# ---- what staff see ----


def _check_in(organizer: Organizer, ticket: Ticket) -> dict[str, t.Any]:
    """Staff scan the ticket at the door."""
    body = organizer.do("POST", "check_in_ticket", event_id=ticket.event_id, code=str(ticket.pk))
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.CHECKED_IN
    return body


def _open_the_door(event: Event) -> None:
    now = timezone.now()
    Event.objects.filter(pk=event.pk).update(
        check_in_starts_at=now - timedelta(hours=1), check_in_ends_at=now + timedelta(hours=1)
    )


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a37_door_check_in_warns_about_a_holder_banned_after_buying(organizer: Organizer, how: str) -> None:
    """A person banned after buying can be checked in, and staff see a warning."""
    tier = _ticketed(organizer)
    banned, other = person("ana"), person("ben")
    banned_ticket, other_ticket = _ticket_of(banned, tier), _ticket_of(other, tier)
    _ban(organizer, banned, how)
    _open_the_door(tier.event)

    assert _check_in(organizer, banned_ticket)["holder_banned"] is True
    assert _check_in(organizer, other_ticket)["holder_banned"] is False


def _seated_event(organizer: Organizer, **event_fields: t.Any) -> tuple[Event, Hall]:
    """A ticketed event in a hall with seats."""
    hall = organizer.hall()
    return organizer.event(requires_ticket=True, venue_id=hall.venue_id, **event_fields), hall


def _sell(organizer: Organizer, tier: TicketTier, seat_id: str, email: str, **names: str) -> dict[str, t.Any]:
    """Staff sell a seat at the box office."""
    payload = {"seat_id": seat_id, "tier_id": str(tier.pk), "payment_method": "at_the_door", "email": email, **names}
    return organizer.do("POST", "event_seating_sell", payload, event_id=tier.event_id)


@pytest.mark.parametrize("how", ["email_without_account", "blacklist", "member_page"])
def test_a39_box_office_sells_to_a_banned_email_and_warns(organizer: Organizer, how: str) -> None:
    """Staff can sell a seat to a banned email address, and they see a warning."""
    event, hall = _seated_event(organizer)
    tier = organizer.tier(event, payment_method="at_the_door", price="10")
    if how == "email_without_account":
        banned_email = "walk-in@example.com"
        organizer.ban(banned_email)
    else:
        banned = person("ana")
        banned_email = banned.email
        _ban(organizer, banned, how)

    sold = _sell(organizer, tier, hall.seat_ids[0], banned_email)
    other = _sell(organizer, tier, hall.seat_ids[1], "someone-else@example.com")

    assert (sold["holder_banned"], other["holder_banned"]) == (True, False)
    assert_active_tickets(banned_email, event)


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_e3_staff_record_a_yes_for_a_banned_person_and_see_a_warning(organizer: Organizer, how: str) -> None:
    """Staff can record a yes for a banned person, and the answer says that the person is banned."""
    event = organizer.event()
    banned, other = person("ana"), person("ben")
    for user in (banned, other):
        assert_accepted(rsvp(user, event, "maybe"))
    _ban(organizer, banned, how)

    def record(user: RevelUser) -> dict[str, t.Any]:
        payload = {"user_id": str(user.pk), "status": "yes"}
        return organizer.do("POST", "create_rsvp", payload, event_id=event.pk)

    assert record(banned)["holder_banned"] is True
    assert record(other)["holder_banned"] is False
    assert places(banned, event) == (0, 1)


@pytest.mark.parametrize(
    ("entry", "known", "warned"), [("email", False, True), ("phone", False, False), ("phone", True, True)]
)
def test_e4_door_warns_about_an_unknown_holder_only_by_email(
    organizer: Organizer, entry: str, known: bool, warned: bool
) -> None:
    """For a person the organization does not know, only a blacklisted email address gives the warning."""
    event, hall = _seated_event(organizer)
    tier = organizer.tier(event, payment_method="at_the_door", price="10")
    phone = "+43660111222"
    holder = person("zoe", phone_number=phone)
    sold = _sell(organizer, tier, hall.seat_ids[0], holder.email)
    if known:  # an own answer to another event makes the person known
        assert_accepted(rsvp(holder, organizer.event()))
    if entry == "email":
        organizer.ban(holder.email)
    else:
        ban = {"phone_number": phone, "reason": "House rules"}
        organizer.do("POST", "create_blacklist_entry", ban, slug=organizer.slug)
    _open_the_door(event)

    assert _check_in(organizer, Ticket.objects.get(pk=sold["id"]))["holder_banned"] is warned


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a89_banned_person_gets_a_seat_hold_but_no_ticket(organizer: Organizer, how: str) -> None:
    """A banned person with an old cancelled ticket can hold a seat, and the checkout refuses."""
    event, hall = _seated_event(organizer, max_tickets_per_user=None)
    free = organizer.tier(event, name="Standing")
    seated = organizer.tier(event, name="Seated", seat_assignment_mode="user_choice", sector_id=hall.sector_id)
    banned, other = person("ana"), person("ben")
    for user in (banned, other):
        old = _ticket_of(user, free)
        Ticket.objects.filter(pk=old.pk).update(status=Ticket.TicketStatus.CANCELLED)
    _ban(organizer, banned, how)

    def hold_and_buy(user: RevelUser, seat_id: str) -> t.Any:
        held = assert_accepted(act(user, "POST", "event_seating_hold", {"seat_ids": [seat_id]}, event_id=event.pk))
        assert held["held_seat_ids"] == [seat_id]
        return buy(user, seated, tickets=[{"guest_name": user.first_name, "seat_id": seat_id}])

    assert_refused(hold_and_buy(banned, hall.seat_ids[0]), "blacklisted")
    assert_no_place(banned, event)
    assert_accepted(hold_and_buy(other, hall.seat_ids[1]))
    assert places(other, event) == (1, 0)


@pytest.mark.parametrize("how", _BY_ENTRY)
def test_a101_banned_staff_member_is_treated_like_any_banned_person(organizer: Organizer, how: str) -> None:
    """A ban by the owner ends the staff role, and the checkout then refuses."""
    tier = _ticketed(organizer)
    staff, colleague = person("sam"), person("col")
    for user in (staff, colleague):
        organizer.add_member(user)
        OrganizationStaff.objects.create(organization=organizer.organization, user=user)
        _ticket_of(user, tier)

    _ban(organizer, staff, how)

    assert not OrganizationStaff.objects.filter(organization=organizer.organization, user=staff).exists()
    assert_refused(buy(staff, tier), "blacklisted")
    assert_active_tickets(staff, tier.event, 1)
    assert_accepted(buy(colleague, tier))
    assert_active_tickets(colleague, tier.event, 2)
