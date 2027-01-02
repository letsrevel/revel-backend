"""Tests for the organization summary (#1683): the figures, the zones, the cadence and the privacy."""

import datetime
import decimal
import itertools
import json
import typing as t
from unittest.mock import MagicMock

import pytest
from django.db.models import Model
from django.utils import timezone

from accounts.models import RevelUser
from accounts.tasks.gdpr import delete_user_account
from events.models import (
    CancellationSource,
    Event,
    EventRSVP,
    Organization,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
    Payment,
    Refund,
    Ticket,
    TicketTier,
    Venue,
)
from questionnaires.models import Questionnaire, QuestionnaireEvaluation, QuestionnaireSubmission
from webhooks import catalog, tasks
from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.service import org_summary, summaries
from webhooks.service.summaries import latest_due_period
from webhooks.tests.helpers import make_destination

pytestmark = pytest.mark.django_db

UTC = datetime.UTC
D = decimal.Decimal
# Wed 2026-03-11 10:00 Vienna. The Vienna daily period is 2026-03-10: [Mar 9 23:00 UTC, Mar 10 23:00 UTC).
NOW = datetime.datetime(2026, 3, 11, 9, 0, tzinfo=UTC)
START = datetime.datetime(2026, 3, 9, 23, 0, tzinfo=UTC)
END = datetime.datetime(2026, 3, 10, 23, 0, tzinfo=UTC)
INSIDE = datetime.datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
OUTSIDE = datetime.datetime(2026, 3, 8, 12, 0, tzinfo=UTC)
LONG_AGO = datetime.datetime(2026, 1, 1, tzinfo=UTC)
SECRET_EMAIL = "attendee.secret@example.org"
SECRET_NAME = "Zebulon Quackenbush"


@pytest.fixture(autouse=True)
def _org_flag(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True


@pytest.fixture(autouse=True)
def drain(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    monkeypatch.setattr(tasks.drain, "delay", mock)
    return mock


_counter = itertools.count(1)


def stamp(instance: Model, when: datetime.datetime, field: str = "created_at") -> None:
    """Set a timestamp the model sets itself on create."""
    type(instance).objects.filter(pk=instance.pk).update(**{field: when})  # type: ignore[attr-defined]


def make_user(name: str = "") -> RevelUser:
    n = next(_counter)
    user = RevelUser.objects.create_user(username=f"user{n}", email=f"user{n}@example.org", password="x")
    if name:
        RevelUser.objects.filter(pk=user.pk).update(first_name=name.split()[0], last_name=name.split()[-1])
    return user


def make_org(slug: str) -> Organization:
    return Organization.objects.create(name=slug.title(), slug=slug, owner=make_user())


def make_event(org: Organization, **kwargs: t.Any) -> Event:
    n = next(_counter)
    fields: dict[str, t.Any] = {
        "organization": org,
        "name": f"Event {n}",
        "slug": f"event-{n}",
        "event_type": Event.EventType.PUBLIC,
        "visibility": Event.Visibility.PUBLIC,
        "max_attendees": 100,
        "start": NOW + datetime.timedelta(days=30),
        "status": Event.EventStatus.OPEN,
        "requires_ticket": True,
    }
    fields.update(kwargs)
    return Event.objects.create(**fields)


def make_tier(event: Event) -> TicketTier:
    return TicketTier.objects.create(
        event=event,
        name=f"Tier {next(_counter)}",
        price=D("40.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )


def make_ticket(
    event: Event, when: datetime.datetime, status: str = Ticket.TicketStatus.ACTIVE, user: RevelUser | None = None
) -> Ticket:
    user = user or make_user()
    ticket = Ticket.objects.create(
        event=event, user=user, tier=make_tier(event), status=status, guest_name=user.get_display_name()
    )
    stamp(ticket, when)
    return ticket


def make_payment(
    ticket: Ticket,
    when: datetime.datetime,
    amount: str = "40.00",
    currency: str = "EUR",
    status: str = Payment.PaymentStatus.SUCCEEDED,
) -> Payment:
    payment = Payment.objects.create(
        ticket=ticket,
        user=ticket.user,
        amount=D(amount),
        platform_fee=D("0.00"),
        currency=currency,
        status=status,
        stripe_session_id=f"cs_{ticket.pk}",
        stripe_payment_intent_id=f"pi_{ticket.pk}",
    )
    stamp(payment, when)
    return payment


def make_refund(payment: Payment, when: datetime.datetime, amount: str, status: str = "succeeded") -> Refund:
    refund = Refund.objects.create(
        payment=payment,
        amount=D(amount),
        currency=payment.currency,
        status=status,
        source=Refund.Source.ORGANIZER_API,
    )
    stamp(refund, when, "succeeded_at")
    return refund


def make_rsvp(event: Event, status: str, when: datetime.datetime) -> EventRSVP:
    rsvp = EventRSVP.objects.create(event=event, user=make_user(), status=status)
    stamp(rsvp, when)
    return rsvp


def make_pending_evaluation(org: Organization, status: str = "pending review") -> QuestionnaireEvaluation:
    questionnaire = Questionnaire.objects.create(name="Q", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    OrganizationQuestionnaire.objects.create(organization=org, questionnaire=questionnaire)
    submission = QuestionnaireSubmission.objects.create(
        questionnaire=questionnaire,
        user=make_user(),
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
    )
    return QuestionnaireEvaluation.objects.create(submission=submission, status=status)


def seed_org(org: Organization, when: datetime.datetime, *, secret: bool = False) -> None:
    """Seed one of each figure for ``org`` at ``when``. Counts: 3 tickets, 2 refunds, 3 RSVPs, 1 request."""
    event = make_event(org)
    buyer = make_user(SECRET_NAME) if secret else None
    if secret and buyer is not None:
        RevelUser.objects.filter(pk=buyer.pk).update(email=SECRET_EMAIL)
    ticket_a = make_ticket(event, when, user=buyer)
    ticket_b = make_ticket(event, when)
    ticket_c = make_ticket(event, when)
    make_ticket(event, when, status=Ticket.TicketStatus.CANCELLED)  # not attending
    make_ticket(event, OUTSIDE)  # outside the window
    pay_a = make_payment(ticket_a, when, "40.00", "EUR")
    pay_b = make_payment(ticket_b, when, "25.50", "EUR", Payment.PaymentStatus.REFUNDED)
    pay_c = make_payment(ticket_c, when, "10.00", "USD")
    make_payment(make_ticket(event, when), when, "99.00", "EUR", Payment.PaymentStatus.PENDING)  # not collected
    make_refund(pay_a, when, "5.00")
    make_refund(pay_c, when, "10.00")
    make_refund(pay_b, when, "7.00", status="failed")  # not succeeded
    make_refund(pay_b, OUTSIDE, "7.00")  # outside the window
    make_rsvp(event, "yes", when)
    make_rsvp(event, "yes", when)
    make_rsvp(event, "no", when)
    make_rsvp(event, "maybe", when)
    make_rsvp(event, "yes", OUTSIDE)
    request = OrganizationMembershipRequest.objects.create(organization=org, user=make_user())
    stamp(request, when)
    stamp(OrganizationMembershipRequest.objects.create(organization=org, user=make_user()), OUTSIDE)
    make_pending_evaluation(org)
    make_pending_evaluation(org, "approved")


@pytest.fixture
def org() -> Organization:
    return make_org("mine")


@pytest.fixture
def other_org() -> Organization:
    return make_org("other")


def make_org_destination(org: Organization, **kwargs: t.Any) -> Destination:
    fields: dict[str, t.Any] = {"summary_cadence": Destination.SummaryCadence.DAILY, "event_types": []}
    fields.update(kwargs)
    dest = make_destination(scope=Destination.Scope.ORGANIZATION, organization=org, **fields)
    Destination.objects.filter(pk=dest.pk).update(created_at=LONG_AGO)
    dest.refresh_from_db()
    return dest


def test_figures_match_direct_queries_and_exclude_other_orgs(org: Organization, other_org: Organization) -> None:
    seed_org(org, INSIDE)
    seed_org(other_org, INSIDE)  # must not leak into the figures of ``org``

    summary = org_summary.build_org_summary(org, START, END, NOW)

    window = {"created_at__gte": START, "created_at__lt": END}
    assert (
        summary.tickets_sold
        == 4
        == Ticket.objects.filter(event__organization=org, status__in=Ticket.ATTENDING_STATUSES, **window).count()
    )
    assert [(a.currency, a.amount) for a in summary.gross] == [("EUR", D("65.50")), ("USD", D("10.00"))]
    assert summary.refunds == 2
    assert [(a.currency, a.amount) for a in summary.refunded] == [("EUR", D("5.00")), ("USD", D("10.00"))]
    rsvps = EventRSVP.objects.filter(event__organization=org, **window)
    assert (summary.rsvps_yes, summary.rsvps_no, summary.rsvps_maybe) == (
        rsvps.filter(status="yes").count(),
        rsvps.filter(status="no").count(),
        rsvps.filter(status="maybe").count(),
    )
    assert (summary.rsvps_yes, summary.rsvps_no, summary.rsvps_maybe) == (2, 1, 1)
    assert (
        summary.membership_requests
        == 1
        == OrganizationMembershipRequest.objects.filter(organization=org, **window).count()
    )
    assert summary.pending_evaluations == 1
    assert not org_summary.is_empty(summary)


def test_a_period_whose_only_activity_is_a_removed_sale_is_sent(org: Organization) -> None:
    """The account deletion removes the ticket, but its money stays in the period (#2140)."""
    ended = timezone.now() - datetime.timedelta(days=200)  # past the 120 days, so the deletion keeps nothing
    event = make_event(org, start=ended - datetime.timedelta(hours=2), end=ended)
    buyer = make_user()
    make_payment(make_ticket(event, INSIDE, user=buyer), INSIDE)
    delete_user_account(str(buyer.pk))
    assert not Ticket.objects.exists()
    assert not Payment.objects.exists()
    make_org_destination(org)

    summary = org_summary.build_org_summary(org, START, END, NOW)

    assert summary.tickets_sold == 0
    assert [(a.currency, a.amount) for a in summary.gross] == [("EUR", D("40.00"))]
    assert not org_summary.is_empty(summary)
    assert summaries.dispatch_due_summaries(NOW) == 1
    payload = OutboundEvent.objects.get(type="organization.summary").payload
    assert payload["gross"] == [{"currency": "EUR", "amount": "40.00"}]


def test_a_group_ticket_is_one_ticket_sold_but_all_its_people_attend(org: Organization) -> None:
    """``tickets_sold`` counts a group once (its lead); ``attending`` still counts every person (#1770)."""
    event = make_event(org, start=NOW + datetime.timedelta(days=2))
    tier = make_tier(event)
    buyer = make_user()
    lead = Ticket.objects.create(event=event, user=buyer, tier=tier, guest_name="L")
    Ticket.objects.filter(pk=lead.pk).update(group_id=lead.pk)
    for name in ("B", "C"):
        Ticket.objects.create(event=event, user=buyer, tier=tier, guest_name=name, group_id=lead.pk)
    single = make_ticket(event, INSIDE)
    for ticket in Ticket.objects.filter(event=event):
        stamp(ticket, INSIDE)

    summary = org_summary.build_org_summary(org, START, END, NOW)

    assert Ticket.objects.filter(event=event).count() == 4
    assert summary.tickets_sold == 2
    assert [(e.name, e.attending) for e in summary.upcoming] == [(event.name, 4)]
    assert single.group_id is None


def test_event_cancellations_count_only_the_sweep_inside_the_window(org: Organization, other_org: Organization) -> None:
    event = make_event(org)
    cancelled = Ticket.TicketStatus.CANCELLED
    source = CancellationSource

    def cancelled_ticket(on: Event, when: datetime.datetime, src: str) -> None:
        ticket = make_ticket(on, INSIDE, status=cancelled)
        Ticket.objects.filter(pk=ticket.pk).update(cancellation_source=src, cancelled_at=when)

    cancelled_ticket(event, INSIDE, source.EVENT_CANCELLATION)
    cancelled_ticket(event, INSIDE, source.EVENT_CANCELLATION)
    cancelled_ticket(event, OUTSIDE, source.EVENT_CANCELLATION)  # outside the window
    cancelled_ticket(event, INSIDE, source.USER)  # another source
    cancelled_ticket(make_event(other_org), INSIDE, source.EVENT_CANCELLATION)  # another organization

    summary = org_summary.build_org_summary(org, START, END, NOW)

    assert summary.event_cancellations == 2
    assert not org_summary.is_empty(summary)


def test_upcoming_events(org: Organization, other_org: Organization, django_assert_max_num_queries: t.Any) -> None:
    venue = Venue.objects.create(organization=org, name="Hall", capacity=40)
    soon = NOW + datetime.timedelta(days=1)
    capped = make_event(org, name="Capped", start=soon, max_attendees=100, venue=venue)  # min(100, 40) = 40
    open_ended = make_event(org, name="Open", start=soon + datetime.timedelta(hours=1), max_attendees=0)
    make_ticket(capped, OUTSIDE)
    make_ticket(capped, OUTSIDE)
    make_ticket(capped, OUTSIDE, status=Ticket.TicketStatus.CANCELLED)
    make_rsvp(capped, "yes", OUTSIDE)
    make_rsvp(capped, "no", OUTSIDE)
    make_event(org, name="Too far", start=NOW + datetime.timedelta(days=8))
    make_event(org, name="Past", start=NOW - datetime.timedelta(hours=1))
    make_event(org, name="Draft", start=soon, status=Event.EventStatus.DRAFT)
    make_event(other_org, name="Elsewhere", start=soon)

    with django_assert_max_num_queries(12):
        summary = org_summary.build_org_summary(org, START, END, NOW)

    assert [(e.name, e.attending, e.capacity) for e in summary.upcoming] == [("Capped", 3, 40), ("Open", 0, None)]
    assert summary.upcoming_total == 2
    assert org_summary.is_empty(summary)  # snapshots do not make a period non-empty
    assert open_ended.effective_capacity == 0


def test_more_than_ten_upcoming_events_are_counted_and_rendered(org: Organization) -> None:
    for i in range(12):
        make_event(org, name=f"E{i:02d}", start=NOW + datetime.timedelta(hours=i + 1))
    dest = make_org_destination(org, send_empty_summary=True)

    assert summaries.dispatch_due_summaries(NOW) == 1

    event = OutboundEvent.objects.get(type="organization.summary")
    assert event.payload["upcoming_total"] == 12
    assert len(event.payload["upcoming"]) == 11
    description = catalog.render(event, dest).description
    assert "E09" in description
    assert "E10" not in description
    assert description.endswith("and 2 more")


def test_zones_put_a_late_row_in_different_local_days(org: Organization) -> None:
    """23:30 UTC on Mar 10 is 00:30 on Mar 11 in Vienna, but 19:30 on Mar 10 in New York."""
    seed_time = datetime.datetime(2026, 3, 10, 23, 30, tzinfo=UTC)
    make_ticket(make_event(org), seed_time)
    vienna = make_org_destination(org, name="v", timezone="Europe/Vienna", send_empty_summary=True)
    new_york = make_org_destination(org, name="ny", timezone="America/New_York", send_empty_summary=True)
    now = datetime.datetime(2026, 3, 11, 13, 0, tzinfo=UTC)  # 14:00 Vienna, 09:00 New York: both past 08:00

    for dest in (vienna, new_york):
        due = latest_due_period(dest, now)
        assert due is not None
        assert due.period_start.astimezone(UTC).day in (9, 10)
    assert org_summary.build_org_summary(org, *_period(vienna, now), now).tickets_sold == 0
    assert org_summary.build_org_summary(org, *_period(new_york, now), now).tickets_sold == 1

    assert summaries.dispatch_due_summaries(now) == 2
    sold = {d.destination_id: d.event.payload["tickets_sold"] for d in Delivery.objects.select_related("event").all()}
    assert sold == {vienna.pk: 0, new_york.pk: 1}
    ny_payload = Delivery.objects.get(destination=new_york).event.payload
    assert ny_payload["timezone"] == "America/New_York"


def _period(dest: Destination, now: datetime.datetime) -> tuple[datetime.datetime, datetime.datetime]:
    due = latest_due_period(dest, now)
    assert due is not None
    return due.period_start, due.period_end


def test_weekly_sends_once_on_monday(org: Organization) -> None:
    make_ticket(make_event(org), datetime.datetime(2026, 3, 4, 12, 0, tzinfo=UTC))
    make_org_destination(org, summary_cadence=Destination.SummaryCadence.WEEKLY)
    monday = datetime.datetime(2026, 3, 9, 8, 0, tzinfo=UTC)  # 09:00 Vienna, past the 08:00 hour

    assert summaries.dispatch_due_summaries(monday) == 1
    event = OutboundEvent.objects.get(type="organization.summary")
    assert event.payload["cadence"] == "weekly"
    assert event.payload["tickets_sold"] == 1
    assert event.organization == org

    for day in range(10, 16):  # Tue..Sun
        assert summaries.dispatch_due_summaries(datetime.datetime(2026, 3, day, 9, 0, tzinfo=UTC)) == 0
    assert summaries.dispatch_due_summaries(monday + datetime.timedelta(hours=1)) == 0  # dedup
    assert OutboundEvent.objects.filter(type="organization.summary").count() == 1


def test_empty_period_is_skipped_unless_wanted(org: Organization) -> None:
    make_pending_evaluation(org)  # a snapshot only
    make_event(org, start=NOW + datetime.timedelta(days=1))
    dest = make_org_destination(org)

    assert summaries.dispatch_due_summaries(NOW) == 0
    assert not OutboundEvent.objects.filter(type="organization.summary").exists()

    Destination.objects.filter(pk=dest.pk).update(send_empty_summary=True)
    assert summaries.dispatch_due_summaries(NOW) == 1
    payload = OutboundEvent.objects.get(type="organization.summary").payload
    assert payload["tickets_sold"] == 0
    assert payload["pending_evaluations"] == 1
    assert payload["dashboard_url"].endswith("/org/mine/admin")


def test_flag_off_skips_org_destinations_but_not_operator_ones(org: Organization, settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = False
    make_org_destination(org, send_empty_summary=True)
    operator = make_destination(summary_cadence=Destination.SummaryCadence.DAILY, event_types=[], name="op")
    Destination.objects.filter(pk=operator.pk).update(created_at=LONG_AGO, send_empty_summary=True)

    assert summaries.dispatch_due_summaries(NOW) == 1

    summary_types = ["operator.summary", "organization.summary"]
    assert list(OutboundEvent.objects.filter(type__in=summary_types).values_list("type", flat=True)) == [
        "operator.summary"
    ]
    assert Delivery.objects.get().destination == operator


def test_rendered_summary_has_no_email_or_name(org: Organization) -> None:
    seed_org(org, INSIDE, secret=True)
    make_ticket(make_event(org, start=NOW + datetime.timedelta(days=1)), OUTSIDE, user=make_user(SECRET_NAME))
    discord = make_org_destination(org, name="d")
    pushover = make_org_destination(org, name="p", provider=Destination.Provider.PUSHOVER)
    pushover.set_credentials({"app_token": "a", "user_key": "u"})
    pushover.save()

    assert summaries.dispatch_due_summaries(NOW) == 2

    for dest in (discord, pushover):
        event = Delivery.objects.get(destination=dest).event
        item = catalog.render(event, dest)
        text = json.dumps(event.payload) + item.title + item.description
        assert "Tickets sold: 4" in item.description
        for secret in (SECRET_EMAIL, SECRET_NAME, "Zebulon", "Quackenbush", "@example.org"):
            assert secret not in text
        assert "user_id" not in event.payload
