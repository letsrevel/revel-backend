"""A publish and an org-visibility lowering serialize on the organization row (#1882).

Both paths lock the org row first (publish: ``FOR NO KEY UPDATE``, lowering: ``FOR UPDATE``). Each test pauses
one path while it holds the org lock and starts the other, which must wait. Whichever commits second then sees
the first one's result and refuses. In both orders the end state obeys the rule: a live public event never sits
in a staff-only org.

``transaction=True`` is required: each thread uses its own connection and must see the other's real commits
and lock waits, which the rollback-wrapped default ``django_db`` transaction (one connection) cannot provide.
"""

import typing as t
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.exceptions import OrgVisibilityBelowLiveEventsError, OrgVisibilityTooLowError
from events.models import Event, Organization
from events.schema import OrganizationProfileEditSchema
from events.service import event_update_service, organization_service
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner

pytestmark = pytest.mark.django_db(transaction=True)


def _org_lock(sql: str) -> bool:
    """The lowering path's lock on the organization row (``FOR UPDATE``)."""
    return "FOR UPDATE" in sql and 'FROM "events_organization"' in sql


def _publish_org_lock(sql: str) -> bool:
    """The publish path's lock on the organization row (``FOR NO KEY UPDATE``)."""
    return "FOR NO KEY UPDATE" in sql and 'FROM "events_organization"' in sql


@pytest.fixture
def draft_public_event(organization: Organization) -> Event:
    Organization.objects.filter(pk=organization.pk).update(visibility="unlisted")
    now = timezone.now()
    return Event.objects.create(
        organization=organization,
        name="Race event",
        slug="race-event-1882",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.DRAFT,
        start=now + timedelta(days=2),
        end=now + timedelta(days=2, hours=2),
    )


def _lower(organization: Organization, owner: RevelUser) -> t.Callable[[], t.Any]:
    def run() -> t.Any:
        org = Organization.objects.get(pk=organization.pk)
        payload = OrganizationProfileEditSchema(visibility=Organization.Visibility.STAFF_ONLY)
        return organization_service.update_organization(org, payload, requester=owner)

    return run


def _publish(event: Event) -> t.Callable[[], t.Any]:
    def run() -> t.Any:
        return event_update_service.update_status(Event.objects.get(pk=event.pk), Event.EventStatus.OPEN)

    return run


def test_publish_waits_for_a_lowering_and_is_then_refused(
    draft_public_event: Event, organization: Organization, organization_owner_user: RevelUser
) -> None:
    pause = _Pause(_org_lock)
    runner = _Runner()

    runner.start("lower", _lower(organization, organization_owner_user), pause)
    assert pause.reached.wait(timeout=10)
    publisher = runner.start("publish", _publish(draft_public_event))
    _assert_waits_on_lock(publisher)
    pause.release.set()
    runner.join()

    assert runner.outcome["lower"][0] == "ok", runner.outcome["lower"]
    status, exc = runner.outcome["publish"]
    assert status == "err" and isinstance(exc, OrgVisibilityTooLowError), runner.outcome["publish"]
    organization.refresh_from_db()
    draft_public_event.refresh_from_db()
    assert organization.visibility == Organization.Visibility.STAFF_ONLY
    assert draft_public_event.status == Event.EventStatus.DRAFT


def test_lowering_waits_for_a_publish_and_is_then_refused(
    draft_public_event: Event, organization: Organization, organization_owner_user: RevelUser
) -> None:
    pause = _Pause(_publish_org_lock)
    runner = _Runner()

    runner.start("publish", _publish(draft_public_event), pause)
    assert pause.reached.wait(timeout=10)
    lowerer = runner.start("lower", _lower(organization, organization_owner_user))
    _assert_waits_on_lock(lowerer)
    pause.release.set()
    runner.join()

    assert runner.outcome["publish"][0] == "ok", runner.outcome["publish"]
    status, exc = runner.outcome["lower"]
    assert status == "err" and isinstance(exc, OrgVisibilityBelowLiveEventsError), runner.outcome["lower"]
    organization.refresh_from_db()
    draft_public_event.refresh_from_db()
    assert organization.visibility == Organization.Visibility.UNLISTED
    assert draft_public_event.status == Event.EventStatus.OPEN
