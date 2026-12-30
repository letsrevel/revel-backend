"""Two payments that complete at the same time for carts of several tickets do not deadlock (#2072).

The webhook activates the tickets of a session one at a time, in Payment pk order, which is random. A ticket that
grants a day membership locks the ``Event``; every ticket then locks the ``TicketNumberSequence`` until the commit.
So the tiers and the events must be locked before the first number (``docs/engineering-notes.md``, "Lock order").

``transaction=True`` is required: each thread uses its own connection and must see the real lock waits and commits
of the other one.
"""

import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import transaction
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    MembershipRecord,
    MembershipTier,
    Organization,
    Payment,
    Ticket,
    TicketNumberSequence,
    TicketTier,
)
from events.service import day_member_service, ticket_service
from events.service.stripe_webhooks import StripeEventHandler
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from events.tests.test_series_pass.test_backfill import _completed_checkout_event

pytestmark = pytest.mark.django_db(transaction=True)

Kind = t.Literal["own", "person", "plain"]  # the buyer's day membership, another person's, no membership


@pytest.fixture
def paid_event(organization: Organization) -> Event:
    start = timezone.now() + timedelta(days=3)
    return Event.objects.create(
        organization=organization,
        name="Lock Event",
        slug="lock-event",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.OPEN,
        max_attendees=100,
        start=start,
        end=start + timedelta(hours=5),
        requires_ticket=True,
    )


@pytest.fixture
def make_cart(paid_event: Event) -> t.Callable[[int, list[Kind]], str]:
    """Create one buyer with a pending session. The Payment pks fix the order of the tickets."""
    day_tier = MembershipTier.objects.create(
        organization=paid_event.organization, name="Day", kind=MembershipTier.Kind.TEMPORARY
    )

    def tier(name: str, grants: MembershipTier | None) -> TicketTier:
        return TicketTier.objects.create(
            event=paid_event,
            name=name,
            price=Decimal("5"),
            currency="EUR",
            payment_method=TicketTier.PaymentMethod.ONLINE,
            grants_membership_tier=grants,
            max_tickets_per_user=5,
        )

    granting, plain = tier("Granting", day_tier), tier("Plain", None)

    def make(number: int, kinds: list[Kind]) -> str:
        session_id = f"cs_lock_{number}"
        buyer = RevelUser.objects.create_user(
            username=f"buyer-{number}", email=f"buyer-{number}@example.com", password="x", email_verified=True
        )
        for index, kind in enumerate(kinds):
            [ticket] = Ticket.objects.bulk_create(
                [
                    Ticket(
                        event=paid_event,
                        tier=plain if kind == "plain" else granting,
                        user=buyer,
                        status=Ticket.TicketStatus.PENDING,
                        guest_name="",
                    )
                ]
            )
            if kind == "person":
                day_member_service.add_person(ticket, "Ada Person", f"person-{number}@example.org")
            Payment.objects.create(
                id=uuid.UUID(int=number * 100 + index),
                ticket=ticket,
                user=buyer,
                stripe_session_id=session_id,
                amount=Decimal("5"),
                platform_fee=0,
                currency="EUR",
                status=Payment.PaymentStatus.PENDING,
            )
        return session_id

    return make


def _checkout_locks(event: Event, tier_name: str) -> t.Callable[[], None]:
    """The locks of a free checkout: the tier, the event, then the number sequence."""

    def run() -> None:
        with transaction.atomic():
            TicketTier.objects.select_for_update().get(event=event, name=tier_name)
            Event.objects.select_for_update().get(pk=event.pk)
            list(TicketNumberSequence.objects.select_for_update().filter(organization_id=event.organization_id))

    return run


def _pay(session_id: str) -> t.Callable[[], None]:
    def run() -> None:
        with transaction.atomic():
            event = _completed_checkout_event(session_id)
            StripeEventHandler(event).handle_checkout_session_completed(event)

    return run


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(["person", "own"], ["own", "person"], id="person-then-own"),
        pytest.param(["plain", "own"], ["own"], id="plain-then-own"),
        pytest.param(["plain"], ["own"], id="plain-only"),
        pytest.param(["person"], ["own"], id="person-only"),
    ],
)
def test_two_payments_at_the_same_time_both_complete(
    paid_event: Event, make_cart: t.Callable[[int, list[Kind]], str], first: list[Kind], second: list[Kind]
) -> None:
    session_a, session_b = make_cart(1, first), make_cart(2, second)
    # The first payment stops when it holds the number sequence of the organization.
    pause = _Pause(lambda sql: "FOR UPDATE" in sql and "events_ticketnumbersequence" in sql)
    runner = _Runner()

    runner.start("a", _pay(session_a), pause)
    assert pause.reached.wait(timeout=15), runner.outcome
    _assert_waits_on_lock(runner.start("b", _pay(session_b)))
    pause.release.set()
    runner.join()

    assert runner.outcome == {"a": ("ok", None), "b": ("ok", None)}
    tickets = Ticket.objects.filter(event=paid_event)
    total = len(first) + len(second)
    assert set(tickets.values_list("status", flat=True)) == {Ticket.TicketStatus.ACTIVE}
    numbers = tickets.order_by("ticket_number").values_list("ticket_number", flat=True)
    assert list(numbers) == list(range(1, total + 1))
    # One register entry for each own ticket, and none for another person before the check-in.
    assert MembershipRecord.objects.filter(ticket__event=paid_event).count() == (first + second).count("own")


@pytest.mark.parametrize(("kind", "tier_name"), [("own", "Granting"), ("person", "Granting"), ("plain", "Plain")])
def test_a_payment_and_a_checkout_of_the_same_tier_both_complete(
    paid_event: Event, make_cart: t.Callable[[int, list[Kind]], str], kind: Kind, tier_name: str
) -> None:
    """The ticket gets its status, then its number, so Postgres checks its foreign keys again at the commit.

    That check locks the tier and the event (``FOR KEY SHARE``) while the payment holds the number sequence.
    """
    session = make_cart(1, [kind])
    TicketNumberSequence.objects.create(organization=paid_event.organization, series="ORG")
    pause = _Pause(lambda sql: "FOR UPDATE" in sql and "events_ticketnumbersequence" in sql)
    runner = _Runner()

    runner.start("pay", _pay(session), pause)
    assert pause.reached.wait(timeout=15), runner.outcome
    _assert_waits_on_lock(runner.start("checkout", _checkout_locks(paid_event, tier_name)))
    pause.release.set()
    runner.join()

    assert runner.outcome == {"pay": ("ok", None), "checkout": ("ok", None)}


def test_a_staff_confirmation_and_a_payment_with_a_day_membership_both_complete(
    paid_event: Event, make_cart: t.Callable[[int, list[Kind]], str]
) -> None:
    """The day membership locks the event ``FOR NO KEY UPDATE``, so the commit of the confirmation does not wait."""
    make_cart(1, ["plain"])
    TicketTier.objects.filter(name="Plain").update(payment_method=TicketTier.PaymentMethod.OFFLINE)
    Payment.objects.all().delete()
    session = make_cart(2, ["own"])
    ticket = Ticket.objects.get(tier__name="Plain")
    pause = _Pause(lambda sql: "FOR UPDATE" in sql and "events_ticketnumbersequence" in sql)
    runner = _Runner()

    runner.start("confirm", lambda: ticket_service.confirm_ticket_payment(ticket).status, pause)
    assert pause.reached.wait(timeout=15), runner.outcome
    _assert_waits_on_lock(runner.start("pay", _pay(session)))
    pause.release.set()
    runner.join()

    assert runner.outcome == {"confirm": ("ok", Ticket.TicketStatus.ACTIVE), "pay": ("ok", None)}
