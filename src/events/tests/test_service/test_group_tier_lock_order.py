"""Lock orders of group tickets (#1770): a group check-in, and a group tier write.

A group tier write locks the Event before the venue, like an event edit does.

The group check in ``TicketTier.clean()`` locks the Event row. A venue link locked before it would take
Venue -> Event, the reverse of ``update_event`` (Event -> Venue), and the two writes could deadlock.
"""

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier, Venue
from events.schema import TicketTierCreateSchema, TicketTierUpdateSchema
from events.service import ticket_service
from events.service.check_in_service import check_in_ticket
from events.tests.test_service.group_ticket_helpers import buy_group, lead_and_companions, make_event, make_tier

pytestmark = pytest.mark.django_db

_EVENT_LOCK = re.compile(r'^SELECT .* FROM "events_event" .*FOR (NO KEY )?UPDATE', re.DOTALL)
_VENUE_LOCK = re.compile(r'^SELECT .* FROM "events_venue" .*FOR (NO KEY )?UPDATE', re.DOTALL)


def _first(pattern: re.Pattern[str], sqls: list[str]) -> int:
    return next(i for i, sql in enumerate(sqls) if pattern.search(sql))


def _assert_event_locked_before_venue(ctx: CaptureQueriesContext) -> None:
    sqls = [q["sql"] for q in ctx.captured_queries]
    assert _first(_EVENT_LOCK, sqls) < _first(_VENUE_LOCK, sqls)


@pytest.fixture
def group_event(organization: Organization) -> Event:
    return make_event(organization)


@pytest.fixture
def venue(organization: Organization) -> Venue:
    return Venue.objects.create(organization=organization, name="Group Venue", capacity=50)


def test_group_tier_update_naming_a_venue_locks_the_event_first(group_event: Event, venue: Venue) -> None:
    tier = make_tier(group_event, TicketTier.PaymentMethod.OFFLINE)

    with CaptureQueriesContext(connection) as ctx:
        ticket_service.update_ticket_tier(tier, TicketTierUpdateSchema.model_validate({"venue_id": venue.pk}))

    _assert_event_locked_before_venue(ctx)


def test_group_tier_create_with_a_display_order_and_a_venue_locks_the_event_first(
    group_event: Event, venue: Venue
) -> None:
    payload = TicketTierCreateSchema.model_validate(
        {
            "name": "Pinned group",
            "payment_method": TicketTier.PaymentMethod.OFFLINE,
            "people_per_ticket": 2,
            "display_order": 5,
            "venue_id": venue.pk,
        }
    )

    with CaptureQueriesContext(connection) as ctx:
        ticket_service.create_ticket_tier(group_event, payload)

    _assert_event_locked_before_venue(ctx)


@pytest.mark.django_db(transaction=True)
def test_a_lead_scan_and_a_companion_scan_in_two_threads_check_in_once(
    group_event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """Both scans lock the whole group in the global order, so they queue: one wins, one reads the new status.

    transaction=True: the scans need real commits and real row locks from two connections; a test
    transaction would hide the lock wait (and a deadlock).
    """
    tickets = buy_group(
        group_event, make_tier(group_event, TicketTier.PaymentMethod.FREE, price=Decimal("0.00")), member_user
    )
    lead, companions = lead_and_companions(tickets)
    barrier = threading.Barrier(2)

    def scan(ticket: Ticket) -> str:
        try:
            barrier.wait(timeout=10)
            check_in_ticket(group_event, ticket.pk, organization_owner_user)
            return "ok"
        except HttpError as exc:
            return str(exc)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [f.result(timeout=30) for f in [pool.submit(scan, lead), pool.submit(scan, companions[0])]]

    assert sorted(outcomes, key=lambda o: o != "ok")[0] == "ok"
    assert outcomes.count("ok") == 1
    other = next(o for o in outcomes if o != "ok")
    assert other.startswith("This group ticket was already checked in at ") and other.endswith("(3 people).")
    assert set(Ticket.objects.filter(group_id=lead.pk).values_list("status", flat=True)) == {
        Ticket.TicketStatus.CHECKED_IN
    }


def test_a_group_check_in_locks_payments_then_tier_then_tickets(
    group_event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    tickets = buy_group(group_event, make_tier(group_event, TicketTier.PaymentMethod.OFFLINE), member_user)
    _lead, companions = lead_and_companions(tickets)

    with CaptureQueriesContext(connection) as ctx:
        check_in_ticket(group_event, companions[0].pk, organization_owner_user)

    sqls = [q["sql"] for q in ctx.captured_queries]
    pattern = r'^SELECT .* FROM "{}" .*FOR (NO KEY )?UPDATE'
    first = {
        name: next(i for i, sql in enumerate(sqls) if re.search(pattern.format(name), sql, re.DOTALL))
        for name in ("events_payment", "events_tickettier", "events_ticket")
    }
    assert first["events_payment"] < first["events_tickettier"] < first["events_ticket"]
