"""A discount code scope write and a series delete are serialized (#1812).

A series delete holds the series ``FOR NO KEY UPDATE`` and reads the codes scoped to it. A scope write
(``update_discount_code``) locks its targets first, in the delete's order (tier, series, event), so a link cannot
appear after the delete read the codes and leave the code org-wide when the cascade removes the link. The
deadlock-shape tests pause the delete before it reaches the series or the code row: a scope write that crossed the
global order would then deadlock with it.

``transaction=True``: each path runs on its own thread and connection and must see the other's real lock waits,
which the rollback-wrapped default ``django_db`` transaction cannot provide.
"""

import typing as t
from decimal import Decimal
from uuid import UUID

import pytest
from django.utils import timezone
from ninja.errors import HttpError

from events.models import Event, EventSeries, Organization, TicketTier
from events.models.discount_code import DiscountCode
from events.schema.discount_code import DiscountCodeUpdateSchema
from events.service.discount_code_service import update_discount_code
from events.service.event_series_service import delete_event_series
from events.service.event_update_service import delete_event
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from events.tests.test_service.test_cascade_delete_vs_duplicate import _lock_of

pytestmark = pytest.mark.django_db(transaction=True)


def _code(
    organization: Organization, *, events: t.Sequence[Event] = (), tiers: t.Sequence[TicketTier] = ()
) -> DiscountCode:
    code = DiscountCode.objects.create(
        code="RACE",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
    )
    code.events.set(events)
    code.tiers.set(tiers)
    return code


def _edit(code_pk: t.Any, series_ids: list[UUID], event_ids: list[UUID]) -> None:
    payload = DiscountCodeUpdateSchema.model_validate({"series_ids": series_ids, "event_ids": event_ids})
    update_discount_code(DiscountCode.objects.get(pk=code_pk), payload)


def _delete(series_pk: t.Any) -> None:
    delete_event_series(EventSeries.objects.get(pk=series_pk))


@pytest.fixture
def in_series(event: Event, event_series: EventSeries) -> Event:
    event.event_series = event_series
    event.save(update_fields=["event_series"])
    return event


@pytest.fixture
def outside_event(organization: Organization) -> Event:
    return Event.objects.create(organization=organization, name="Outside", slug="outside", start=timezone.now())


def test_a_scope_edit_waits_for_a_series_delete_and_the_code_ends_deactivated(
    organization: Organization, event_series: EventSeries, in_series: Event
) -> None:
    code = _code(organization, events=[in_series])
    runner = _Runner()
    pause = _Pause(_lock_of('"events_eventseries"', "FOR NO KEY UPDATE"))
    runner.start("delete", lambda: _delete(event_series.pk), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never locked the series"
        edit = runner.start("edit", lambda: _edit(code.pk, series_ids=[event_series.pk], event_ids=[in_series.pk]))
        _assert_waits_on_lock(edit)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]
    kind, error = runner.outcome["edit"]
    assert kind == "err" and isinstance(error, HttpError) and error.status_code == 400, runner.outcome["edit"]
    code.refresh_from_db()
    assert code.is_active is False
    assert not (code.events.exists() or code.series.exists() or code.tiers.exists())


def test_a_series_delete_waits_for_a_scope_edit_and_then_deactivates_the_code(
    organization: Organization, event_series: EventSeries, in_series: Event, outside_event: Event
) -> None:
    code = _code(organization, events=[outside_event])
    runner = _Runner()
    pause = _Pause(_lock_of('"events_eventseries"', "FOR NO KEY UPDATE"))
    runner.start("edit", lambda: _edit(code.pk, series_ids=[event_series.pk], event_ids=[]), pause)
    try:
        assert pause.reached.wait(timeout=10), "the edit never locked the series"
        deletion = runner.start("delete", lambda: _delete(event_series.pk))
        _assert_waits_on_lock(deletion)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["edit"][0] == "ok", runner.outcome["edit"]
    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]
    code.refresh_from_db()
    assert code.is_active is False
    assert not (code.events.exists() or code.series.exists() or code.tiers.exists())


def _edit_scope(code_pk: t.Any, **ids: list[UUID]) -> None:
    update_discount_code(DiscountCode.objects.get(pk=code_pk), DiscountCodeUpdateSchema.model_validate(ids))


def _assert_edit_refused_and_code_deactivated(runner: _Runner, code: DiscountCode) -> None:
    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]
    kind, error = runner.outcome["edit"]
    assert kind == "err" and isinstance(error, HttpError) and error.status_code == 400, runner.outcome["edit"]
    code.refresh_from_db()
    assert code.is_active is False


def test_a_tier_edit_waits_for_a_series_delete_without_a_deadlock(
    organization: Organization, event_series: EventSeries, in_series: Event
) -> None:
    """The delete holds the tier and waits for the series; the edit must not hold the series first (deadlock)."""
    tier = TicketTier.objects.create(event=in_series, name="VIP", price=0)
    code = _code(organization, events=[in_series])
    runner = _Runner()
    pause = _Pause(_lock_of('"events_tickettier"', "FOR UPDATE"))
    runner.start("delete", lambda: _delete(event_series.pk), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never locked the tier"
        edit = runner.start("edit", lambda: _edit_scope(code.pk, tier_ids=[tier.pk]))
        _assert_waits_on_lock(edit)
    finally:
        pause.release.set()
        runner.join()

    _assert_edit_refused_and_code_deactivated(runner, code)
    assert not (code.events.exists() or code.series.exists() or code.tiers.exists())


def test_an_event_edit_waits_for_an_event_delete_without_a_deadlock(organization: Organization, event: Event) -> None:
    """The delete holds the event and waits for the code row; the edit must not hold the code row first."""
    tier = TicketTier.objects.create(event=event, name="VIP", price=0)
    code = _code(organization, tiers=[tier])
    runner = _Runner()
    pause = _Pause(_lock_of('"events_event"', "FOR UPDATE"))
    runner.start("delete", lambda: delete_event(Event.objects.get(pk=event.pk)), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never locked the event"
        edit = runner.start("edit", lambda: _edit_scope(code.pk, event_ids=[event.pk]))
        _assert_waits_on_lock(edit)
    finally:
        pause.release.set()
        runner.join()

    _assert_edit_refused_and_code_deactivated(runner, code)
    assert not Event.objects.filter(pk=event.pk).exists()
