"""An event deleted before the blacklist check is passed over, in the extension task and the backfill (#1869).

Before, the check of the first pending event raised ``Http404`` and the task stopped for the remaining holders.
"""

import typing as t
from unittest.mock import patch

import pytest

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Blacklist, Event, HeldSeriesPass, SeriesPass, Ticket
from events.service import series_pass_event_checks, series_pass_holder_service
from events.tasks.series_pass import materialize_series_pass_holders
from events.tests.test_series_pass.covered_events import cover

pytestmark = pytest.mark.django_db


def _holder(series_pass: SeriesPass, user: RevelUser) -> HeldSeriesPass:
    return HeldSeriesPass.objects.create(
        series_pass=series_pass,
        user=user,
        status=HeldSeriesPass.HeldSeriesPassStatus.ACTIVE,
        price_paid=series_pass.price,
    )


def _delete_before_check(doomed: Event) -> t.Any:
    """Delete ``doomed`` right before the refusal check, and put it first in the events that the check gets."""
    real = series_pass_event_checks.refuses_new_tickets

    def delete_then_check(held_pass: HeldSeriesPass, events: t.Iterable[Event]) -> t.Any:
        Event.objects.filter(pk=doomed.pk).delete()
        return real(held_pass, sorted(events, key=lambda event: event.pk != doomed.pk))

    return patch.object(series_pass_event_checks, "refuses_new_tickets", side_effect=delete_then_check)


def test_the_extension_skips_the_deleted_event_for_every_holder(
    series_pass: SeriesPass, revel_user_factory: RevelUserFactory
) -> None:
    doomed, _ = cover(series_pass, "doomed", days=5)
    kept, _ = cover(series_pass, "kept", days=6)
    holders = [_holder(series_pass, revel_user_factory()) for _ in range(2)]

    with _delete_before_check(doomed):
        materialize_series_pass_holders(str(series_pass.pk), [str(doomed.pk), str(kept.pk)])

    for holder in holders:
        assert list(Ticket.objects.filter(held_pass=holder).values_list("event_id", flat=True)) == [kept.pk]


def test_the_extension_ends_without_a_ticket_when_every_event_is_deleted(
    series_pass: SeriesPass, revel_user: RevelUser
) -> None:
    doomed, _ = cover(series_pass, "doomed", days=5)
    holder = _holder(series_pass, revel_user)

    with _delete_before_check(doomed):
        materialize_series_pass_holders(str(series_pass.pk), [str(doomed.pk)])

    assert not Ticket.objects.filter(held_pass=holder).exists()


def test_a_blacklisted_holder_is_still_refused_when_the_first_event_is_deleted(
    series_pass: SeriesPass, revel_user: RevelUser
) -> None:
    doomed, _ = cover(series_pass, "doomed", days=5)
    kept, _ = cover(series_pass, "kept", days=6)
    holder = _holder(series_pass, revel_user)
    organization = kept.organization
    Blacklist.objects.create(
        organization=organization, user=revel_user, email=revel_user.email, created_by=organization.owner
    )

    with _delete_before_check(doomed):
        materialize_series_pass_holders(str(series_pass.pk), [str(doomed.pk), str(kept.pk)])

    assert not Ticket.objects.filter(held_pass=holder).exists()


def test_the_backfill_skips_the_deleted_event(series_pass: SeriesPass, revel_user: RevelUser) -> None:
    doomed, _ = cover(series_pass, "doomed", days=5)
    kept, _ = cover(series_pass, "kept", days=6)
    holder = _holder(series_pass, revel_user)

    with _delete_before_check(doomed):
        series_pass_holder_service.backfill_missing_tickets(holder)

    assert list(Ticket.objects.filter(held_pass=holder).values_list("event_id", flat=True)) == [kept.pk]


def test_the_extension_skips_a_held_pass_deleted_during_the_run(
    series_pass: SeriesPass, revel_user_factory: RevelUserFactory
) -> None:
    """The first holder's turn deletes the pass of the second one: the third still gets the ticket."""
    event, _ = cover(series_pass, "covered", days=5)
    holders = [_holder(series_pass, revel_user_factory()) for _ in range(3)]
    order = list(HeldSeriesPass.objects.filter(series_pass=series_pass).values_list("pk", flat=True))
    real = series_pass_event_checks.refuses_new_tickets

    def check_then_delete(held_pass: HeldSeriesPass, events: t.Iterable[Event]) -> t.Any:
        if held_pass.pk == order[0]:
            HeldSeriesPass.objects.filter(pk=order[1]).delete()
        return real(held_pass, events)

    with patch.object(series_pass_event_checks, "refuses_new_tickets", side_effect=check_then_delete):
        materialize_series_pass_holders(str(series_pass.pk), [str(event.pk)])

    assert len(holders) == len(order)
    assert set(Ticket.objects.filter(event=event).values_list("held_pass_id", flat=True)) == {order[0], order[2]}
