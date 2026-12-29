"""Rules of the access page that no other file of this suite tests."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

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
from events.models import Event, HeldSeriesPass, OrganizationMember, Ticket, TicketTier, WaitlistOffer
from notifications.enums import NotificationType
from notifications.models import Notification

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
    staff = staff_with(organizer.organization)
    RevelUser.objects.filter(pk__in=[staff.pk, organizer.owner.pk]).update(
        first_name="Marlow", last_name="Quillfeather"
    )
    for each in (similar, member, other):
        if way == "personal":
            organizer.invite(event, each.email)
        else:
            assert_accepted(claim(each, organizer.link(event)))

    assert_refused(rsvp(similar, event), "verification_required", "request_whitelist")
    assert_no_place(similar, event)

    for each in (member, other, staff, organizer.owner):
        each.refresh_from_db()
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
        event, name="Gold", purchasable_by="invited_and_members", restricted_to_membership_tiers_ids=[str(level.pk)]
    )
    plain = organizer.tier(event, name="Plain")
    guest = person("ingrid")
    organizer.invite(event, guest.email, waives_membership_required=True)

    assert_refused(buy(guest, gold), "membership_tier_required", "upgrade_membership")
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
    assert HeldSeriesPass.objects.get(user=ana).price_paid == Decimal("40")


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


# ---- who can open the page ----


def _opens(user: RevelUser | None, event: Event) -> bool:
    response = act(user, "GET", "get_event", event_id=event.pk)
    assert response.status_code in (200, 404), response.content
    return bool(response.status_code == 200)


@pytest.mark.parametrize(
    ("visibility", "stranger", "member"),
    [
        ("public", True, True),
        ("unlisted", True, True),
        ("members-only", False, True),
        ("private", False, False),
        ("staff-only", False, False),
    ],
)
def test_the_visibility_says_who_opens_the_page(
    organizer: Organizer, visibility: str, stranger: bool, member: bool
) -> None:
    """The event type is public each time: only the visibility decides."""
    event = organizer.event(visibility=visibility)
    active, paused, invited = person("active"), person("paused"), person("invited")
    organizer.add_member(active)
    organizer.add_member(paused)
    organizer.set_member(paused, status="paused")
    organizer.invite(event, invited.email)

    assert _opens(None, event) is stranger
    assert _opens(person("stranger"), event) is stranger
    assert _opens(active, event) is member
    assert _opens(paused, event) is member
    for user in (invited, staff_with(organizer.organization), organizer.owner):
        assert _opens(user, event)
    listed = act(None, "GET", "list_events").json()["results"]
    assert (str(event.pk) in [row["id"] for row in listed]) is (visibility == "public")


def test_only_the_owner_and_staff_open_a_draft(organizer: Organizer) -> None:
    """An invitation does not open a draft."""
    event = organizer.event(status="draft")
    invited = person("invited")
    organizer.invite(event, invited.email)

    assert not _opens(invited, event)
    assert _opens(staff_with(organizer.organization), event)
    assert _opens(organizer.owner, event)
    organizer.set_status(event, "open")
    assert _opens(invited, event)


def test_a_yes_can_become_no_on_a_closed_event(organizer: Organizer) -> None:
    """A closed event takes no new yes, but a person with a yes can give it back."""
    event = organizer.event()
    ana, late = person("ana"), person("late")
    assert_accepted(rsvp(ana, event))
    organizer.set_status(event, "closed")

    assert rsvp(late, event).status_code == 400
    assert_accepted(rsvp(ana, event, "no"))
    assert_no_place(ana, event)


def test_an_invitation_does_not_replace_the_full_profile(organizer: Organizer) -> None:
    """Not even with every extra permission."""
    gated, plain = organizer.event(requires_full_profile=True), organizer.event()
    ana = person("ana")
    for event in (gated, plain):
        organizer.invite(
            event,
            ana.email,
            waives_questionnaire=True,
            waives_membership_required=True,
            waives_purchase=True,
            waives_rsvp_deadline=True,
            waives_apply_deadline=True,
            overrides_max_attendees=True,
        )

    assert_refused(rsvp(ana, gated), "requires_full_profile", "complete_profile")
    assert_no_place(ana, gated)
    assert_accepted(rsvp(ana, plain))


# ---- the waitlist without a time window, and passes ----


def test_without_a_time_window_the_free_place_is_not_kept(organizer: Organizer) -> None:
    """The people on the waitlist are told, there is no offer, and anybody can take the place."""
    event = organizer.event(max_attendees=1)
    holder, waiter, stranger = person("holder"), person("waiter"), person("stranger")
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event, waitlist_time_window=None)
    assert_accepted(join_waitlist(waiter, event))

    assert_accepted(rsvp(holder, event, "no"))

    assert not WaitlistOffer.objects.filter(event=event).exists()
    notices = Notification.objects.filter(notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE)
    assert list(notices.values_list("user_id", flat=True)) == [waiter.pk]
    assert_accepted(rsvp(stranger, event))


@pytest.mark.parametrize(("lottery", "batch", "drawn"), [(True, 1, True), (True, 0, False), (False, 1, False)])
def test_a_lottery_draws_the_person_who_gets_the_offer(
    organizer: Organizer, lottery: bool, batch: int, drawn: bool
) -> None:
    """Without a lottery and a number of people, the first person gets it. The draw always picks the last one here."""
    event = organizer.event(max_attendees=1)
    holder, first, last = person("holder"), person("first"), person("last")
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event, waitlist_lottery_mode=lottery, waitlist_batch_size=batch)
    for waiter in (first, last):
        assert_accepted(join_waitlist(waiter, event))

    with patch("events.service.waitlist_service.random.sample", lambda pool, count: pool[-count:]):
        assert_accepted(rsvp(holder, event, "no"))

    winners = WaitlistOffer.objects.filter(event=event).values_list("user_id", flat=True)
    assert list(winners) == [last.pk if drawn else first.pk]


@pytest.mark.parametrize(("batch", "offers"), [(1, 1), (0, 2)])
def test_the_organizer_sets_how_many_people_get_an_offer_at_one_time(
    organizer: Organizer, batch: int, offers: int
) -> None:
    """Two places are free. Without a number there is one offer for each place."""
    event = organizer.event(max_attendees=1)
    assert_accepted(rsvp(person("holder"), event))
    organizer.open_waitlist(event, waitlist_batch_size=batch)
    for name in ("first", "second", "third"):
        assert_accepted(join_waitlist(person(name), event))

    organizer.do("PUT", "edit_event", {"max_attendees": 3}, event_id=event.pk)

    assert WaitlistOffer.objects.filter(event=event).count() == offers


def _season(organizer: Organizer) -> list[TicketTier]:
    series = organizer.series()
    events = [organizer.event(requires_ticket=True, event_series_id=str(series.pk)) for _ in range(3)]
    return [organizer.tier(event) for event in events]


def test_a_pass_stays_on_sale_when_a_covered_ticket_type_is_paused(organizer: Organizer) -> None:
    """The ticket cannot be bought on its own, and the pass gives it."""
    *covered, _ = _season(organizer)
    assert covered[0].event.event_series is not None
    series_pass = organizer.series_pass(covered[0].event.event_series, covered)
    TicketTier.objects.filter(pk=covered[0].pk).update(sales_paused=True)
    ana = person("ana")

    assert buy(ana, covered[0]).status_code == 400
    assert_accepted(buy_pass(ana, series_pass))
    assert_active_tickets(ana, covered[0].event)


@pytest.mark.parametrize("why", ["type_full", "event_full", "similar_name"])
def test_an_added_event_gives_no_ticket(organizer: Organizer, why: str) -> None:
    """A full event or ticket type gives a holder no ticket, and neither does an open name check."""
    *covered, added = _season(organizer)
    assert added.event.event_series is not None
    series_pass = organizer.series_pass(added.event.event_series, covered)
    ana, ben = person("ana"), person("ben", first_name="Marlow", last_name="Quillfeather")
    for holder in (ana, ben):
        assert_accepted(buy_pass(holder, series_pass))
    if why == "similar_name":
        _ban_name(organizer)
    else:
        assert_accepted(buy(person("first"), added))
        if why == "type_full":
            TicketTier.objects.filter(pk=added.pk).update(total_quantity=1)
        else:
            Event.objects.filter(pk=added.event_id).update(max_attendees=1)

    link = [{"event_id": str(added.event_id), "tier_id": str(added.pk)}]
    organizer.do(
        "POST", "add_series_pass_tier_links", link, series_id=series_pass.event_series_id, pass_id=series_pass.pk
    )

    assert_no_place(ben, added.event)
    assert places(ana, added.event) == ((1, 0) if why == "similar_name" else (0, 0))


@pytest.mark.parametrize("why", ["draft", "closed", "private", "members-only", "no-tickets", "started", "open"])
def test_which_events_can_be_added_to_a_pass(organizer: Organizer, why: str) -> None:
    """Only an open public event can be added. The holder gets its ticket when it has not started."""
    *covered, added = _season(organizer)
    assert added.event.event_series is not None
    series_pass = organizer.series_pass(added.event.event_series, covered)
    ana = person("ana")
    assert_accepted(buy_pass(ana, series_pass))
    changes: dict[str, dict[str, t.Any]] = {
        "draft": {"status": "draft"},
        "closed": {"status": "closed"},
        "private": {"event_type": "private"},
        "members-only": {"event_type": "members-only"},
        "no-tickets": {"requires_ticket": False},
        "started": {"start": timezone.now() - timedelta(minutes=5)},
        "open": {"status": "open"},
    }
    Event.objects.filter(pk=added.event_id).update(**changes[why])

    response = act(
        organizer.owner,
        "POST",
        "add_series_pass_tier_links",
        [{"event_id": str(added.event_id), "tier_id": str(added.pk)}],
        series_id=series_pass.event_series_id,
        pass_id=series_pass.pk,
    )

    assert response.status_code == (200 if why in ("started", "open") else 400), response.content
    assert places(ana, added.event) == ((1, 0) if why == "open" else (0, 0))


def test_a_pass_has_its_own_sales_dates(organizer: Organizer) -> None:
    """A pass that is not on sale yet is refused while its ticket types are on sale."""
    *covered, _ = _season(organizer)
    assert covered[0].event.event_series is not None
    later = (timezone.now() + timedelta(days=1)).isoformat()
    series_pass = organizer.series_pass(covered[0].event.event_series, covered, sales_start_at=later)
    ana = person("ana")

    assert buy_pass(ana, series_pass).status_code == 409
    assert_no_place(ana, covered[0].event)
    assert_accepted(buy(ana, covered[0]))


def test_the_ticket_of_a_pass_counts_for_the_limit(organizer: Organizer) -> None:
    """At a limit of one, the holder of a pass cannot buy one more ticket."""
    *covered, _ = _season(organizer)
    event = covered[0].event
    Event.objects.filter(pk=event.pk).update(max_tickets_per_user=1)
    assert event.event_series is not None
    series_pass = organizer.series_pass(event.event_series, covered)
    ana, ben = person("ana"), person("ben")
    assert_accepted(buy_pass(ana, series_pass))

    assert buy(ana, covered[0]).status_code == 400
    assert_active_tickets(ana, event)
    assert_accepted(buy(ben, covered[0]))


def test_after_the_cutoff_date_everybody_gets_one_offer_that_keeps_no_place(organizer: Organizer) -> None:
    """Everybody is offered the first free place, and a stranger can take it. A later free place makes no offer."""
    event = organizer.event(max_attendees=1)
    holder, first, second, late, stranger = (person(name) for name in ("holder", "first", "second", "late", "stranger"))
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event)
    Event.objects.filter(pk=event.pk).update(waitlist_cutoff_date=timezone.now() - timedelta(hours=1))
    for waiter in (first, second):
        assert_accepted(join_waitlist(waiter, event))
    assert not WaitlistOffer.objects.filter(event=event).exists()

    assert_accepted(rsvp(holder, event, "no"))
    offers = WaitlistOffer.objects.filter(event=event)
    assert set(offers.values_list("user_id", flat=True)) == {first.pk, second.pk}

    assert_accepted(rsvp(stranger, event))
    assert_accepted(join_waitlist(late, event))
    assert_accepted(rsvp(stranger, event, "no"))
    assert not offers.filter(user=late).exists()


# ---- more on the page and on tickets for invited people ----


def test_a_cancelled_event_opens_only_for_a_signed_in_person(organizer: Organizer) -> None:
    """A visitor who is not signed in needs an event link."""
    event = organizer.event()
    link = organizer.link(event)
    assert _opens(None, event)
    organizer.set_status(event, "cancelled")

    assert not _opens(None, event)
    assert _opens(person("ana"), event)
    assert act(None, "GET", "get_event", link=link, event_id=event.pk).status_code == 200


@pytest.mark.parametrize("place", ["ticket", "rsvp"])
@pytest.mark.parametrize("visibility", ["private", "staff-only"])
def test_a_ticket_or_an_rsvp_opens_the_page(organizer: Organizer, place: str, visibility: str) -> None:
    """The person took part while the event was public. A stranger cannot open it any more."""
    event = organizer.event(requires_ticket=place == "ticket")
    ana = person("ana")
    assert_accepted(buy(ana, organizer.tier(event)) if place == "ticket" else rsvp(ana, event))
    Event.objects.filter(pk=event.pk).update(visibility=visibility)

    assert _opens(ana, event)
    assert not _opens(person("stranger"), event)


@pytest.mark.parametrize("buyers", ["invited", "invited_and_members"])
def test_a_ticket_can_need_an_invitation_that_names_it(organizer: Organizer, buyers: str) -> None:
    """The limit is for the invited people. A member does not need it when members can buy the ticket."""
    event = organizer.event(requires_ticket=True)
    tier = organizer.tier(event, purchasable_by=buyers, restrict_purchase_to_linked_invitations=True)
    named, plain, member = person("named"), person("plain"), person("member")
    organizer.invite(event, named.email, [tier])
    organizer.invite(event, plain.email)
    organizer.add_member(member)

    assert buy(plain, tier).status_code == 403
    assert_no_place(plain, event)
    assert_accepted(buy(named, tier))
    assert buy(member, tier).status_code == (200 if buyers == "invited_and_members" else 403)


# ---- sales windows ----


@pytest.mark.parametrize("starts_in", [-1, 1], ids=["started-yesterday", "starts-tomorrow"])
def test_a_ticket_with_only_a_start_date_is_on_sale_before_the_event(organizer: Organizer, starts_in: int) -> None:
    """Before the event starts, the sales start date alone decides. No other ticket type is on the event."""
    event = organizer.event(requires_ticket=True)
    starts = timezone.now() + timedelta(days=starts_in)
    tier = organizer.tier(event, sales_start_at=starts.isoformat())
    assert list(TicketTier.objects.filter(event=event)) == [tier]
    assert tier.sales_end_at is None
    ana = person("ana")

    response = buy(ana, tier)

    if starts_in < 0:
        assert_accepted(response)
        assert_active_tickets(ana, event)
    else:
        assert_refused(response, "no_tickets_on_sale")
        assert_no_place(ana, event)
