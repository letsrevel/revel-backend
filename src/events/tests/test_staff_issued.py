"""Tickets and RSVPs that staff give out: which events accept them, and what staff see about a banned person."""

import re
import typing as t
from datetime import timedelta

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    Event,
    EventRSVP,
    EventSeries,
    HeldSeriesPass,
    MembershipTier,
    Organization,
    OrganizationMember,
    Ticket,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
    WaitlistOffer,
)
from events.schema import TicketPurchaseItem
from events.service import guest, rsvp_admin_service
from events.service.seating import box_office
from events.tests.access_helpers import call, client_for
from events.tests.payment_step_helpers import (
    Response,
    ban,
    make_event,
    make_person,
    make_series_pass,
    make_tier,
    reserve_pass,
    set_member_status,
)
from telegram.models import TelegramUser

pytestmark = pytest.mark.django_db

_NOT_RUNNING = pytest.mark.parametrize("state", ["cancelled", "finished"])
_BAN = pytest.mark.parametrize("banned", ["blacklist", "status", None])
_YES, _NO, _MAYBE = EventRSVP.RsvpStatus.YES, EventRSVP.RsvpStatus.NO, EventRSVP.RsvpStatus.MAYBE


@pytest.fixture
def org(organization: Organization) -> Organization:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.save(update_fields=["visibility"])
    return organization


def _set_state(event: Event, state: str) -> None:
    """Put the event in a state: ``finished``, or one of the event statuses."""
    if state == "finished":
        now = timezone.now()
        Event.objects.filter(pk=event.pk).update(start=now - timedelta(hours=5), end=now - timedelta(minutes=1))
    else:
        Event.objects.filter(pk=event.pk).update(status=state)


def _member(org: Organization, name: str) -> RevelUser:
    person = make_person(name)
    tier, _ = MembershipTier.objects.get_or_create(organization=org, name="General membership")
    OrganizationMember.objects.create(organization=org, user=person, tier=tier)
    return person


def _ban(org: Organization, person: RevelUser, how: str | None) -> None:
    if how == "blacklist":
        assert ban(org, person.email).status_code == 201
    elif how == "status":
        response = set_member_status(org, person, OrganizationMember.MembershipStatus.BANNED)
        assert response.status_code == 200, response.content


# The event row lock of the staff paths: it lets the foreign-key check of another transaction pass.
_EVENT_LOCK = re.compile(r'FROM "events_event" .*FOR NO KEY UPDATE')


# --- Box office ---


def _seat(event: Event) -> VenueSeat:
    venue = Venue.objects.create(organization=event.organization, name="Hall")
    sector = VenueSector.objects.create(venue=venue, name="Stalls")
    Event.objects.filter(pk=event.pk).update(venue=venue)
    return VenueSeat.objects.create(sector=sector, label="A1", row_label="A", number=1, adjacency_index=0)


def _sell(event: Event, email: str, method: str = "at_the_door") -> Response:
    tier = make_tier(event)
    return call(
        client_for(event.organization.owner),
        "POST",
        "event_seating_sell",
        {"seat_id": str(_seat(event).pk), "tier_id": str(tier.pk), "payment_method": method, "email": email},
        event_id=event.pk,
    )


@_NOT_RUNNING
@pytest.mark.parametrize("method", ["at_the_door", "free"])
def test_box_office_refuses_a_cancelled_or_finished_event(org: Organization, state: str, method: str) -> None:
    event = make_event(org)
    _set_state(event, state)

    response = _sell(event, "walkup@example.com", method)

    assert response.status_code == 400, response.content
    assert state in response.json()["detail"]
    assert not Ticket.objects.filter(event=event).exists()
    assert not RevelUser.objects.filter(email="walkup@example.com").exists()


@pytest.mark.parametrize("state", [Event.EventStatus.DRAFT, Event.EventStatus.CLOSED])
def test_box_office_sells_for_a_draft_or_closed_event(org: Organization, state: str) -> None:
    event = make_event(org)
    _set_state(event, state)

    response = _sell(event, "walkup@example.com")

    assert response.status_code == 200, response.content
    assert Ticket.objects.get(event=event).status == Ticket.TicketStatus.ACTIVE


@_BAN
def test_box_office_sells_and_says_whether_the_holder_is_banned(org: Organization, banned: str | None) -> None:
    person = _member(org, "ada")
    _ban(org, person, banned)
    event = make_event(org)

    response = _sell(event, person.email)

    assert response.status_code == 200, response.content
    assert Ticket.objects.get(event=event, user=person).status == Ticket.TicketStatus.ACTIVE
    assert response.json().get("holder_banned") is (banned is not None)


def test_box_office_reports_a_banned_email_without_an_account(org: Organization) -> None:
    assert ban(org, "nobody@example.com").status_code == 201
    event = make_event(org)

    response = _sell(event, "nobody@example.com")

    assert response.status_code == 200, response.content
    assert Ticket.objects.get(event=event).user.guest is True
    assert response.json().get("holder_banned") is True


def test_box_office_refuses_an_event_cancelled_after_the_first_check(
    org: Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route loads an open event, then a cancel commits, then the sale runs. The event has no capacity limit."""
    event = make_event(org)
    real_resolve = box_office.resolve_recipient

    def cancelling_resolve(*args: t.Any, **kwargs: t.Any) -> RevelUser:
        _set_state(event, Event.EventStatus.CANCELLED)
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr("events.controllers.event_admin.seating.box_office.resolve_recipient", cancelling_resolve)

    response = _sell(event, "walkup@example.com")

    assert response.status_code == 400, response.content
    assert "cancelled" in response.json()["detail"]
    assert not Ticket.objects.filter(event=event).exists()
    assert not RevelUser.objects.filter(email="walkup@example.com").exists()


def test_box_office_locks_the_event_before_it_writes_the_ticket(org: Organization) -> None:
    """Also for an event without a capacity limit: a cancel waits for the sale, or is seen by it."""
    event = make_event(org)

    with CaptureQueriesContext(connection) as captured:
        assert _sell(event, "walkup@example.com").status_code == 200

    queries = [query["sql"] for query in captured]
    insert = next(i for i, sql in enumerate(queries) if sql.startswith('INSERT INTO "events_ticket"'))
    assert any(_EVENT_LOCK.search(sql) for sql in queries[:insert])


# --- Who counts as banned for an unknown holder ---


@pytest.mark.parametrize("known", [False, True], ids=["unknown", "known"])
@pytest.mark.parametrize("entry", ["email", "phone", "telegram", "link"])
def test_unknown_holder_is_reported_as_banned_only_by_email(org: Organization, entry: str, known: bool) -> None:
    """A known holder gets the full check. The box office and the check-in answer the same."""
    person = make_person("uma")
    RevelUser.objects.filter(pk=person.pk).update(phone_number="+43660111222", email="Uma@Example.com")
    person.refresh_from_db()
    TelegramUser.objects.create(user=person, telegram_id=4711, telegram_username="uma_tg")
    values: dict[str, t.Any] = {
        "email": {"email": "uma@example.com"},
        "phone": {"phone_number": "+43660111222"},
        "telegram": {"telegram_username": "uma_tg"},
        "link": {"telegram_username": "old_handle", "user": person},
    }
    Blacklist.objects.create(organization=org, created_by=org.owner, **values[entry])
    event = make_event(org)
    if known:
        EventRSVP.objects.create(event=make_event(org), user=person, status=EventRSVP.RsvpStatus.NO)

    sold = _sell(event, person.email)

    assert sold.status_code == 200, sold.content
    assert sold.json()["user"]["known"] is known
    expected = known or entry == "email"
    assert sold.json()["holder_banned"] is expected
    assert _check_in(event, sold.json()["id"])["holder_banned"] is expected


# --- Guest confirmation ---


def test_guest_banned_before_the_confirmation_gets_no_ticket(org: Organization) -> None:
    """The ticket confirmation checks the person again, on its own."""
    event = make_event(org)
    tier = make_tier(event, TicketTier.PaymentMethod.FREE, price=0)
    person = RevelUser.objects.create_user(username="gus@example.com", email="gus@example.com", guest=True)
    token = guest.create_guest_ticket_token(person, event.pk, tier.pk, [TicketPurchaseItem(guest_name="Gus")])
    assert ban(org, person.email).status_code == 201

    response = call(Client(), "POST", "confirm_guest_action", {"token": token})

    assert response.status_code == 400, response.content
    assert not Ticket.objects.filter(event=event).exists()


# --- Staff RSVP ---


def _staff_rsvp(event: Event, person: RevelUser, status: str) -> Response:
    payload = {"user_id": str(person.pk), "status": status}
    return call(client_for(event.organization.owner), "POST", "create_rsvp", payload, event_id=event.pk)


def _staff_change(rsvp: EventRSVP, status: str, note: str = "") -> Response:
    payload = {"status": status, "note": note}
    client = client_for(rsvp.event.organization.owner)
    return call(client, "PUT", "update_rsvp", payload, event_id=rsvp.event_id, rsvp_id=rsvp.pk)


@_NOT_RUNNING
@pytest.mark.parametrize("answer", [_YES, _NO, _MAYBE])
def test_staff_rsvp_refused_on_a_cancelled_or_finished_event(org: Organization, state: str, answer: str) -> None:
    event = make_event(org, requires_ticket=False)
    _set_state(event, state)

    response = _staff_rsvp(event, _member(org, "bo"), answer)

    assert response.status_code == 400, response.content
    assert state in response.json()["detail"]
    assert not EventRSVP.objects.filter(event=event).exists()


@pytest.mark.parametrize("state", [Event.EventStatus.DRAFT, Event.EventStatus.CLOSED])
def test_staff_rsvp_saved_on_a_draft_or_closed_event(org: Organization, state: str) -> None:
    event = make_event(org, requires_ticket=False)
    _set_state(event, state)

    response = _staff_rsvp(event, _member(org, "bo"), _YES)

    assert response.status_code == 200, response.content
    assert EventRSVP.objects.get(event=event).status == _YES


@_NOT_RUNNING
@pytest.mark.parametrize("before", [_NO, _MAYBE])
def test_staff_cannot_change_an_answer_to_yes_on_a_cancelled_or_finished_event(
    org: Organization, state: str, before: str
) -> None:
    event = make_event(org, requires_ticket=False)
    rsvp = EventRSVP.objects.create(event=event, user=_member(org, "bo"), status=before)
    _set_state(event, state)

    response = _staff_change(rsvp, _YES)

    assert response.status_code == 400, response.content
    assert state in response.json()["detail"]
    rsvp.refresh_from_db()
    assert rsvp.status == before


@_NOT_RUNNING
@pytest.mark.parametrize(("before", "after"), [(_YES, _NO), (_YES, _MAYBE), (_YES, _YES), (_NO, _NO)])
def test_staff_can_still_correct_an_rsvp_on_a_cancelled_or_finished_event(
    org: Organization, state: str, before: str, after: str
) -> None:
    event = make_event(org, requires_ticket=False)
    rsvp = EventRSVP.objects.create(event=event, user=_member(org, "bo"), status=before)
    _set_state(event, state)

    response = _staff_change(rsvp, after, note="corrected")

    assert response.status_code == 200, response.content
    rsvp.refresh_from_db()
    assert (rsvp.status, rsvp.note) == (after, "corrected")


def test_staff_rsvp_refused_when_the_event_is_cancelled_after_the_load(
    org: Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route loads an open event, then a cancel commits, then the RSVP is written."""
    event = make_event(org, requires_ticket=False)
    real_upsert = rsvp_admin_service.upsert_rsvp

    def late_upsert(loaded: Event, *args: t.Any) -> EventRSVP:
        _set_state(loaded, Event.EventStatus.CANCELLED)
        return real_upsert(loaded, *args)

    monkeypatch.setattr("events.controllers.event_admin.rsvps.rsvp_admin_service.upsert_rsvp", late_upsert)

    response = _staff_rsvp(event, _member(org, "bo"), _YES)

    assert response.status_code == 400, response.content
    assert not EventRSVP.objects.filter(event=event).exists()


def test_staff_yes_is_compared_with_the_answer_read_under_the_event_lock(org: Organization) -> None:
    """The route loads a YES, and the person's own NO commits while the staff YES waits for the event lock."""
    event = make_event(org, requires_ticket=False)
    rsvp = EventRSVP.objects.create(event=event, user=_member(org, "bo"), status=_YES)
    _set_state(event, Event.EventStatus.CANCELLED)

    def own_no_commits_at_the_lock(execute: t.Any, sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        result = execute(sql, params, many, context)
        if _EVENT_LOCK.search(sql):
            EventRSVP.objects.filter(pk=rsvp.pk).update(status=_NO)
        return result

    with connection.execute_wrapper(own_no_commits_at_the_lock):
        response = _staff_change(rsvp, _YES)

    # The row is not checked: the refusal also rolls back the simulated NO, which runs in the same transaction.
    assert response.status_code == 400, response.content


@_BAN
def test_staff_rsvp_is_saved_and_says_whether_the_person_is_banned(org: Organization, banned: str | None) -> None:
    person = _member(org, "bo")
    _ban(org, person, banned)
    event = make_event(org, requires_ticket=False)

    created = _staff_rsvp(event, person, _MAYBE)
    changed = _staff_change(EventRSVP.objects.get(event=event, user=person), _YES)

    assert (created.status_code, changed.status_code) == (200, 200), created.content + changed.content
    assert EventRSVP.objects.get(event=event, user=person).status == _YES
    assert created.json().get("holder_banned") is (banned is not None)
    assert changed.json().get("holder_banned") is (banned is not None)


# --- Check-in ---


def _check_in(event: Event, code: str) -> t.Any:
    client = client_for(event.organization.owner)
    response = call(client, "POST", "check_in_ticket", {"force": True}, event_id=event.pk, code=code)
    assert response.status_code == 200, response.content
    return response.json()


@_BAN
@pytest.mark.parametrize("method", [TicketTier.PaymentMethod.FREE, TicketTier.PaymentMethod.OFFLINE])
def test_check_in_says_whether_the_holder_is_banned(org: Organization, banned: str | None, method: str) -> None:
    """The offline ticket is unpaid: its check-in also confirms the payment."""
    person = _member(org, "cy")
    event = make_event(org)
    ticket = Ticket.objects.create(
        event=event,
        tier=make_tier(event, method, price=0 if method == TicketTier.PaymentMethod.FREE else 10),
        user=person,
        guest_name="Cy",
        status=Ticket.TicketStatus.ACTIVE if method == TicketTier.PaymentMethod.FREE else Ticket.TicketStatus.PENDING,
    )
    _ban(org, person, banned)

    body = _check_in(event, str(ticket.pk))

    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.CHECKED_IN
    assert body.get("holder_banned") is (banned is not None)


def test_member_card_check_in_says_that_the_holder_is_banned(org: Organization) -> None:
    person = _member(org, "cy")
    event = make_event(org)
    tier = make_tier(event, TicketTier.PaymentMethod.FREE, price=0)
    Ticket.objects.create(event=event, tier=tier, user=person, guest_name="Cy", status=Ticket.TicketStatus.ACTIVE)
    _ban(org, person, "status")
    member = OrganizationMember.objects.get(organization=org, user=person)

    body = _check_in(event, f"{OrganizationMember.QR_PREFIX}{member.pk}")

    assert body["kind"] == "checked_in"
    assert body.get("holder_banned") is True


def test_series_pass_check_in_says_that_the_holder_is_banned(org: Organization, event_series: EventSeries) -> None:
    person = _member(org, "cy")
    series_pass, events = make_series_pass(event_series, TicketTier.PaymentMethod.OFFLINE)
    assert reserve_pass(person, series_pass).status_code == 200
    held_pass = HeldSeriesPass.objects.get(user=person)
    confirm = {"series_id": event_series.pk, "held_pass_id": held_pass.pk}
    assert call(client_for(org.owner), "POST", "confirm_series_pass_payment", **confirm).status_code == 200
    _ban(org, person, "blacklist")

    body = _check_in(events[0], held_pass.qr_payload)

    assert body.get("holder_banned") is True


# --- Occurrence cancel ---


@pytest.mark.parametrize("already_cancelled", [False, True])
def test_cancelling_an_occurrence_ends_its_pending_waitlist_offers(
    org: Organization, event_series: EventSeries, already_cancelled: bool
) -> None:
    """Offers of another occurrence, and offers that are not pending, stay as they are."""
    occurrence, other = (make_event(org, event_series=event_series, waitlist_open=True) for _ in range(2))
    Event.objects.filter(pk=other.pk).update(start=occurrence.start + timedelta(days=7))
    if already_cancelled:
        _set_state(occurrence, Event.EventStatus.CANCELLED)
    pending, claimed = WaitlistOffer.WaitlistOfferStatus.PENDING, WaitlistOffer.WaitlistOfferStatus.CLAIMED
    ended, kept, done = (
        WaitlistOffer.objects.create(
            event=event,
            user=make_person(name),
            status=status,
            expires_at=timezone.now() + timedelta(hours=1),
            batch_id=event.pk,
        )
        for event, name, status in [(occurrence, "dee", pending), (other, "eli", pending), (occurrence, "fin", claimed)]
    )

    response = call(
        client_for(org.owner),
        "POST",
        "cancel_series_occurrence",
        {"occurrence_date": occurrence.start.isoformat()},
        slug=org.slug,
        series_id=event_series.pk,
    )

    assert response.status_code == 200, response.content
    for offer in (ended, kept, done):
        offer.refresh_from_db()
    assert ended.expires_at <= timezone.now() < kept.expires_at
    assert [ended.status, kept.status, done.status] == [
        WaitlistOffer.WaitlistOfferStatus.EXPIRED,
        pending,
        claimed,
    ]


def test_a_repeated_occurrence_cancel_reads_the_status_under_the_event_lock(
    org: Organization, event_series: EventSeries
) -> None:
    """A reopening of the event waits for the cancel, or is seen by it. So the cancel ends no offer of an open event."""
    occurrence = make_event(org, event_series=event_series)
    _set_state(occurrence, Event.EventStatus.CANCELLED)

    with CaptureQueriesContext(connection) as captured:
        response = call(
            client_for(org.owner),
            "POST",
            "cancel_series_occurrence",
            {"occurrence_date": occurrence.start.isoformat()},
            slug=org.slug,
            series_id=event_series.pk,
        )

    assert response.status_code == 200, response.content
    queries = [query["sql"] for query in captured]
    revoke = next(i for i, sql in enumerate(queries) if sql.startswith('UPDATE "events_waitlistoffer"'))
    reads = [sql for sql in queries[:revoke] if re.search(r'FROM "events_event" .*"start" = ', sql)]
    assert reads
    assert all(_EVENT_LOCK.search(sql) for sql in reads)
