"""An event copy and a delete of a row that it links serialize on that row (#1867).

The copy links the template's questionnaires, membership tiers and resources. Before, a delete of one of them at the
same moment failed the copy at commit (a deferred foreign key, a 500), or the copy failed the delete the same way.

``transaction=True``: each thread uses its own connection and must see the other's real commits and lock waits,
which the rollback-wrapped default ``django_db`` transaction cannot provide.
"""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from events.exceptions import EventCopyConflictError
from events.models import (
    AdditionalResource,
    Event,
    MembershipTier,
    Organization,
    OrganizationQuestionnaire,
    TicketTier,
)
from events.schema import MembershipTierCreateSchema
from events.service import organization_service
from events.service.duplication import duplicate_event
from events.tasks import generate_single_series_events_task
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from questionnaires.models import Questionnaire

LINKS = ["questionnaire", "restricted tier", "excluded tier", "granted tier", "resource"]


@pytest.fixture
def owner_client(organization: Organization) -> Client:
    token = str(RefreshToken.for_user(organization.owner).access_token)  # type: ignore[attr-defined]
    return Client(HTTP_AUTHORIZATION=f"Bearer {token}")


def _link(kind: str, event: Event, tier: TicketTier) -> t.Any:
    """Link a new row of ``kind`` to the template event or its ticket tier."""
    organization = event.organization
    if kind == "questionnaire":
        questionnaire = OrganizationQuestionnaire.objects.create(
            organization=organization, questionnaire=Questionnaire.objects.create(name="Q 1867")
        )
        questionnaire.events.add(event)
        return questionnaire
    if kind == "resource":
        resource = AdditionalResource.objects.create(
            organization=organization, name="R 1867", resource_type="text", text="Text"
        )
        resource.events.add(event)
        return resource
    if kind == "granted tier":
        granted = MembershipTier.objects.create(
            organization=organization, name="Day 1867", kind=MembershipTier.Kind.TEMPORARY
        )
        TicketTier.objects.filter(pk=tier.pk).update(grants_membership_tier=granted)
        return granted
    membership_tier = MembershipTier.objects.create(organization=organization, name="Gold 1867")
    if kind == "restricted tier":
        TicketTier.objects.filter(pk=tier.pk).update(purchasable_by=TicketTier.PurchasableBy.MEMBERS)
        tier.restricted_to_membership_tiers.add(membership_tier)
    else:
        tier.excluded_membership_tiers.add(membership_tier)
    return membership_tier


def _delete(client: Client, row: t.Any) -> int:
    """Delete ``row`` as the API does; return the response status."""
    if isinstance(row, MembershipTier):
        organization_service.delete_membership_tier(row)
        return 204
    if isinstance(row, OrganizationQuestionnaire):
        url = reverse("api:delete_org_questionnaire", kwargs={"org_questionnaire_id": row.pk})
    else:
        url = reverse("api:delete_organization_resource", kwargs={"slug": row.organization.slug, "resource_id": row.pk})
    return client.delete(url).status_code


def _copy(event_pk: t.Any) -> Event:
    with transaction.atomic():
        template = Event.objects.get(pk=event_pk)
        return duplicate_event(template, "Copy 1867", template.start + timedelta(days=7))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", LINKS)
def test_a_copy_waits_for_a_delete_in_flight_and_then_answers_409(
    event: Event, event_ticket_tier: TicketTier, owner_client: Client, kind: str
) -> None:
    """The delete has removed the row but not committed: the copy waits, answers 409 and writes nothing."""
    row = _link(kind, event, event_ticket_tier)
    runner = _Runner()
    pause = _Pause(lambda sql: sql.startswith(f'DELETE FROM "{row._meta.db_table}"'))
    runner.start("delete", lambda: _delete(owner_client, row), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never reached its DELETE"
        copy = runner.start("copy", lambda: _copy(event.pk))
        _assert_waits_on_lock(copy)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["delete"] == ("ok", 204)
    status, error = runner.outcome["copy"]
    assert status == "err" and isinstance(error, EventCopyConflictError), runner.outcome["copy"]
    assert error.status_code == 409
    assert not Event.objects.filter(name="Copy 1867").exists()
    # The hint is true: a second try works, without the link.
    assert _copy(event.pk).pk


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["questionnaire", "resource"])
def test_a_delete_answers_409_when_a_copy_in_flight_commits_a_new_link(
    event: Event, event_ticket_tier: TicketTier, owner_client: Client, kind: str
) -> None:
    """The copy holds the row when the delete starts: the delete waits, sees the new link and answers 409."""
    row = _link(kind, event, event_ticket_tier)
    through = type(row).events.through._meta.db_table
    runner = _Runner()
    pause = _Pause(lambda sql: sql.startswith(f'INSERT INTO "{through}"'))
    runner.start("copy", lambda: _copy(event.pk), pause)
    try:
        assert pause.reached.wait(timeout=10), "the copy never linked the row"
        delete = runner.start("delete", lambda: _delete(owner_client, row))
        _assert_waits_on_lock(delete)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["copy"][0] == "ok", runner.outcome["copy"]
    assert runner.outcome["delete"] == ("ok", 409)
    row.refresh_from_db()
    assert set(row.events.values_list("pk", flat=True)) == {event.pk, runner.outcome["copy"][1].pk}
    assert _delete(owner_client, row) == 204


@pytest.mark.django_db
def test_the_series_task_tries_again_after_a_copy_conflict(event: Event) -> None:
    """The conflict is gone on the next try, so the task must not stop until the next daily run."""
    with (
        patch(
            "events.service.recurrence_service.generate_series_events",
            side_effect=EventCopyConflictError(409, "conflict"),
        ),
        pytest.raises(Retry),
    ):
        generate_single_series_events_task.apply(args=(str(event.event_series_id),), throw=True)


@pytest.mark.django_db
def test_a_new_membership_tier_locks_the_organization_before_its_questionnaire(organization: Organization) -> None:
    """The series generation holds the organization when its copy locks the questionnaires."""
    questionnaire = OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=Questionnaire.objects.create(name="Apply 1867"),
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )
    payload = MembershipTierCreateSchema(name="New 1867", membership_questionnaire_id=questionnaire.pk)

    with CaptureQueriesContext(
        connection,
    ) as queries:
        organization_service.create_membership_tier(organization, payload)

    locked = [q["sql"].split(" FROM ")[1].split()[0] for q in queries if "FOR UPDATE" in q["sql"]]
    assert locked == ['"events_organization"', '"events_organizationquestionnaire"']
