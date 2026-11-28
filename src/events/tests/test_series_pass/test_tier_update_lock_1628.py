"""``update_ticket_tier`` locks the covering passes, then the tier row, and works on the locked row (#1628).

``transaction=True`` is required: each thread uses its own connection and must see the other's real commits and
lock waits.
"""

import typing as t
from decimal import Decimal

import pytest
from django.db import connection, transaction
from django.http import Http404
from django.test.utils import CaptureQueriesContext

from events.models import SeriesPass, TicketTier
from events.schema import TicketTierUpdateSchema
from events.service import ticket_service
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from events.tests.test_series_pass.covered_events import cover

pytestmark = pytest.mark.django_db(transaction=True)


def _row_lock_on(table: str) -> t.Callable[[str], bool]:
    return lambda sql: "FOR NO KEY UPDATE" in sql and f'FROM "{table}"' in sql


@pytest.fixture
def covered_tier(series_pass: SeriesPass) -> TicketTier:
    _, tier = cover(series_pass, "lock-1628", days=3)
    return tier


def test_the_update_locks_the_pass_before_the_tier(covered_tier: TicketTier) -> None:
    with CaptureQueriesContext(connection) as ctx:
        ticket_service.update_ticket_tier(covered_tier, TicketTierUpdateSchema(name="Renamed"))  # type: ignore[call-arg]

    sqls = [q["sql"] for q in ctx.captured_queries]
    first = {
        name: next(i for i, sql in enumerate(sqls) if match(sql))
        for name, match in (
            ("pass", _row_lock_on("events_seriespass")),
            ("tier", _row_lock_on("events_tickettier")),
            ("tier_write", lambda sql: sql.startswith('UPDATE "events_tickettier"')),
        )
    }
    assert first["pass"] < first["tier"] < first["tier_write"], first


def test_the_update_of_a_deleted_tier_is_a_404(covered_tier: TicketTier) -> None:
    stale = TicketTier.objects.get(pk=covered_tier.pk)
    TicketTier.objects.filter(pk=covered_tier.pk).delete()

    with pytest.raises(Http404):
        ticket_service.update_ticket_tier(stale, TicketTierUpdateSchema(name="Gone"))  # type: ignore[call-arg]


def test_a_stale_update_waits_for_the_tier_lock_and_uses_the_committed_row(covered_tier: TicketTier) -> None:
    """A concurrent change commits ONLINE while the update holds a stale OFFLINE row. The update waits for the
    lock, then reads the committed method: sending ONLINE is no change, so it needs no Stripe check."""
    stale = TicketTier.objects.get(pk=covered_tier.pk)
    stale.payment_method = TicketTier.PaymentMethod.OFFLINE  # what the caller read before the change
    holder_pause = _Pause(lambda sql: sql.startswith('UPDATE "events_tickettier"'))
    runner = _Runner()

    def change() -> None:
        with transaction.atomic():
            TicketTier.objects.select_for_update().get(pk=covered_tier.pk)
            TicketTier.objects.filter(pk=covered_tier.pk).update(
                payment_method=TicketTier.PaymentMethod.ONLINE, price=Decimal("10.00")
            )

    def update() -> TicketTier:
        payload = TicketTierUpdateSchema(name="Renamed", payment_method="online", price=Decimal("10.00"))  # type: ignore[call-arg, arg-type]
        return ticket_service.update_ticket_tier(stale, payload)

    runner.start("change", change, holder_pause)
    assert holder_pause.reached.wait(timeout=10)
    updater = runner.start("update", update)
    _assert_waits_on_lock(updater)
    holder_pause.release.set()
    runner.join()

    assert runner.outcome["change"][0] == "ok", runner.outcome["change"]
    assert runner.outcome["update"][0] == "ok", runner.outcome["update"]
    fresh = TicketTier.objects.get(pk=covered_tier.pk)
    assert (fresh.name, fresh.payment_method) == ("Renamed", TicketTier.PaymentMethod.ONLINE)
