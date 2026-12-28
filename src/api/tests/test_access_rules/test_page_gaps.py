"""Rules of the access page that no other file of this suite tests."""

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
    buy_pass,
    claim,
    confirm_from_email,
    guest_buy,
    guest_rsvp,
    join_waitlist,
    places,
    rsvp,
)
from api.tests.helpers.http import mailed_token
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person, staff_with
from events.models import Event, OrganizationMember, Ticket

pytestmark = pytest.mark.django_db

GUEST = "gwen@example.com"
_ROLES = pytest.mark.parametrize("role", ["owner", "staff"])
_Status = OrganizationMember.MembershipStatus


def _actor(organizer: Organizer, role: str) -> RevelUser:
    return organizer.owner if role == "owner" else staff_with(organizer.organization)


# ---- owner and staff answer for themselves ----


@_ROLES
@pytest.mark.parametrize("rule", ["members_only", "private", "questionnaire", "profile", "deadline", "draft", "closed"])
def test_owner_and_staff_rsvp_without_admission_rules(organizer: Organizer, role: str, rule: str) -> None:
    """The owner and staff say yes where another person is refused."""
    fields: dict[str, dict[str, t.Any]] = {
        "members_only": {"event_type": "members-only"},
        "private": {"event_type": "private"},
        "profile": {"requires_full_profile": True},
    }
    event = organizer.event(**fields.get(rule, {}))
    if rule == "questionnaire":
        organizer.questionnaire(event)
    if rule == "deadline":
        Event.objects.filter(pk=event.pk).update(rsvp_before=timezone.now() - timedelta(hours=1))
    if rule in ("draft", "closed"):
        organizer.set_status(event, rule)
    stranger, actor = person("stranger"), _actor(organizer, role)

    assert rsvp(stranger, event).status_code in (400, 404)
    assert_no_place(stranger, event)

    assert_accepted(rsvp(actor, event))
    assert places(actor, event) == (0, 1)


@_ROLES
def test_a_full_event_refuses_the_yes_of_the_owner_and_staff(organizer: Organizer, role: str) -> None:
    """The maximum counts for them too."""
    event, roomy = organizer.event(max_attendees=1), organizer.event(max_attendees=2)
    first, actor = person("first"), _actor(organizer, role)
    for each in (event, roomy):
        assert_accepted(rsvp(first, each))

    assert_refused(rsvp(actor, event), "event_is_full")
    assert_no_place(actor, event)

    assert_accepted(rsvp(actor, roomy))


@_ROLES
@pytest.mark.parametrize("status", ["draft", "closed"])
def test_owner_and_staff_buy_for_a_draft_or_closed_event(organizer: Organizer, role: str, status: str) -> None:
    """Another person cannot buy a ticket then."""
    event = organizer.event(requires_ticket=True)
    tier = organizer.tier(event)
    organizer.set_status(event, status)
    stranger, actor = person("stranger"), _actor(organizer, role)

    assert buy(stranger, tier).status_code in (400, 404)
    assert_no_place(stranger, event)

    assert_accepted(buy(actor, tier))
    assert_active_tickets(actor, event)


# ---- the name check at an event ----


def _ban_name(organizer: Organizer) -> None:
    payload = {"first_name": "Marlowe", "last_name": "Quillfeather", "reason": "House rules"}
    organizer.do("POST", "create_blacklist_entry", payload, slug=organizer.slug)


@pytest.mark.parametrize("way", ["personal", "link"])
def test_an_event_invitation_does_not_skip_the_name_check(organizer: Organizer, way: str) -> None:
    """An invited person with a similar name asks for verification first. An active member does not."""
    _ban_name(organizer)
    event = organizer.event(event_type="private")
    similar = person("similar", first_name="Marlow", last_name="Quillfeather")
    member = person("member", first_name="Marlow", last_name="Quillfeather")
    other = person("other")
    organizer.add_member(member)
    for each in (similar, member, other):
        if way == "personal":
            organizer.invite(event, each.email)
        else:
            assert_accepted(claim(each, organizer.link(event)))

    assert_refused(rsvp(similar, event), "verification_required", "request_whitelist")
    assert_no_place(similar, event)

    for each in (member, other):
        assert_accepted(rsvp(each, event))


# ---- members ----


@pytest.mark.parametrize("status", [_Status.PAUSED, _Status.CANCELLED, _Status.AWAITING_PAYMENT])
@pytest.mark.parametrize("buyers", ["public", "non_members"])
def test_a_member_who_is_not_active_buys_like_a_non_member(organizer: Organizer, status: str, buyers: str) -> None:
    """They buy the tickets for everybody and for non-members, not the members' tickets."""
    event = organizer.event(requires_ticket=True)
    open_tier = organizer.tier(event, name="Open", purchasable_by=buyers)
    members_tier = organizer.tier(event, name="Members", purchasable_by="members")
    user = person("paul")
    member = organizer.add_member(user)
    OrganizationMember.objects.filter(pk=member.pk).update(status=status)

    assert buy(user, members_tier).status_code == 403
    assert_no_place(user, event)

    assert_accepted(buy(user, open_tier))
    assert_active_tickets(user, event)


def test_no_membership_needed_does_not_open_a_tier_for_one_level(organizer: Organizer) -> None:
    """The invitation opens the members-only event, not the ticket for one membership level."""
    level = organizer.membership_tier("Gold")
    event = organizer.event(requires_ticket=True, event_type="members-only")
    gold = organizer.tier(
        event, name="Gold", purchasable_by="members", restricted_to_membership_tiers_ids=[str(level.pk)]
    )
    plain = organizer.tier(event, name="Plain")
    guest = person("ingrid")
    organizer.invite(event, guest.email, waives_membership_required=True)

    assert buy(guest, gold).status_code == 403
    assert_no_place(guest, event)

    assert_accepted(buy(guest, plain))
    assert_active_tickets(guest, event)


# ---- a yes that becomes no, limits and offers ----


def test_a_signed_in_person_can_say_no_after_the_deadline(organizer: Organizer) -> None:
    """The deadline stops a new yes, not a no from a person who said yes."""
    event = organizer.event()
    ana, late = person("ana"), person("late")
    assert_accepted(rsvp(ana, event))
    Event.objects.filter(pk=event.pk).update(rsvp_before=timezone.now() - timedelta(hours=1))

    assert rsvp(late, event).status_code == 400
    assert_accepted(rsvp(ana, event, "no"))
    assert_no_place(ana, event)


@pytest.mark.parametrize("count", [1, 2])
def test_an_offer_holds_when_the_maximum_is_lowered(organizer: Organizer, count: int) -> None:
    """The person with the offer still gets one ticket, and only one."""
    event = organizer.event(requires_ticket=True, max_attendees=2, max_tickets_per_user=None)
    tier = organizer.tier(event)
    stays, leaves, waiter, stranger = (person(name) for name in ("stays", "leaves", "waiter", "stranger"))
    for each in (stays, leaves):
        assert_accepted(buy(each, tier))
    organizer.open_waitlist(event)
    assert_accepted(join_waitlist(waiter, event))
    ticket = Ticket.objects.get(user=leaves, event=event)
    organizer.do("POST", "cancel_ticket", event_id=event.pk, ticket_id=ticket.pk)
    organizer.do("PUT", "edit_event", {"max_attendees": 1}, event_id=event.pk)
    event.refresh_from_db()
    assert event.max_attendees == 1

    assert buy(stranger, tier).status_code == 400
    response = buy(waiter, tier, count)

    if count == 1:
        assert_accepted(response)
        assert_active_tickets(waiter, event)
    else:
        assert response.status_code == 429, response.content
        assert_no_place(waiter, event)


# ---- guests ----


def test_a_guest_cannot_buy_for_a_cancelled_event(organizer: Organizer) -> None:
    """The refusal leaves no trace, and another event sells."""
    cancelled, running = (organizer.event(requires_ticket=True, can_attend_without_login=True) for _ in range(2))
    cancelled_tier, running_tier = organizer.tier(cancelled), organizer.tier(running)
    organizer.set_status(cancelled, "cancelled")

    assert guest_buy(GUEST, cancelled_tier).status_code == 404
    assert_guest_left_no_trace(GUEST, cancelled)

    assert_accepted(guest_buy(GUEST, running_tier))
    assert_accepted(confirm_from_email(GUEST))
    assert_active_tickets(GUEST, running)


def test_a_guest_with_a_similar_name_is_refused(organizer: Organizer) -> None:
    """The name check holds for a person without an account."""
    payload = {"first_name": "Gwen", "last_name": "Guestwright", "reason": "House rules"}
    event = organizer.event(can_attend_without_login=True)
    assert_accepted(guest_rsvp("early@example.com", event))
    organizer.do("POST", "create_blacklist_entry", payload, slug=organizer.slug)

    assert guest_rsvp(GUEST, event).status_code == 400
    assert_guest_left_no_trace(GUEST, event)


# ---- free ticket ----


def test_a_free_ticket_invitation_does_not_make_a_pass_free(organizer: Organizer) -> None:
    """The invitation makes one ticket free. A pass keeps its price."""
    series = organizer.series()
    tiers = []
    ana = person("ana")
    for _ in range(2):
        event = organizer.event(requires_ticket=True, event_series_id=str(series.pk))
        tiers.append(organizer.tier(event, payment_method="offline", price="25"))
        organizer.invite(event, ana.email, waives_purchase=True)
    priced = organizer.series_pass(series, tiers, price="40", payment_method="offline")

    assert_accepted(buy_pass(ana, priced))
    states = Ticket.objects.filter(user=ana).values_list("status", flat=True)
    assert set(states) == {Ticket.TicketStatus.PENDING}


# ---- register ----


def test_a_register_entry_does_not_link_an_account_that_is_verified_already(organizer: Organizer) -> None:
    """The link happens when an email address is verified. For an older account, staff send the invitation."""
    vera, rita = person("vera"), person("rita", email_verified=False)
    level = organizer.membership_tier("Regular")
    for user in (vera, rita):
        payload = {
            "full_name": "Somebody",
            "email": user.email,
            "tier_id": str(level.pk),
            "valid_from": (timezone.now() - timedelta(days=1)).isoformat(),
        }
        organizer.do("POST", "create_member_register_record", payload, slug=organizer.slug)

    assert_accepted(act(None, "POST", "resend-verification-email", {"email": rita.email}))
    assert_accepted(act(None, "POST", "verify-email", {"token": mailed_token(rita.email)}))

    assert list(OrganizationMember.objects.values_list("user_id", flat=True)) == [rita.pk]
