"""The organization row is locked before a questionnaire, in a mode that an event copy can pass (#1867).

An event copy holds its questionnaires and takes ``KEY SHARE`` on the organization at commit. The series generation
of an auto-publishing series holds the organization before its copies. So every other path that needs both rows takes
the organization first, ``FOR NO KEY UPDATE``.

``transaction=True``: each thread uses its own connection and must see the other's real commits and lock waits,
which the rollback-wrapped default ``django_db`` transaction cannot provide.
"""

import typing as t
from datetime import timedelta

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from events.models import Event, EventSeries, MembershipTier, Organization, OrganizationQuestionnaire
from events.schema import MembershipTierCreateSchema, OrganizationEditSchema
from events.service import organization_service, recurrence_service
from events.service.duplication import duplicate_event
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from questionnaires.models import Questionnaire


@pytest.fixture
def questionnaire(organization: Organization) -> OrganizationQuestionnaire:
    return OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=Questionnaire.objects.create(name="Apply 1867"),
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )


@pytest.fixture
def linked_event(event: Event, questionnaire: OrganizationQuestionnaire) -> Event:
    """A draft event (it needs no visible organization) that has the questionnaire."""
    Event.objects.filter(pk=event.pk).update(status=Event.EventStatus.DRAFT)
    questionnaire.events.add(event)
    return event


def _locks(model: t.Any) -> t.Callable[[str], bool]:
    """A row lock statement on the table of ``model``, in any mode."""

    def predicate(sql: str) -> bool:
        _, sep, rest = sql.partition(" FROM ")
        return bool(sep) and " FOR " in rest and rest.split()[0] == f'"{model._meta.db_table}"'

    return predicate


def _copy(event: Event) -> Event:
    with transaction.atomic():
        template = Event.objects.get(pk=event.pk)
        return duplicate_event(template, "Copy 1867", template.start + timedelta(days=7))


def _create_tier(organization: Organization, questionnaire: OrganizationQuestionnaire) -> MembershipTier:
    payload = MembershipTierCreateSchema(name="New 1867", membership_questionnaire_id=questionnaire.pk)
    return organization_service.create_membership_tier(organization, payload)


def _update_organization(
    organization: Organization,
    questionnaire: OrganizationQuestionnaire,
    visibility: Organization.Visibility = Organization.Visibility.PUBLIC,
) -> Organization:
    fresh = Organization.objects.get(pk=organization.pk)
    payload = OrganizationEditSchema.model_validate(
        {"visibility": visibility, "default_membership_questionnaire_id": questionnaire.pk}
    )
    return organization_service.update_organization(fresh, payload, requester=fresh.owner)


def _race(first: t.Callable[[], t.Any], held: type[t.Any], second: t.Callable[[], t.Any]) -> _Runner:
    """Pause ``first`` on its lock of ``held``, let ``second`` wait on it, then let both end."""
    runner = _Runner()
    pause = _Pause(_locks(held))
    runner.start("first", first, pause)
    try:
        assert pause.reached.wait(timeout=10), "the first path never took its lock"
        _assert_waits_on_lock(runner.start("second", second))
    finally:
        pause.release.set()
        runner.join()
    return runner


def _assert_both_succeed(runner: _Runner) -> None:
    assert {key: outcome[0] for key, outcome in runner.outcome.items()} == {"first": "ok", "second": "ok"}, (
        runner.outcome
    )


@pytest.mark.django_db(transaction=True)
def test_a_new_tier_waits_for_a_copy_and_both_succeed(
    organization: Organization, linked_event: Event, questionnaire: OrganizationQuestionnaire
) -> None:
    runner = _race(
        lambda: _copy(linked_event), OrganizationQuestionnaire, lambda: _create_tier(organization, questionnaire)
    )

    _assert_both_succeed(runner)


@pytest.mark.django_db(transaction=True)
def test_an_organization_lowering_waits_for_a_copy_and_both_succeed(
    organization: Organization, linked_event: Event, questionnaire: OrganizationQuestionnaire
) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.PUBLIC)

    runner = _race(
        lambda: _copy(linked_event),
        OrganizationQuestionnaire,
        lambda: _update_organization(organization, questionnaire, Organization.Visibility.MEMBERS_ONLY),
    )

    _assert_both_succeed(runner)
    organization.refresh_from_db()
    assert organization.visibility == Organization.Visibility.MEMBERS_ONLY
    assert organization.default_membership_questionnaire_id == questionnaire.pk


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("held", [Organization, OrganizationQuestionnaire])
@pytest.mark.parametrize("update_first", [True, False])
def test_an_organization_update_and_a_new_tier_do_not_deadlock(
    organization: Organization, questionnaire: OrganizationQuestionnaire, update_first: bool, held: type[t.Any]
) -> None:
    def update() -> Organization:
        return _update_organization(organization, questionnaire)

    def create() -> MembershipTier:
        return _create_tier(organization, questionnaire)

    first, second = (update, create) if update_first else (create, update)

    _assert_both_succeed(_race(first, held, second))


@pytest.mark.django_db(transaction=True)
def test_an_organization_update_waits_for_the_series_task_without_the_questionnaire(
    organization: Organization, active_series: EventSeries, questionnaire: OrganizationQuestionnaire
) -> None:
    """The task holds the organization and needs the questionnaire next, so a waiting update must not hold it."""
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.PUBLIC)
    EventSeries.objects.filter(pk=active_series.pk).update(auto_publish=True)
    questionnaire.events.add(t.cast(Event, active_series.template_event))
    series = EventSeries.objects.get(pk=active_series.pk)
    runner = _Runner()
    pause = _Pause(_locks(Organization))
    runner.start("first", lambda: recurrence_service.generate_series_events(series), pause)
    try:
        assert pause.reached.wait(timeout=10), "the generation never locked the organization"
        _assert_waits_on_lock(runner.start("second", lambda: _update_organization(organization, questionnaire)))
        with transaction.atomic():  # NOWAIT: an error here means that the update holds the questionnaire
            assert OrganizationQuestionnaire.objects.select_for_update(nowait=True).get(pk=questionnaire.pk)
    finally:
        pause.release.set()
        runner.join()

    _assert_both_succeed(runner)
    assert runner.outcome["first"][1], "the generation created no occurrence"


@pytest.mark.django_db
def test_a_new_tier_locks_the_organization_before_its_questionnaire(
    organization: Organization, questionnaire: OrganizationQuestionnaire
) -> None:
    with CaptureQueriesContext(connection) as queries:
        _create_tier(organization, questionnaire)

    locked = [q["sql"] for q in queries if _locks(Organization)(q["sql"]) or _locks(type(questionnaire))(q["sql"])]
    assert "FOR NO KEY UPDATE" in locked[0] and _locks(Organization)(locked[0])
    assert _locks(OrganizationQuestionnaire)(locked[1])
