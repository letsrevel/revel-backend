"""The holder paths issue no ticket for a covered event in draft, and keep issuing one for a closed event (#1645).

Three paths give an ACTIVE holder its covered-event tickets: the link extension task, the reconcile sweep and the
activation backfill. Each one leaves out a DRAFT event, as it leaves out a CANCELLED one. The sweep issues the ticket
when the event is OPEN or CLOSED again. A CLOSED event keeps its holders' coverage (owner decision on #1645).
"""

import typing as t
from unittest.mock import patch

import pytest

from accounts.models import RevelUser
from events.models import Event, HeldSeriesPass, SeriesPass, Ticket, TicketTier
from events.service import series_pass_event_checks, series_pass_service
from events.service.series_pass_purchase import SeriesPassPurchaseService
from events.tasks.series_pass import materialize_series_pass_holders, reconcile_series_pass_tickets
from events.tests.test_series_pass.covered_events import cover

pytestmark = pytest.mark.django_db

DRAFT = Event.EventStatus.DRAFT
CLOSED = Event.EventStatus.CLOSED
OPEN = Event.EventStatus.OPEN


@pytest.fixture(autouse=True)
def _no_emails() -> t.Iterator[None]:
    with (
        patch("notifications.signals.series_pass.send_series_pass_extended"),
        patch("events.service.series_pass_holder_service.send_series_pass_purchased"),
    ):
        yield


@pytest.fixture
def held_pass(series_pass: SeriesPass, three_upcoming: list[Event], revel_user: RevelUser) -> HeldSeriesPass:
    held = SeriesPassPurchaseService(series_pass, revel_user).purchase()
    assert isinstance(held, HeldSeriesPass)
    return held


@pytest.fixture
def pending_pass(series_pass: SeriesPass, three_upcoming: list[Event], revel_user: RevelUser) -> HeldSeriesPass:
    """A PENDING (offline) pass, so its confirmation runs the activation backfill."""
    series_pass.payment_method = TicketTier.PaymentMethod.OFFLINE
    series_pass.save(update_fields=["payment_method"])
    held = SeriesPassPurchaseService(series_pass, revel_user).purchase()
    assert isinstance(held, HeldSeriesPass)
    assert held.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING
    return held


def _has_ticket(held: HeldSeriesPass, event: Event) -> bool:
    return Ticket.objects.filter(held_pass=held, event=event).exists()


def _spy_on_the_event_lock() -> t.Any:
    """Wrap the event lock helper, to see which events reach the under-lock re-check."""
    real = series_pass_event_checks.lock_events_and_find_full
    return patch.object(series_pass_event_checks, "lock_events_and_find_full", wraps=real)


def _reached_the_lock(spy: t.Any, event: Event) -> bool:
    return any(event.pk in {e.pk for e in call.args[0]} for call in spy.call_args_list)


def _set_status_before_the_event_lock(event: Event, status: Event.EventStatus) -> t.Any:
    """Change ``event``'s status after the lock-free reads and before the event lock (#1496)."""
    real = series_pass_event_checks.lock_events_and_find_full

    def change_then_lock(*args: t.Any, **kwargs: t.Any) -> t.Any:
        Event.objects.filter(pk=event.pk).update(status=status)
        return real(*args, **kwargs)

    return patch.object(series_pass_event_checks, "lock_events_and_find_full", side_effect=change_then_lock)


@pytest.mark.parametrize(("status", "issued"), [(DRAFT, False), (CLOSED, True)], ids=["draft", "closed"])
def test_the_extension_task(
    series_pass: SeriesPass, held_pass: HeldSeriesPass, status: Event.EventStatus, issued: bool
) -> None:
    event, _ = cover(series_pass, "linked", days=10, status=status)

    with _spy_on_the_event_lock() as spy:
        materialize_series_pass_holders(str(series_pass.id), [str(event.id)])

    assert _has_ticket(held_pass, event) is issued
    # The lock-free read leaves a draft event out, so it never reaches the locks.
    assert _reached_the_lock(spy, event) is issued


@pytest.mark.parametrize(("status", "issued"), [(DRAFT, False), (CLOSED, True)], ids=["draft", "closed"])
def test_the_reconcile_sweep(
    series_pass: SeriesPass, held_pass: HeldSeriesPass, status: Event.EventStatus, issued: bool
) -> None:
    event, _ = cover(series_pass, "missed", days=10, status=status)

    with _spy_on_the_event_lock() as spy:
        assert reconcile_series_pass_tickets() == int(issued)

    assert _has_ticket(held_pass, event) is issued
    assert _reached_the_lock(spy, event) is issued


@pytest.mark.parametrize("reopened_to", [OPEN, CLOSED])
def test_the_sweep_issues_the_ticket_once_a_draft_event_reopens(
    series_pass: SeriesPass, held_pass: HeldSeriesPass, reopened_to: Event.EventStatus
) -> None:
    event, _ = cover(series_pass, "reopened", days=10, status=DRAFT)
    assert reconcile_series_pass_tickets() == 0

    Event.objects.filter(pk=event.pk).update(status=reopened_to)

    assert reconcile_series_pass_tickets() == 1
    assert _has_ticket(held_pass, event)


@pytest.mark.parametrize(("status", "issued"), [(DRAFT, False), (CLOSED, True)], ids=["draft", "closed"])
def test_the_activation_backfill(
    series_pass: SeriesPass, pending_pass: HeldSeriesPass, status: Event.EventStatus, issued: bool
) -> None:
    event, _ = cover(series_pass, "late", days=10, status=status)

    with _spy_on_the_event_lock() as spy:
        series_pass_service.confirm_held_pass_payment(pending_pass)

    assert _has_ticket(pending_pass, event) is issued
    assert _reached_the_lock(spy, event) is issued


def test_the_extension_skips_an_event_set_to_draft_before_the_lock(
    series_pass: SeriesPass, held_pass: HeldSeriesPass
) -> None:
    event, tier = cover(series_pass, "late-draft", days=10)

    with _set_status_before_the_event_lock(event, DRAFT):
        materialize_series_pass_holders(str(series_pass.id), [str(event.id)])

    assert not _has_ticket(held_pass, event)
    tier.refresh_from_db()
    assert tier.quantity_sold == 0


def test_the_backfill_skips_an_event_set_to_draft_before_the_lock(
    series_pass: SeriesPass, pending_pass: HeldSeriesPass
) -> None:
    event, tier = cover(series_pass, "late-draft", days=10)

    with _set_status_before_the_event_lock(event, DRAFT):
        series_pass_service.confirm_held_pass_payment(pending_pass)

    assert not _has_ticket(pending_pass, event)
    tier.refresh_from_db()
    assert tier.quantity_sold == 0
