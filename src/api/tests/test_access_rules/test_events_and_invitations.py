"""Private and members-only events, invitations, invitation links and the waivers of an invitation."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import (
    TIER_KINDS,
    act,
    assert_accepted,
    assert_active_tickets,
    assert_guest_left_no_trace,
    assert_no_place,
    assert_refused,
    buy,
    buy_pass,
    buy_to_the_end,
    cart_fields,
    claim,
    confirm_from_email,
    guest_buy,
    guest_rsvp,
    places,
    review,
    rsvp,
    status_of,
    submit,
)
from api.tests.helpers.gaps import expect_when_built, not_built_yet
from api.tests.helpers.http import mailed_token
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.outside import Outside
from api.tests.helpers.viewers import person
from events.models import Event, EventInvitation, EventRSVP, EventToken, Ticket, TicketTier
from events.tests.payment_step_helpers import guest_session_step, pay

pytestmark = pytest.mark.django_db

_PAID_ONLINE: dict[str, t.Any] = TIER_KINDS["online"]


def _private_event(organizer: Organizer, **fields: t.Any) -> Event:
    return organizer.event(event_type="private", **fields)


def _ticket(holder: RevelUser | str, event: Event) -> Ticket:
    owner = {"user": holder} if isinstance(holder, RevelUser) else {"user__email": holder}
    return Ticket.objects.get(event=event, **owner)


def _request_invitation(asker: RevelUser, event: Event) -> t.Any:
    return act(asker, "POST", "create_invitation_request", event_id=event.pk)


@pytest.mark.parametrize("accepts_requests", [True, False])
@pytest.mark.parametrize("step", ["rsvp", "checkout"])
def test_a01_a_private_event_needs_an_invitation(organizer: Organizer, step: str, accepts_requests: bool) -> None:
    """A stranger is refused; the next step is to ask only when the event accepts invitation requests."""
    event = _private_event(organizer, requires_ticket=step == "checkout", accept_invitation_requests=accepts_requests)
    tier = organizer.tier(event) if step == "checkout" else None
    ana, ben = person("ana"), person("ben")
    organizer.invite(event, ben.email)

    def attend(guest: RevelUser) -> t.Any:
        return buy(guest, tier) if tier else rsvp(guest, event)

    assert_refused(attend(ana), "requires_invitation", "request_invitation" if accepts_requests else None)
    assert_no_place(ana, event)

    assert_accepted(attend(ben))
    if step == "checkout":
        assert_active_tickets(ben, event)
    else:
        assert places(ben, event) == (0, 1)


def _invited_only_tier(organizer: Organizer) -> tuple[Event, TicketTier]:
    event = _private_event(organizer, requires_ticket=True, can_attend_without_login=True)
    return event, organizer.tier(event, visibility="private", purchasable_by="invited")


def test_a02_a_link_gives_the_private_tier_only_after_the_claim(organizer: Organizer) -> None:
    """A signed-in person who holds a link must accept it before they can buy from the private tier."""
    event, tier = _invited_only_tier(organizer)
    code = organizer.link(event, tiers=[tier])
    ana = person("ana")

    assert buy(ana, tier, link=code).status_code == 404
    assert_no_place(ana, event)

    assert_accepted(claim(ana, code))
    assert_accepted(buy(ana, tier))
    assert_active_tickets(ana, event)


def test_a03_a_guest_with_the_link_buys_from_the_private_tier(organizer: Organizer) -> None:
    """A guest checkout with the link accepts it for the guest."""
    event, tier = _invited_only_tier(organizer)
    code = organizer.link(event, tiers=[tier])

    assert guest_buy("gabe@example.com", tier).status_code == 404
    assert_guest_left_no_trace("gabe@example.com", event)

    assert_accepted(guest_buy("gwen@example.com", tier, link=code))
    assert EventInvitation.objects.filter(event=event, user__email="gwen@example.com").exists()
    assert_accepted(confirm_from_email("gwen@example.com"))
    assert_active_tickets("gwen@example.com", event)


def test_a04_a_members_only_event_refuses_a_stranger(organizer: Organizer) -> None:
    """A stranger cannot check out and is asked to become a member."""
    event = organizer.event(event_type="members-only", requires_ticket=True)
    tier = organizer.tier(event)
    ana, ben = person("ana"), person("ben")
    organizer.add_member(ben)

    assert_refused(buy(ana, tier), "members_only", "become_member")
    assert_no_place(ana, event)

    assert_accepted(buy(ben, tier))
    assert_active_tickets(ben, event)


def test_a05_an_active_member_checks_out_at_a_members_only_event(organizer: Organizer) -> None:
    """An active member gets the ticket."""
    event = organizer.event(event_type="members-only", requires_ticket=True)
    tier = organizer.tier(event)
    ana = person("ana")
    organizer.add_member(ana)

    assert_accepted(buy(ana, tier))
    assert_active_tickets(ana, event)


def test_a06_a_rejected_invitation_request_is_final(organizer: Organizer) -> None:
    """A rejected request cannot be deleted or sent again; a pending one can be withdrawn and sent again."""
    event = _private_event(organizer, accept_invitation_requests=True)
    ana, ben = person("ana"), person("ben")
    rejected = assert_accepted(_request_invitation(ana, event))["id"]
    pending = assert_accepted(_request_invitation(ben, event))["id"]
    decision = act(organizer.owner, "POST", "reject_invitation_request", event_id=event.pk, request_id=rejected)
    assert decision.status_code == 204, decision.content

    for response in (
        act(ana, "DELETE", "delete_invitation_request", request_id=rejected),
        _request_invitation(ana, event),
    ):
        assert response.status_code == 400, response.content
    assert_refused(rsvp(ana, event), "invitation_request_rejected")
    assert_no_place(ana, event)

    assert act(ben, "DELETE", "delete_invitation_request", request_id=pending).status_code == 204
    again = assert_accepted(_request_invitation(ben, event))["id"]
    decision = act(organizer.owner, "POST", "approve_invitation_request", event_id=event.pk, request_id=again)
    assert decision.status_code in (200, 204), decision.content
    assert_accepted(rsvp(ben, event))
    assert places(ben, event) == (0, 1)


@pytest.mark.parametrize("step", ["rsvp", "checkout"])
def test_a21_a_link_that_waives_the_questionnaire_works_for_a_guest(organizer: Organizer, step: str) -> None:
    """The same guest is refused without the link and accepted with it."""
    event = organizer.event(can_attend_without_login=True, requires_ticket=step == "checkout")
    tier = organizer.tier(event) if step == "checkout" else None
    organizer.questionnaire(event)
    code = organizer.link(event, waives_questionnaire=True)
    email = "gwen@example.com"

    def attend(link: str | None) -> t.Any:
        return guest_buy(email, tier, link=link) if tier else guest_rsvp(email, event, link=link)

    assert_refused(attend(None), "questionnaire_missing", "complete_questionnaire")
    assert_guest_left_no_trace(email, event)

    assert_accepted(attend(code))
    assert_accepted(confirm_from_email(email))
    if step == "checkout":
        assert_active_tickets(email, event)
    else:
        assert places(email, event) == (0, 1)


@pytest.mark.parametrize("kind", TIER_KINDS)
def test_a22_a_questionnaire_waiver_gives_a_ticket_of_each_tier_kind(organizer: Organizer, kind: str) -> None:
    """An invitation that waives the questionnaire lets the person buy; a plain invitation does not."""
    organizer.take_online_payments()
    event = organizer.event(requires_ticket=True)
    tier = organizer.tier(event, **TIER_KINDS[kind])
    organizer.questionnaire(event)
    ana, ben = person("ana"), person("ben")
    organizer.invite(event, ana.email)
    organizer.invite(event, ben.email, waives_questionnaire=True)

    assert_refused(buy(ana, tier, **cart_fields(kind)), "questionnaire_missing", "complete_questionnaire")
    assert_no_place(ana, event)

    buy_to_the_end(ben, tier, kind)


def test_a23_a_membership_waiver_opens_the_public_tier_only(organizer: Organizer) -> None:
    """'No membership needed' gives the public tier, not the tier for members."""
    event = organizer.event(event_type="members-only", requires_ticket=True)
    public = organizer.tier(event, name="Public")
    members = organizer.tier(event, name="Members", purchasable_by="members")
    ana, ben = person("ana"), person("ben")
    organizer.invite(event, ana.email, waives_membership_required=True)
    organizer.add_member(ben)

    assert buy(ana, members).status_code == 403
    assert_no_place(ana, event)
    assert_accepted(buy(ben, members))
    assert_active_tickets(ben, event)

    assert_accepted(buy(ana, public))
    assert_active_tickets(ana, event)


def test_a24_a_late_application_waiver_leads_to_a_ticket(organizer: Organizer) -> None:
    """After the deadline only the person with the waiver can submit, be approved and buy."""
    event = organizer.event(requires_ticket=True)
    tier = organizer.tier(event)
    screening = organizer.questionnaire(event)
    ana, ben = person("ana"), person("ben")
    organizer.invite(event, ana.email, waives_apply_deadline=True)
    organizer.invite(event, ben.email)
    Event.objects.filter(pk=event.pk).update(apply_before=timezone.now() - timedelta(hours=1))

    refused = submit(ben, event, screening)
    assert refused.status_code == 400, refused.content
    assert "application deadline has passed" in refused.json()["detail"]
    assert_refused(buy(ben, tier), "application_deadline_passed")
    assert_no_place(ben, event)

    assert_accepted(submit(ana, event, screening))
    review(screening, ana, "approved")
    assert_accepted(buy(ana, tier))
    assert_active_tickets(ana, event)


def test_a25_a_late_rsvp_waiver_accepts_an_rsvp_after_the_deadline(organizer: Organizer) -> None:
    """Only the person with the waiver can answer after the RSVP deadline."""
    event = organizer.event()
    ana, ben = person("ana"), person("ben")
    organizer.invite(event, ana.email, waives_rsvp_deadline=True)
    organizer.invite(event, ben.email)
    Event.objects.filter(pk=event.pk).update(rsvp_before=timezone.now() - timedelta(hours=1))

    assert_refused(rsvp(ben, event), "rsvp_deadline_passed")
    assert_no_place(ben, event)

    assert_accepted(rsvp(ana, event))
    assert places(ana, event) == (0, 1)


def test_a26_a_complimentary_invitation_covers_one_free_ticket(organizer: Organizer) -> None:
    """A first cart of two is refused; one ticket is free and active; the next one costs the normal price."""
    organizer.take_online_payments()
    event = organizer.event(requires_ticket=True, max_tickets_per_user=None)
    tier = organizer.tier(event, **_PAID_ONLINE)
    ana, ben = person("ana"), person("ben")
    organizer.invite(event, ana.email, waives_purchase=True)
    organizer.invite(event, ben.email)

    refused = buy(ana, tier, 2)
    assert refused.status_code == 400, refused.content
    assert "complimentary invitation covers one ticket" in refused.json()["detail"]
    assert_no_place(ana, event)
    assert assert_accepted(buy(ben, tier, 2))["requires_payment"] is True

    assert assert_accepted(buy(ana, tier))["requires_payment"] is False
    assert_active_tickets(ana, event)
    assert _ticket(ana, event).price_paid == Decimal("0")
    assert assert_accepted(buy(ana, tier))["requires_payment"] is True


def test_a27_a_guest_with_a_complimentary_link_pays_the_normal_price(organizer: Organizer, outside: Outside) -> None:
    """The link makes the ticket free for a signed-in person, not for a guest."""
    organizer.take_online_payments()
    event = organizer.event(requires_ticket=True, can_attend_without_login=True)
    tier = organizer.tier(event, **_PAID_ONLINE)
    code = organizer.link(event, uses=2, waives_purchase=True)

    body = assert_accepted(guest_buy("gwen@example.com", tier, link=code))
    assert body["requires_payment"] is True
    url = assert_accepted(guest_session_step(body["reservation_id"]))["checkout_url"]
    assert outside.stripe.charged_minor_units() == 2500
    assert pay(url.rsplit("/", 1)[-1], 2500).status_code == 200
    assert_active_tickets("gwen@example.com", event)

    ana = person("ana")
    assert_accepted(claim(ana, code))
    assert assert_accepted(buy(ana, tier))["requires_payment"] is False
    assert_active_tickets(ana, event)


def test_a28_a_capacity_waiver_accepts_an_rsvp_to_a_full_event(organizer: Organizer) -> None:
    """Only the person with the waiver gets into a full event."""
    event = organizer.event(max_attendees=1)
    first, ana, ben = person("first"), person("ana"), person("ben")
    organizer.invite(event, ana.email, overrides_max_attendees=True)
    organizer.invite(event, ben.email)
    assert_accepted(rsvp(first, event))

    assert_refused(rsvp(ben, event), "event_is_full")
    assert_no_place(ben, event)

    assert_accepted(rsvp(ana, event))
    assert places(ana, event) == (0, 1)


def _sign_up(email: str) -> RevelUser:
    """Register and verify an account through the public routes."""
    account = {
        "email": email,
        "password1": "a-Strong-password-123!",
        "password2": "a-Strong-password-123!",
        "first_name": "Nova",
        "last_name": "Newcomer",
        "accept_toc_and_privacy": True,
    }
    assert_accepted(act(None, "POST", "register-account", account))
    assert_accepted(act(None, "POST", "verify-email", {"token": mailed_token(email, "/login/confirm-email")}))
    return RevelUser.objects.get(email=email)


def test_a30_waivers_apply_to_a_person_who_registers_after_the_invitation(organizer: Organizer) -> None:
    """An invitation to an unknown address keeps its waivers when that person registers."""
    event = organizer.event()
    organizer.questionnaire(event)
    organizer.invite(event, "nova@example.com", waives_questionnaire=True)
    organizer.invite(event, "plain@example.com")

    plain = _sign_up("plain@example.com")
    assert_refused(rsvp(plain, event), "questionnaire_missing", "complete_questionnaire")
    assert_no_place(plain, event)

    nova = _sign_up("nova@example.com")
    assert_accepted(rsvp(nova, event))
    assert places(nova, event) == (0, 1)


def test_a31_a_series_pass_still_needs_the_questionnaire_that_an_invitation_waives(organizer: Organizer) -> None:
    """An event invitation waives the questionnaire for the event, not for a pass that covers the event."""
    series = organizer.series()
    event = organizer.event(requires_ticket=True, event_series_id=str(series.pk), max_attendees=50)
    other = organizer.event(requires_ticket=True, event_series_id=str(series.pk), max_attendees=50)
    series_pass = organizer.series_pass(series, [organizer.tier(event), organizer.tier(other)])
    screening = organizer.questionnaire(event)
    ana = person("ana")
    organizer.invite(event, ana.email, waives_questionnaire=True)
    assert status_of(ana, event)["allowed"] is True

    assert_refused(buy_pass(ana, series_pass), "questionnaire_missing", "complete_questionnaire")
    assert_no_place(ana, event)
    assert_no_place(ana, other)

    assert_accepted(submit(ana, event, screening))
    review(screening, ana, "approved")
    assert_accepted(buy_pass(ana, series_pass))
    assert_active_tickets(ana, event)
    assert_active_tickets(ana, other)


def _guest_said_yes_through_a_link(organizer: Organizer, *, uses: int) -> tuple[Event, str]:
    event = _private_event(organizer, visibility="private", can_attend_without_login=True)
    code = organizer.link(event, uses=uses)
    assert_accepted(guest_rsvp("gwen@example.com", event, link=code))
    assert_accepted(confirm_from_email("gwen@example.com"))
    assert places("gwen@example.com", event) == (0, 1)
    return event, code


def _says_no(event: Event, code: str) -> bool:
    """The guest answers "no" and confirms by mail. ``False``: the link is refused because it has ended."""
    response = guest_rsvp("gwen@example.com", event, "no", link=code)
    if response.status_code == 410:
        return False
    assert_accepted(response)
    assert_accepted(confirm_from_email("gwen@example.com"))
    answer = EventRSVP.objects.get(event=event, user__email="gwen@example.com")
    return bool(answer.status == EventRSVP.RsvpStatus.NO)


def test_a99_a_guest_can_say_no_with_a_link_that_has_uses_left(organizer: Organizer) -> None:
    """A guest who said yes to a private event through a link can say no through it."""
    event, code = _guest_said_yes_through_a_link(organizer, uses=2)

    assert _says_no(event, code)
    assert_no_place("gwen@example.com", event)


@not_built_yet
@pytest.mark.parametrize("ended", ["used_up", "expired"])
def test_a99_a_guest_can_say_no_after_the_link_has_ended(organizer: Organizer, ended: str) -> None:
    """A guest can still say no when the yes used the link up, or when the link has expired since."""
    event, code = _guest_said_yes_through_a_link(organizer, uses=1 if ended == "used_up" else 2)
    if ended == "expired":
        EventToken.objects.filter(pk=code).update(expires_at=timezone.now() - timedelta(minutes=1))

    expect_when_built(_says_no(event, code), "a guest can take back a yes after the link has ended")
