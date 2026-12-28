"""What the owner and staff may do for themselves and for others, and what a series pass gives its holder."""

import typing as t
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import (
    act,
    assert_accepted,
    assert_active_tickets,
    assert_no_place,
    assert_refused,
    buy,
    buy_pass,
    places,
    review,
    rsvp,
    run_job,
    submit,
)
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.telegram import link_telegram, press
from api.tests.helpers.viewers import person, staff_with
from events.models import (
    Event,
    EventRSVP,
    EventSeries,
    EventWaitList,
    OrganizationMember,
    SeriesPass,
    TicketTier,
    VenueSeat,
    WaitlistOffer,
)

pytestmark = pytest.mark.django_db

_ROLES = pytest.mark.parametrize("role", ["owner", "staff"])
_NOT_RUNNING = pytest.mark.parametrize("state", ["cancelled", "finished"])


def _actor(organizer: Organizer, role: str) -> RevelUser:
    return organizer.owner if role == "owner" else staff_with(organizer.organization)


def _finish(event: Event) -> None:
    now = timezone.now()
    Event.objects.filter(pk=event.pk).update(start=now - timedelta(hours=5), end=now - timedelta(minutes=1))


def _stop(organizer: Organizer, event: Event, state: str) -> None:
    """Cancel the event, or move it into the past."""
    if state == "finished":
        _finish(event)
    else:
        organizer.set_status(event, "cancelled")


# ---- owner and staff as buyers ----


@_ROLES
@pytest.mark.parametrize(
    ("rule", "code", "next_step"),
    [
        ("members_only_event", "members_only", "become_member"),
        ("private_event", "requires_invitation", None),
        ("questionnaire", "questionnaire_missing", "complete_questionnaire"),
        ("members_tier", None, None),
    ],
)
def test_a52_owner_and_staff_buy_without_admission_rules(
    organizer: Organizer, role: str, rule: str, code: str | None, next_step: str | None
) -> None:
    """The owner and staff need no membership, invitation or questionnaire to buy."""
    event_types = {"members_only_event": "members-only", "private_event": "private"}
    event = organizer.event(requires_ticket=True, event_type=event_types.get(rule, "public"))
    tier = organizer.tier(event, purchasable_by="members" if rule == "members_tier" else "public")
    if rule == "questionnaire":
        organizer.questionnaire(event)
    stranger, actor = person("stranger"), _actor(organizer, role)

    refused = buy(stranger, tier)
    if code is None:
        assert refused.status_code == 403, refused.content
        assert refused.json()["detail"] == "You are not allowed to purchase from this tier."
    else:
        assert_refused(refused, code, next_step)
    assert_no_place(stranger, event)

    assert_accepted(buy(actor, tier))
    assert_active_tickets(actor, event)


@_ROLES
@pytest.mark.parametrize(
    ("rule", "status", "message"),
    [
        ("paused", 403, "Ticket sales are paused."),
        ("window", 403, "You're outside of the sale window."),
        ("person_limit", 400, "You can only purchase 1 more ticket"),
        ("capacity", 400, "Only 1 ticket(s) remaining"),
        ("event_maximum", 400, "Only 1 spot(s) remaining for this event."),
    ],
)
def test_a52_sales_rules_apply_to_owner_and_staff(
    organizer: Organizer, role: str, rule: str, status: int, message: str
) -> None:
    """Paused sales, the sales dates, the limit per person and the capacity apply to the owner and staff too."""
    limit = 1 if rule == "person_limit" else 5
    maximum = {"max_attendees": 1} if rule == "event_maximum" else {}
    event = organizer.event(requires_ticket=True, max_tickets_per_user=limit, **maximum)
    restricted: dict[str, dict[str, t.Any]] = {
        "paused": {"sales_paused": True},
        "window": {"sales_start_at": (timezone.now() + timedelta(days=1)).isoformat()},
        "person_limit": {},
        "capacity": {"total_quantity": 1},
        "event_maximum": {},
    }
    tier = organizer.tier(event, **restricted[rule])
    actor = _actor(organizer, role)
    count = 2 if rule in ("person_limit", "capacity", "event_maximum") else 1

    refused = buy(actor, tier, count)

    assert refused.status_code == status, refused.content
    assert message.lower() in refused.content.decode().lower()
    assert_no_place(actor, event)
    if count == 2:
        assert_accepted(buy(actor, tier))
    else:
        assert_accepted(buy(actor, organizer.tier(event, name="On sale")))
    assert_active_tickets(actor, event)


@_ROLES
def test_a53_nobody_buys_for_a_cancelled_event(organizer: Organizer, role: str) -> None:
    """The owner and staff cannot buy a ticket for a cancelled event."""
    cancelled, running = (organizer.event(requires_ticket=True) for _ in range(2))
    cancelled_tier, running_tier = organizer.tier(cancelled), organizer.tier(running)
    organizer.set_status(cancelled, "cancelled")
    actor = _actor(organizer, role)

    assert_refused(buy(actor, cancelled_tier), "event_is_not_open", "wait_for_event_to_open")
    assert_no_place(actor, cancelled)

    assert_accepted(buy(actor, running_tier))
    assert_active_tickets(actor, running)


# ---- owner and staff answer for themselves ----

_STOPPED_REASON = {
    "cancelled": ("event_is_not_open", "wait_for_event_to_open"),
    "finished": ("event_has_finished", None),
}


@_ROLES
@_NOT_RUNNING
def test_owner_and_staff_cannot_say_yes_for_a_stopped_event(organizer: Organizer, role: str, state: str) -> None:
    """The owner and staff get the same answer as other people on a cancelled or finished event."""
    event, actor, stranger = organizer.event(), _actor(organizer, role), person("stranger")
    _stop(organizer, event, state)
    other = assert_refused(rsvp(stranger, event), *_STOPPED_REASON[state])

    body = assert_refused(rsvp(actor, event), *_STOPPED_REASON[state])

    assert (body["reason"], body["reason_code"]) == (other["reason"], other["reason_code"])
    assert_no_place(actor, event)


@_ROLES
@_NOT_RUNNING
@pytest.mark.parametrize("answer", ["no", "maybe"])
def test_owner_and_staff_can_say_no_or_maybe_for_a_stopped_event(
    organizer: Organizer, role: str, state: str, answer: t.Literal["no", "maybe"]
) -> None:
    """An answer that takes no place is saved."""
    event, actor = organizer.event(), _actor(organizer, role)
    _stop(organizer, event, state)

    assert_accepted(rsvp(actor, event, answer))

    assert EventRSVP.objects.get(event=event, user=actor).status == answer


@_ROLES
@_NOT_RUNNING
def test_owner_and_staff_keep_a_yes_from_before_the_stop(organizer: Organizer, role: str, state: str) -> None:
    """A yes that was given before the stop can be sent again and changed to no."""
    event, actor = organizer.event(), _actor(organizer, role)
    assert_accepted(rsvp(actor, event))
    _stop(organizer, event, state)

    assert_accepted(rsvp(actor, event))
    assert places(actor, event) == (0, 1)
    assert_accepted(rsvp(actor, event, "no"))
    assert_no_place(actor, event)


@_ROLES
@pytest.mark.parametrize("state", ["draft", "closed"])
def test_owner_and_staff_can_say_yes_for_a_draft_or_closed_event(organizer: Organizer, role: str, state: str) -> None:
    """The owner and staff can say yes before an event opens and after it closes."""
    event = organizer.event(**({"status": "draft"} if state == "draft" else {}))
    if state == "closed":
        organizer.set_status(event, "closed")
    actor = _actor(organizer, role)

    assert_accepted(rsvp(actor, event))

    assert places(actor, event) == (0, 1)


@_ROLES
@_NOT_RUNNING
def test_telegram_refuses_a_yes_of_owner_and_staff_for_a_stopped_event(
    organizer: Organizer, role: str, state: str
) -> None:
    """The bot shows owner and staff the same reason as other people get, and saves no place."""
    event, actor, stranger = organizer.event(), _actor(organizer, role), person("stranger")
    link_telegram(actor)
    _stop(organizer, event, state)
    other = assert_refused(rsvp(stranger, event), *_STOPPED_REASON[state])

    replies = press(actor, f"rsvp:{event.pk}:yes")

    assert len(replies) == 1
    assert f"Reason: {other['reason']}" in replies[0]
    assert_no_place(actor, event)


@pytest.mark.parametrize("how", ["new", "reactivated"])
@pytest.mark.parametrize("state", ["cancelled", "closed", "finished"])
def test_the_organizer_can_make_an_offer_for_a_stopped_event(organizer: Organizer, state: str, how: str) -> None:
    """The offer is made, but the person cannot use it."""
    event, waiter = organizer.event(max_attendees=1), person("waiter")
    organizer.open_waitlist(event)
    entry = EventWaitList.objects.create(event=event, user=waiter)
    if how == "reactivated":
        run_job("events.process_waitlist_for_event", str(event.pk))
    if state == "closed":
        organizer.set_status(event, "closed")
    else:
        _stop(organizer, event, state)
    offers = WaitlistOffer.objects.filter(event=event)

    if how == "new":
        organizer.do("POST", "create_waitlist_offer", {"waitlist_entry_id": str(entry.pk)}, event_id=event.pk)
    else:
        offers.update(status=WaitlistOffer.WaitlistOfferStatus.EXPIRED)
        organizer.do("POST", "reactivate_waitlist_offer", event_id=event.pk, offer_id=offers.get().pk)

    offer = offers.get()
    assert (offer.user, offer.status) == (waiter, WaitlistOffer.WaitlistOfferStatus.PENDING)
    assert rsvp(waiter, event).status_code == 400
    assert_no_place(waiter, event)


# ---- the box office ----


def _box_office_event(organizer: Organizer, tier_fields: t.Any = None, **fields: t.Any) -> tuple[Event, TicketTier]:
    """A ticketed event in a venue with two seats, and a tier."""
    hall = organizer.hall(seats=2)
    event = organizer.event(requires_ticket=True, venue_id=hall.venue_id, **fields)
    return event, organizer.tier(event, **(tier_fields or {}))


def _sell(organizer: Organizer, tier: TicketTier, email: str, seat: str = "A1", method: str = "at_the_door") -> t.Any:
    venue_seat = VenueSeat.objects.get(sector__venue__events=tier.event_id, label=seat)
    payload = {"seat_id": str(venue_seat.pk), "tier_id": str(tier.pk), "payment_method": method, "email": email}
    return act(organizer.owner, "POST", "event_seating_sell", payload, event_id=tier.event_id)


@_NOT_RUNNING
@pytest.mark.parametrize("method", ["at_the_door", "free"])
def test_a54_box_office_refuses_a_cancelled_or_finished_event(organizer: Organizer, state: str, method: str) -> None:
    """Staff sell no seat and give no free seat for a cancelled or finished event."""
    stopped, stopped_tier = _box_office_event(organizer)
    running, running_tier = _box_office_event(organizer)
    _stop(organizer, stopped, state)

    refused = _sell(organizer, stopped_tier, "walkup@example.com", method=method)

    assert refused.status_code == 400, refused.content
    assert state in refused.json()["detail"]
    assert_no_place("walkup@example.com", stopped)
    assert_accepted(_sell(organizer, running_tier, "walkup@example.com", method=method))
    assert_active_tickets("walkup@example.com", running)


@pytest.mark.parametrize("state", ["draft", "closed"])
@pytest.mark.parametrize("method", ["at_the_door", "free"])
def test_a54_box_office_gives_a_ticket_for_a_draft_or_closed_event(
    organizer: Organizer, state: str, method: str
) -> None:
    """Staff can sell or give a seat before an event opens and after it closes."""
    event, tier = _box_office_event(organizer, **({"status": "draft"} if state == "draft" else {}))
    if state == "closed":
        organizer.set_status(event, "closed")

    assert_accepted(_sell(organizer, tier, "walkup@example.com", method=method))

    assert_active_tickets("walkup@example.com", event)


def test_e1_door_sale_ignores_the_limit_per_person(organizer: Organizer) -> None:
    """Staff can sell one person more tickets than the limit per person."""
    event, tier = _box_office_event(organizer, max_tickets_per_user=1)

    assert_accepted(_sell(organizer, tier, "walkup@example.com", "A1"))
    assert_accepted(_sell(organizer, tier, "walkup@example.com", "A2"))

    assert_active_tickets("walkup@example.com", event, 2)


@pytest.mark.parametrize("dates", ["not_started", "over"])
def test_e1_door_sale_ignores_the_sales_dates(organizer: Organizer, dates: str) -> None:
    """Staff can sell before the sales start and after the sales end."""
    now = timezone.now()
    window = (
        {"sales_start_at": (now + timedelta(days=1)).isoformat()}
        if dates == "not_started"
        else {
            "sales_start_at": (now - timedelta(days=2)).isoformat(),
            "sales_end_at": (now - timedelta(days=1)).isoformat(),
        }
    )
    event, tier = _box_office_event(organizer, tier_fields=window)
    buyer = person("ana")
    refused = buy(buyer, tier)
    assert refused.status_code == 400, refused.content
    assert refused.json().get("reason_code") == "no_tickets_on_sale", refused.content
    assert_no_place(buyer, event)

    assert_accepted(_sell(organizer, tier, buyer.email))

    assert_active_tickets(buyer, event)


@pytest.mark.parametrize(("places_", "status"), [(1, 429), (2, 200)])
@pytest.mark.parametrize("full", ["tier", "event"])
def test_e1_door_sale_respects_the_capacity(organizer: Organizer, full: str, places_: int, status: int) -> None:
    """A door sale is refused when the tier or the event is full."""
    if full == "tier":
        event, tier = _box_office_event(organizer, tier_fields={"total_quantity": places_})
    else:
        event, tier = _box_office_event(organizer, max_attendees=places_)
    assert_accepted(_sell(organizer, tier, "first@example.com", "A1"))

    response = _sell(organizer, tier, "second@example.com", "A2")

    assert response.status_code == status, response.content
    if status == 429:
        sold_out = {"tier": "This ticket tier is sold out.", "event": "This event is sold out."}
        assert response.json()["detail"] == sold_out[full]
    assert places("second@example.com", event) == (1 if status == 200 else 0, 0)


# ---- answers that staff record ----


def _applicant(organizer: Organizer, name: str) -> RevelUser:
    """Somebody who is no member, but whom the organization knows: the person asked to join."""
    user = person(name)
    assert_accepted(act(user, "POST", "create_membership_request", slug=organizer.slug))
    return user


def _record(organizer: Organizer, event: Event, user: RevelUser, answer: str) -> t.Any:
    payload = {"user_id": str(user.pk), "status": answer}
    return act(organizer.owner, "POST", "create_rsvp", payload, event_id=event.pk)


def _correct(organizer: Organizer, event: Event, user: RevelUser, answer: str, note: str = "") -> t.Any:
    row = EventRSVP.objects.get(event=event, user=user)
    payload = {"status": answer, "note": note}
    return act(organizer.owner, "PUT", "update_rsvp", payload, event_id=event.pk, rsvp_id=row.pk)


def test_a55_staff_record_a_yes_on_a_full_members_only_event(organizer: Organizer) -> None:
    """Staff can record a yes for a non-member, also when the members-only event is full."""
    event = organizer.event(event_type="members-only", max_attendees=1)
    member, outsider = person("member"), _applicant(organizer, "ana")
    organizer.add_member(member)
    assert_accepted(rsvp(member, event))
    assert_refused(rsvp(outsider, event), "membership_application_pending", "wait_for_membership_approval")
    assert_no_place(outsider, event)

    assert_accepted(_record(organizer, event, outsider, "yes"))

    assert places(outsider, event) == (0, 1)


def test_a55_staff_record_a_yes_on_a_ticketed_event(organizer: Organizer) -> None:
    """Staff can record a yes on an event that needs a ticket."""
    event = organizer.event(requires_ticket=True)
    organizer.tier(event)
    outsider = _applicant(organizer, "ana")
    assert_refused(rsvp(outsider, event), "requires_ticket", "purchase_ticket")
    assert_no_place(outsider, event)

    assert_accepted(_record(organizer, event, outsider, "yes"))

    assert places(outsider, event) == (0, 1)


@_NOT_RUNNING
def test_a100_staff_cannot_turn_an_answer_into_yes(organizer: Organizer, state: str) -> None:
    """On a cancelled or finished event a change to yes is refused. On a running event it is saved."""
    stopped, running = organizer.event(), organizer.event()
    ana = _applicant(organizer, "ana")
    for event in (stopped, running):
        assert_accepted(_record(organizer, event, ana, "no"))
    _stop(organizer, stopped, state)

    refused = _correct(organizer, stopped, ana, "yes")

    assert refused.status_code == 400, refused.content
    assert state in refused.json()["detail"]
    assert_no_place(ana, stopped)
    assert_accepted(_correct(organizer, running, ana, "yes"))
    assert places(ana, running) == (0, 1)


@_NOT_RUNNING
def test_a100_staff_can_still_correct_an_answer(organizer: Organizer, state: str) -> None:
    """On a cancelled or finished event other corrections of an answer are saved."""
    event = organizer.event()
    ana = _applicant(organizer, "ana")
    assert_accepted(_record(organizer, event, ana, "yes"))
    _stop(organizer, event, state)

    assert_accepted(_correct(organizer, event, ana, "maybe", "Called in"))

    row = EventRSVP.objects.get(event=event, user=ana)
    assert (row.status, row.note) == ("maybe", "Called in")


@_NOT_RUNNING
def test_a100_staff_cannot_add_an_answer(organizer: Organizer, state: str) -> None:
    """Staff cannot record a new answer on a cancelled or finished event."""
    stopped, running = organizer.event(), organizer.event()
    ana = _applicant(organizer, "ana")
    _stop(organizer, stopped, state)

    refused = _record(organizer, stopped, ana, "yes")

    assert refused.status_code == 400, refused.content
    assert state in refused.json()["detail"]
    assert not EventRSVP.objects.filter(event=stopped).exists()
    assert_accepted(_record(organizer, running, ana, "yes"))
    assert places(ana, running) == (0, 1)


# ---- series passes ----


def _covered(organizer: Organizer, series: EventSeries, **fields: t.Any) -> tuple[Event, TicketTier]:
    """One more ticketed event of the series, with a free tier."""
    event = organizer.event(requires_ticket=True, event_series_id=str(series.pk), **fields)
    return event, organizer.tier(event)


def _season(organizer: Organizer, limit: int = 5, **fields: t.Any) -> tuple[SeriesPass, list[Event], list[TicketTier]]:
    """A free pass over two events that allow ``limit`` tickets per person."""
    series = organizer.series()
    events, tiers = zip(*(_covered(organizer, series, max_tickets_per_user=limit) for _ in range(2)), strict=True)
    return organizer.series_pass(series, tiers, **fields), list(events), list(tiers)


def _extend(organizer: Organizer, series_pass: SeriesPass, tier: TicketTier) -> None:
    """Add the event of ``tier`` to the pass."""
    response = act(
        organizer.owner,
        "POST",
        "add_series_pass_tier_links",
        [{"event_id": str(tier.event_id), "tier_id": str(tier.pk)}],
        series_id=series_pass.event_series_id,
        pass_id=series_pass.pk,
    )
    assert response.status_code == 200, response.content


def test_a56_a_pass_waits_for_the_questionnaire_of_a_covered_event(organizer: Organizer) -> None:
    """The refusal names the questionnaire and the event where to answer it. After approval the pass is sold."""
    series_pass, events, _ = _season(organizer)
    screening = organizer.questionnaire(events[1])
    ana = person("ana")

    body = assert_refused(buy_pass(ana, series_pass), "questionnaire_missing", "complete_questionnaire")

    inner = str(screening.questionnaire_id)
    assert body["questionnaires_missing"] == [inner]
    assert body["questionnaire_events"] == [{"questionnaire_id": inner, "event_id": str(events[1].pk)}]
    for event in events:
        assert_no_place(ana, event)
    assert_accepted(submit(ana, events[1], screening))
    review(screening, ana, "approved")
    assert_accepted(buy_pass(ana, series_pass))
    for event in events:
        assert_active_tickets(ana, event)


def test_a57_a_pass_gives_one_ticket_over_the_limit_per_person(organizer: Organizer) -> None:
    """At the ticket limit a person cannot buy one more ticket, but the pass still gives its ticket."""
    series_pass, events, tiers = _season(organizer, limit=1)
    ana = person("ana")
    assert_accepted(buy(ana, tiers[0]))
    over = buy(ana, tiers[0])
    assert over.status_code == 400, over.content
    assert "maximum number of tickets" in over.content.decode().lower()
    assert_active_tickets(ana, events[0])

    assert_accepted(buy_pass(ana, series_pass))

    assert_active_tickets(ana, events[0], 2)
    assert_active_tickets(ana, events[1])


@pytest.mark.parametrize("change", ["left", "paused", "banned"])
def test_a58_an_added_event_needs_an_active_membership(organizer: Organizer, change: str) -> None:
    """A former member keeps the old tickets and gets none for an added event. An active holder gets it at once."""
    series_pass, events, _ = _season(organizer, purchasable_by="members")
    ana, ben = person("ana"), person("ben")
    for user in (ana, ben):
        organizer.add_member(user)
        assert_accepted(buy_pass(user, series_pass))
    if change == "left":
        response = act(organizer.owner, "DELETE", "remove_organization_member", slug=organizer.slug, user_id=ana.pk)
        assert response.status_code in (200, 204), response.content
    else:
        organizer.set_member(ana, status=change)
    added, added_tier = _covered(organizer, series_pass.event_series)

    _extend(organizer, series_pass, added_tier)

    assert_active_tickets(ben, added)
    assert_no_place(ana, added)
    for event in events:
        assert_active_tickets(ana, event)


def test_a58_the_ticket_comes_when_the_member_is_active_again(organizer: Organizer) -> None:
    """The periodic sweep gives a paused member the ticket after the membership is active again."""
    series_pass, _, _ = _season(organizer, purchasable_by="members")
    ana = person("ana")
    organizer.add_member(ana)
    assert_accepted(buy_pass(ana, series_pass))
    organizer.set_member(ana, status="paused")
    added, added_tier = _covered(organizer, series_pass.event_series)
    _extend(organizer, series_pass, added_tier)
    run_job("events.reconcile_series_pass_tickets")
    assert_no_place(ana, added)

    organizer.set_member(ana, status="active")
    run_job("events.reconcile_series_pass_tickets")

    assert_active_tickets(ana, added)


def _extend_with_a_banned_holder(organizer: Organizer, ban: str) -> None:
    """Two people hold a pass, one is banned, then an event is added: only the other one gets its ticket.

    With ``ban="entry"`` they are no members: an entry for a member also sets the status on the member page.
    """
    series_pass, events, _ = _season(organizer)
    ana, ben = person("ana"), person("ben")
    for user in (ana, ben):
        if ban == "member_status":
            organizer.add_member(user)
        assert_accepted(buy_pass(user, series_pass))
    if ban == "entry":
        organizer.ban(ana.email)
    else:
        organizer.set_member(ana, status="banned")
    added, added_tier = _covered(organizer, series_pass.event_series)

    _extend(organizer, series_pass, added_tier)
    run_job("events.reconcile_series_pass_tickets")

    assert_active_tickets(ben, added)
    assert_no_place(ana, added)
    for event in events:
        assert_active_tickets(ana, event)


def test_a59_a_holder_on_the_blacklist_gets_no_ticket_for_an_added_event(organizer: Organizer) -> None:
    """A holder with a blacklist entry gets no new ticket and keeps the old ones."""
    _extend_with_a_banned_holder(organizer, "entry")


def test_a91_a_banned_member_gets_no_ticket_for_an_added_event(organizer: Organizer) -> None:
    """A holder who is banned on the member page gets no new ticket and keeps the old ones."""
    _extend_with_a_banned_holder(organizer, "member_status")


def test_a105_a_public_pass_still_gives_tickets_after_the_membership_ends(organizer: Organizer) -> None:
    """A former member who holds a public pass gets the ticket for an added event."""
    series_pass, _, _ = _season(organizer)
    ana = person("ana")
    organizer.add_member(ana)
    assert_accepted(buy_pass(ana, series_pass))
    organizer.set_member(ana, status="cancelled")
    assert OrganizationMember.objects.get(user=ana).status == "cancelled"
    added, added_tier = _covered(organizer, series_pass.event_series)

    _extend(organizer, series_pass, added_tier)

    assert_active_tickets(ana, added)


def test_e2_an_added_event_asks_the_holder_for_nothing_more(organizer: Organizer) -> None:
    """A holder gets the ticket without the questionnaire and full profile that a new buyer needs."""
    series_pass, _, _ = _season(organizer)
    ana, ben = person("ana"), person("ben")
    assert_accepted(buy_pass(ana, series_pass))
    added, added_tier = _covered(organizer, series_pass.event_series, requires_full_profile=True)
    organizer.questionnaire(added)

    _extend(organizer, series_pass, added_tier)

    assert_active_tickets(ana, added)
    assert_refused(buy(ben, added_tier), "requires_full_profile", "complete_profile")
    RevelUser.objects.filter(pk=ben.pk).update(profile_picture="profile/ben.png", pronouns="they/them")
    ben.refresh_from_db()
    assert_refused(buy(ben, added_tier), "questionnaire_missing", "complete_questionnaire")
    assert_no_place(ben, added)
