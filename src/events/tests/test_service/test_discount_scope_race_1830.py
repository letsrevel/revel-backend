"""Concurrent scope edits of a discount code, and scope edits against a delete of a target (#1830).

``transaction=True``: each thread uses its own connection and must see the other's real commits and lock waits,
which the rollback-wrapped default ``django_db`` transaction cannot provide.
"""

import typing as t
from decimal import Decimal
from uuid import uuid4

import pytest
from django.http import Http404
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import DiscountCode, Event, EventSeries, Organization, TicketTier
from events.schema.discount_code import DiscountCodeCreateSchema, DiscountCodeUpdateSchema
from events.service import discount_code_service, event_series_service, event_update_service
from events.service.ticket_tier_deletion_service import delete_ticket_tier
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner

FIELDS = {"tier": "tier_ids", "series": "series_ids", "event": "event_ids"}


@pytest.fixture
def code(organization: Organization) -> DiscountCode:
    return DiscountCode.objects.create(
        organization=organization,
        code="RACE1830",
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
    )


@pytest.fixture
def targets(event: Event, event_series: EventSeries, event_ticket_tier: TicketTier) -> dict[str, t.Any]:
    return {"tier": event_ticket_tier, "series": event_series, "event": event}


def _edit(code_pk: t.Any, **fields: t.Any) -> DiscountCode:
    code = DiscountCode.objects.get(pk=code_pk)
    return discount_code_service.update_discount_code(code, DiscountCodeUpdateSchema.model_validate(fields))


def _delete(target: t.Any) -> None:
    fresh = type(target).objects.get(pk=target.pk)
    if isinstance(fresh, TicketTier):
        delete_ticket_tier(fresh)
    elif isinstance(fresh, EventSeries):
        event_series_service.delete_event_series(fresh)
    else:
        event_update_service.delete_event(fresh)


def _lock_of(model: t.Any) -> t.Callable[[str], bool]:
    """A lock statement on the table of ``model``, in any mode."""

    def predicate(sql: str) -> bool:
        _, sep, rest = sql.partition(" FROM ")
        return bool(sep) and " FOR " in rest and rest.split()[0] == f'"{model._meta.db_table}"'

    return predicate


@pytest.mark.django_db(transaction=True)
def test_the_second_of_two_scope_edits_replaces_the_first(
    code: DiscountCode, event: Event, organization: Organization
) -> None:
    """Before, both edits computed their change from the same links, and the scope became the union of both."""
    first, second = (
        Event.objects.create(organization=organization, name=name, slug=name, start=event.start, end=event.end)
        for name in ("first", "second")
    )
    code.events.add(event)
    runner = _Runner()
    pause = _Pause(lambda sql: sql.startswith(f'INSERT INTO "{DiscountCode.events.through._meta.db_table}"'))
    runner.start("first", lambda: _edit(code.pk, event_ids=[first.pk]), pause)
    try:
        assert pause.reached.wait(timeout=10), "the first edit never wrote its link"
        waiting = runner.start("second", lambda: _edit(code.pk, event_ids=[second.pk]))
        _assert_waits_on_lock(waiting)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["first"][0] == "ok", runner.outcome["first"]
    assert runner.outcome["second"][0] == "ok", runner.outcome["second"]
    assert list(code.events.values_list("pk", flat=True)) == [second.pk]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("kind", list(FIELDS))
def test_an_edit_waits_for_a_delete_of_its_target_and_then_answers_409(
    code: DiscountCode, targets: dict[str, t.Any], kind: str, linked: bool
) -> None:
    """The delete is never the deadlock victim, also when the code is already linked and the edit changes a scalar."""
    target = targets[kind]
    fields: dict[str, t.Any] = {FIELDS[kind]: [target.pk], "discount_value": Decimal("20")}
    if linked:
        _edit(code.pk, **{FIELDS[kind]: [target.pk]})
    runner = _Runner()
    pause = _Pause(_lock_of(type(target)))
    runner.start("delete", lambda: _delete(target), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never locked its target"
        edit = runner.start("edit", lambda: _edit(code.pk, **fields))
        _assert_waits_on_lock(edit)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]
    status, error = runner.outcome["edit"]
    assert status == "err" and isinstance(error, HttpError), runner.outcome["edit"]
    assert error.status_code == 409
    code.refresh_from_db()
    assert code.discount_value == Decimal("10")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", list(FIELDS))
def test_a_delete_waits_for_an_edit_in_flight_and_then_deactivates_the_code(
    code: DiscountCode, targets: dict[str, t.Any], kind: str
) -> None:
    """The edit holds the code: the delete waits, sees the new link and deactivates the code it leaves without scope."""
    target = targets[kind]
    runner = _Runner()
    pause = _Pause(_lock_of(DiscountCode))
    runner.start("edit", lambda: _edit(code.pk, **{FIELDS[kind]: [target.pk]}), pause)
    try:
        assert pause.reached.wait(timeout=10), "the edit never locked the code"
        delete = runner.start("delete", lambda: _delete(target))
        _assert_waits_on_lock(delete)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["edit"][0] == "ok", runner.outcome["edit"]
    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]
    code.refresh_from_db()
    assert (code.is_active, code.scope_required) == (False, True)


@pytest.mark.django_db(transaction=True)
def test_a_create_waits_for_a_delete_of_its_target_and_then_answers_409(
    organization: Organization, event: Event
) -> None:
    payload = DiscountCodeCreateSchema.model_validate(
        {
            "code": "NEW1830",
            "discount_type": DiscountCode.DiscountType.PERCENTAGE,
            "discount_value": Decimal("10"),
            "event_ids": [event.pk],
        }
    )
    runner = _Runner()
    pause = _Pause(_lock_of(Event))
    runner.start("delete", lambda: _delete(event), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never locked the event"
        create = runner.start("create", lambda: discount_code_service.create_discount_code(organization, payload))
        _assert_waits_on_lock(create)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]
    status, error = runner.outcome["create"]
    assert status == "err" and isinstance(error, HttpError) and error.status_code == 409, runner.outcome["create"]
    assert not DiscountCode.objects.filter(code="NEW1830").exists()


@pytest.mark.django_db
def test_a_scope_edit_of_a_deleted_code_raises_http404(code: DiscountCode, event: Event) -> None:
    DiscountCode.objects.filter(pk=code.pk).delete()

    with pytest.raises(Http404):
        discount_code_service.update_discount_code(
            code, DiscountCodeUpdateSchema.model_validate({"event_ids": [event.pk]})
        )


@pytest.mark.django_db
def test_an_edit_after_the_delete_of_the_organization_raises_http404(
    code: DiscountCode, organization: Organization
) -> None:
    """The edit loaded the code without its organization, as the controller does."""
    loaded = DiscountCode.objects.get(pk=code.pk)
    organization.delete()

    with pytest.raises(Http404):
        discount_code_service.update_discount_code(
            loaded, DiscountCodeUpdateSchema.model_validate({"discount_value": Decimal("20")})
        )


@pytest.mark.django_db
@pytest.mark.parametrize("field", list(FIELDS.values()))
def test_an_unknown_target_stays_a_400(code: DiscountCode, field: str) -> None:
    with pytest.raises(HttpError) as error:
        discount_code_service.update_discount_code(code, DiscountCodeUpdateSchema.model_validate({field: [uuid4()]}))
    assert error.value.status_code == 400


@pytest.fixture
def foreign_targets(nonmember_user: RevelUser, event: Event) -> dict[str, t.Any]:
    """A tier, a series and an event of another organization."""
    other = Organization.objects.create(name="Other 1830", slug="other-1830", owner=nonmember_user)
    series = EventSeries.objects.create(organization=other, name="Other series", slug="other-series")
    foreign = Event.objects.create(
        organization=other, name="Other event", slug="other-event", start=event.start, end=event.end
    )
    tier = TicketTier.objects.create(event=foreign, name="Other tier")
    return {"tier": tier, "series": series, "event": foreign}


@pytest.mark.django_db
@pytest.mark.parametrize("kind", list(FIELDS))
def test_a_target_of_another_organization_is_refused(
    organization: Organization,
    code: DiscountCode,
    targets: dict[str, t.Any],
    foreign_targets: dict[str, t.Any],
    kind: str,
) -> None:
    """An edit and a create answer 400 and write nothing, also when the list holds a valid target too."""
    ids = [targets[kind].pk, foreign_targets[kind].pk]

    with pytest.raises(HttpError) as edit_error:
        _edit(code.pk, **{FIELDS[kind]: ids})
    payload = DiscountCodeCreateSchema.model_validate(
        {
            "code": "FOREIGN1830",
            "discount_type": DiscountCode.DiscountType.PERCENTAGE,
            "discount_value": Decimal("10"),
            FIELDS[kind]: ids,
        }
    )
    with pytest.raises(HttpError) as create_error:
        discount_code_service.create_discount_code(organization, payload)

    assert (edit_error.value.status_code, create_error.value.status_code) == (400, 400)
    assert not (code.tiers.exists() or code.series.exists() or code.events.exists())
    assert not DiscountCode.objects.filter(code="FOREIGN1830").exists()
