"""Whole evenings: several people meet the same rules one after the other.

Every step is a request, except the members at the start, the passing of time, jobs and the signed webhook.
"""

from datetime import timedelta

import pytest
from django.core import mail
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
    review,
    rsvp,
    run_job,
    status_of,
    submit,
)
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.outside import Outside
from api.tests.helpers.viewers import person
from events.models import (
    Event,
    EventInvitation,
    EventRSVP,
    EventToken,
    EventWaitList,
    OrganizationMember,
    Payment,
    SeriesPass,
    Ticket,
    TicketTier,
    WaitlistOffer,
)
from events.tests.payment_step_helpers import pay, session_step
from notifications.models import Notification

pytestmark = pytest.mark.django_db


def _open_payment(buyer: RevelUser, tier: TicketTier) -> tuple[str, str]:
    """Reserve one ticket and open the payment page; return the reservation and the payment session."""
    reservation = assert_accepted(buy(buyer, tier))["reservation_id"]
    assert_accepted(session_step(buyer, reservation))
    return reservation, str(Payment.objects.get(reservation_id=reservation).stripe_session_id)


def _offered(event: Event) -> list[str]:
    """The first names of the people with an open waitlist offer."""
    offers = WaitlistOffer.objects.filter(event=event, status=WaitlistOffer.WaitlistOfferStatus.PENDING)
    return list(offers.values_list("user__first_name", flat=True))


def test_j1_screened_party(organizer: Organizer) -> None:
    """Two events share a questionnaire with two attempts; a second questionnaire is asked for each event."""
    first, second = (organizer.event(requires_ticket=True) for _ in range(2))
    first_tier, second_tier = organizer.tier(first), organizer.tier(second)
    screening = organizer.questionnaire(first, second, max_attempts=2)
    ana, ben = person("ana"), person("ben")

    # Ana answers, waits, is approved and gets her ticket.
    assert status_of(ana, first)["next_step"] == "complete_questionnaire"
    assert_refused(buy(ana, first_tier), "questionnaire_missing", "complete_questionnaire")
    assert_accepted(submit(ana, first, screening))
    assert status_of(ana, first)["next_step"] == "wait_for_questionnaire_evaluation"
    assert_refused(buy(ana, first_tier), "questionnaire_pending_review", "wait_for_questionnaire_evaluation")
    assert_no_place(ana, first)
    review(screening, ana, "approved")
    assert_accepted(buy(ana, first_tier))
    assert_active_tickets(ana, first)

    # Ben is rejected once at each event: that is one set of two attempts.
    assert_accepted(submit(ben, first, screening))
    review(screening, ben, "rejected")
    assert_accepted(submit(ben, second, screening))
    review(screening, ben, "rejected")
    for event, tier in ((first, first_tier), (second, second_tier)):
        assert submit(ben, event, screening).status_code == 400
        assert_refused(buy(ben, tier), "questionnaire_failed")
        assert_no_place(ben, event)

    # A questionnaire that is asked for each event counts the attempts for each event.
    third, fourth = (organizer.event(requires_ticket=True) for _ in range(2))
    organizer.tier(third)
    fourth_tier = organizer.tier(fourth)
    each = organizer.questionnaire(third, fourth, name="Each time", per_event=True)
    assert_accepted(submit(ben, third, each))
    review(each, ben, "rejected")
    assert submit(ben, third, each).status_code == 400
    assert_accepted(submit(ben, fourth, each))
    review(each, ben, "approved")
    assert_accepted(buy(ben, fourth_tier))
    assert_active_tickets(ben, fourth)
    assert_no_place(ben, third)


def test_j2_join_then_buy(organizer: Organizer) -> None:
    """A person applies, joins at a basic level, moves up, and is paused."""
    screening = organizer.questionnaire(questionnaire_type="membership")
    basic = organizer.membership_tier("Basic", membership_questionnaire_id=str(screening.pk))
    gold = organizer.membership_tier("Gold")
    event = organizer.event(event_type="members-only", requires_ticket=True)
    entry = organizer.tier(event)
    golden = organizer.tier(
        event, name="Golden", purchasable_by="members", restricted_to_membership_tiers_ids=[str(gold.pk)]
    )
    cleo = person("cleo")
    assert_refused(buy(cleo, entry), "members_only", "become_member")

    inner = screening.questionnaire_id
    answers = {"questionnaire_id": str(inner), "status": "ready"}
    submitted = act(
        cleo, "POST", "submit_membership_questionnaire", answers, slug=organizer.slug, questionnaire_id=inner
    )
    assert_accepted(submitted)
    assert_accepted(act(cleo, "POST", "apply_for_membership", {"tier_id": str(basic.pk)}, slug=organizer.slug))
    waiting = buy(cleo, entry)
    assert waiting.status_code == 400, waiting.content
    assert waiting.json()["next_step"] in (
        "wait_for_membership_approval",
        "wait_for_membership_questionnaire_evaluation",
    )
    assert_no_place(cleo, event)

    review(screening, cleo, "approved")
    assert OrganizationMember.objects.get(user=cleo).tier == basic
    assert status_of(cleo, event)["allowed"] is True
    assert_refused(buy(cleo, golden), "membership_tier_required", "upgrade_membership")
    assert_no_place(cleo, event)

    organizer.set_member(cleo, tier_id=str(gold.pk))
    assert_accepted(buy(cleo, golden))
    assert_active_tickets(cleo, event)

    organizer.set_member(cleo, status="paused")
    following = organizer.event(event_type="members-only")
    assert_refused(rsvp(cleo, following), "membership_inactive")
    assert_no_place(cleo, following)
    assert_active_tickets(cleo, event)


def test_j3_one_link_two_people(organizer: Organizer) -> None:
    """A link with two uses serves a person with an account and a guest; a banned person spends no use."""
    event = organizer.event(event_type="private", requires_ticket=True, can_attend_without_login=True)
    tier = organizer.tier(event, visibility="private", purchasable_by="invited")
    organizer.questionnaire(event)
    link = organizer.link(event, uses=2, waives_questionnaire=True)
    dan, bea = person("dan"), person("bea")
    organizer.ban(bea.email)

    assert buy(dan, tier, link=link).status_code == 404
    assert_accepted(claim(dan, link))
    assert_accepted(buy(dan, tier))
    assert_active_tickets(dan, event)

    assert claim(bea, link).status_code == 400
    assert EventToken.objects.get(pk=link).uses == 1
    assert not EventInvitation.objects.filter(event=event, user=bea).exists()

    assert_accepted(guest_buy("eve@example.com", tier, link=link))
    assert_accepted(confirm_from_email("eve@example.com"))
    assert_active_tickets("eve@example.com", event)

    late = guest_buy("finn@example.com", tier, link=link)
    assert late.status_code in (404, 410), late.content
    assert_guest_left_no_trace("finn@example.com", event)
    assert organizer.do("GET", "list_event_invitations", event_id=event.pk)["count"] == 2
    assert organizer.do("GET", "list_tickets", event_id=event.pk)["count"] == 2


def test_j4_full_house(organizer: Organizer) -> None:
    """One place moves along the waitlist: a no, an ended membership, a ban, and then the event is cancelled."""
    event = organizer.event(event_type="members-only", max_attendees=1)
    organizer.open_waitlist(event)
    gia, kim, hal, ida, joy, newcomer = (person(name) for name in ("gia", "kim", "hal", "ida", "joy", "new"))
    for member in (gia, kim, hal, ida, joy, newcomer):
        organizer.add_member(member)
    assert_accepted(rsvp(gia, event))
    for waiting in (kim, hal, ida, joy):
        assert_refused(rsvp(waiting, event), "event_is_full", "join_waitlist")
        assert_accepted(join_waitlist(waiting, event))
    organizer.set_member(kim, status="cancelled")

    # Kim's membership has ended, so the place goes to Hal.
    assert_accepted(rsvp(gia, event, "no"))
    assert _offered(event) == [hal.first_name]
    assert status_of(ida, event)["reason_code"] == "on_waitlist_waiting_for_batch"
    assert status_of(newcomer, event)["reason_code"] == "spots_reserved_for_waitlist"
    assert status_of(kim, event)["reason_code"] == "membership_inactive"

    # Hal is banned, so the place goes to Ida.
    organizer.ban(hal.email)
    assert not EventWaitList.objects.filter(event=event, user=hal).exists()
    assert _offered(event) == [ida.first_name]
    assert rsvp(hal, event).status_code == 404
    assert_accepted(rsvp(ida, event))
    assert places(ida, event) == (0, 1)

    # On a cancelled event a free place goes to nobody.
    organizer.set_status(event, "cancelled")
    answer = EventRSVP.objects.get(event=event, user=ida)
    organizer.do("PUT", "update_rsvp", {"status": "no"}, event_id=event.pk, rsvp_id=answer.pk)
    assert _offered(event) == []
    assert_no_place(joy, event)


@pytest.mark.parametrize("how", ["blacklist", "member page"])
def test_j5_ban_in_the_middle_of_a_purchase(organizer: Organizer, outside: Outside, how: str) -> None:
    """A ban ends an open payment; money that arrives anyway counts, and the person buys no more."""
    organizer.take_online_payments()
    now = timezone.now()
    tonight = organizer.event(
        requires_ticket=True,
        max_tickets_per_user=None,
        check_in_starts_at=(now - timedelta(hours=1)).isoformat(),
        check_in_ends_at=(now + timedelta(hours=1)).isoformat(),
    )
    free = organizer.tier(tonight)
    paid = organizer.tier(organizer.event(requires_ticket=True), payment_method="online", price="10")
    jon, kay = person("jon"), person("kay")
    organizer.add_member(jon)
    assert_accepted(buy(jon, free))
    reservation, session = _open_payment(jon, paid)
    _, other_session = _open_payment(kay, paid)

    if how == "blacklist":
        organizer.ban(jon.email)
    else:
        organizer.set_member(jon, status="banned")
    # A ban of a member can ask for this twice; the page of the other buyer stays open.
    assert set(outside.stripe.expired_session_ids()) == {session}
    assert session_step(jon, reservation).status_code == 404

    assert pay(session, 1000).status_code == 200
    assert_active_tickets(jon, paid.event)
    outside.stripe.refund.assert_not_called()
    alerts = Notification.objects.filter(notification_type="staff_banned_buyer_paid")
    assert [alert.user for alert in alerts] == [organizer.owner]

    assert_refused(buy(jon, free), "blacklisted")
    ticket = Ticket.objects.get(user=jon, event=tonight)
    checked_in = organizer.do("POST", "check_in_ticket", event_id=tonight.pk, code=str(ticket.pk))
    assert checked_in["holder_banned"] is True

    assert pay(other_session, 1000).status_code == 200
    assert_active_tickets(kay, paid.event)
    assert alerts.count() == 1


def _add_event_to_pass(organizer: Organizer, series_pass: SeriesPass) -> Event:
    series = series_pass.event_series_id
    event = organizer.event(requires_ticket=True, event_series_id=str(series), max_attendees=50)
    pair = {"event_id": str(event.pk), "tier_id": str(organizer.tier(event).pk)}
    organizer.do("POST", "add_series_pass_tier_links", [pair], series_id=series, pass_id=series_pass.pk)
    return event


def test_j6_season_pass(organizer: Organizer) -> None:
    """Holders of a members-only pass get the ticket of an added event while they are active members."""
    series = organizer.series()
    first, second = (
        organizer.event(requires_ticket=True, event_series_id=str(series.pk), max_attendees=50) for _ in range(2)
    )
    screening = organizer.questionnaire(first)
    tiers = [organizer.tier(first), organizer.tier(second)]
    members_pass = organizer.series_pass(series, tiers, purchasable_by="members")
    public_pass = organizer.series_pass(series, tiers, name="Open pass")
    lea, mo, ned, pia = (person(name) for name in ("lea", "mo", "ned", "pia"))
    for member in (lea, mo, ned, pia):
        organizer.add_member(member)

    refusal = assert_refused(buy_pass(lea, members_pass), "questionnaire_missing", "complete_questionnaire")
    assert [place["event_id"] for place in refusal["questionnaire_events"]] == [str(first.pk)]
    assert_no_place(lea, second)
    for buyer, wanted in ((lea, members_pass), (mo, members_pass), (ned, members_pass), (pia, public_pass)):
        assert_accepted(submit(buyer, first, screening))
        review(screening, buyer, "approved")
        assert_accepted(buy_pass(buyer, wanted))
        for event in (first, second):
            assert_active_tickets(buyer, event)

    organizer.set_member(mo, status="paused")
    organizer.set_member(ned, status="banned")
    organizer.set_member(pia, status="cancelled")
    third = _add_event_to_pass(organizer, members_pass)
    fourth = _add_event_to_pass(organizer, public_pass)

    assert_active_tickets(lea, third)
    assert_no_place(mo, third)
    assert_no_place(ned, third)
    assert_active_tickets(pia, fourth)
    for holder in (mo, ned):
        assert_active_tickets(holder, first)

    organizer.set_member(mo, status="active")
    run_job("events.reconcile_series_pass_tickets")
    assert_active_tickets(mo, third)
    assert_no_place(ned, third)


def test_j7_guest_from_start_to_end(organizer: Organizer) -> None:
    """A guest is refused early, says yes, changes to no, and reaches a ticket limit."""
    olga, stranger = "olga@example.com", "stranger@example.com"
    ticketed = organizer.event(requires_ticket=True, can_attend_without_login=True, max_tickets_per_user=1)
    tier = organizer.tier(ticketed)
    refused = guest_rsvp(olga, ticketed)
    assert (refused.status_code, refused.json()["reason_code"]) == (400, "requires_ticket")
    assert_guest_left_no_trace(olga, ticketed)

    party = organizer.event(can_attend_without_login=True, max_attendees=1)
    assert_accepted(guest_rsvp(olga, party))
    assert_no_place(olga, party)
    assert_accepted(confirm_from_email(olga))
    assert places(olga, party) == (0, 1)
    assert_refused(rsvp(person("ana"), party), "event_is_full")

    Event.objects.filter(pk=party.pk).update(rsvp_before=timezone.now() - timedelta(hours=1))
    unknown = guest_rsvp(stranger, party, "no")
    known = guest_rsvp(olga, party, "no")
    assert (unknown.status_code, unknown.json()) == (known.status_code, known.json())
    assert_guest_left_no_trace(stranger, party)
    assert_accepted(confirm_from_email(olga))
    assert_no_place(olga, party)
    Event.objects.filter(pk=party.pk).update(rsvp_before=None)
    assert_accepted(rsvp(person("ben"), party))

    assert_accepted(guest_buy(olga, tier))
    assert_accepted(confirm_from_email(olga))
    assert_active_tickets(olga, ticketed)
    sent = len(mail.outbox)
    assert_accepted(guest_buy(olga, tier))
    assert len(mail.outbox) == sent + 1
    assert confirm_from_email(olga).status_code == 400
    assert_active_tickets(olga, ticketed)


def test_j8_cancelled_event(organizer: Organizer, outside: Outside) -> None:
    """A cancel without refunds keeps the paid ticket, ends every reservation and stops new places."""
    organizer.take_online_payments()
    event = organizer.event(requires_ticket=True)
    online = organizer.tier(event, payment_method="online", price="10")
    offline = organizer.tier(event, name="Transfer", payment_method="offline", price="10")
    paid, late, transfer, guest_of_staff, other = (person(name) for name in ("paid", "late", "wire", "list", "more"))
    _, session = _open_payment(paid, online)
    assert pay(session, 1000).status_code == 200
    reservation, late_session = _open_payment(late, online)
    assert_accepted(buy(transfer, offline))
    for known in (guest_of_staff, other):  # staff record answers for people whom the organization knows
        assert_accepted(act(known, "POST", "create_membership_request", slug=organizer.slug))
    recorded = {"user_id": str(guest_of_staff.pk), "status": "yes"}
    organizer.do("POST", "create_rsvp", recorded, event_id=event.pk)

    organizer.set_status(event, "cancelled")

    assert_active_tickets(paid, event)
    assert_no_place(late, event)
    assert_no_place(transfer, event)
    assert session_step(late, reservation).status_code == 404
    outside.stripe.refund.assert_not_called()
    assert pay(late_session, 1000).status_code == 200
    assert_no_place(late, event)
    outside.stripe.refund.assert_called_once()
    assert outside.stripe.refund.call_args.kwargs["amount"] == 1000

    assert_refused(buy(organizer.owner, offline), "event_is_not_open", "wait_for_event_to_open")
    assert_no_place(organizer.owner, event)
    refused = act(organizer.owner, "POST", "create_rsvp", {**recorded, "user_id": str(other.pk)}, event_id=event.pk)
    assert refused.status_code == 400, refused.content
    assert_no_place(other, event)

    answer = EventRSVP.objects.get(event=event, user=guest_of_staff)
    organizer.do("PUT", "update_rsvp", {"status": "no"}, event_id=event.pk, rsvp_id=answer.pk)
    assert_no_place(guest_of_staff, event)
    back = act(organizer.owner, "PUT", "update_rsvp", {"status": "yes"}, event_id=event.pk, rsvp_id=answer.pk)
    assert back.status_code == 400, back.content
    assert_no_place(guest_of_staff, event)
