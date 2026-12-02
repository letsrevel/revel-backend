"""Tests for ``OrganizationMilestone`` and its backfill (events/0163, #1681)."""

import importlib
import typing as t

import pytest
from django.apps.registry import Apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, Organization, OrganizationMilestone
from events.utils.milestone_backfill import backfill_organization_milestones

pytestmark = pytest.mark.django_db

Kind = OrganizationMilestone.Kind
migration = importlib.import_module("events.migrations.0163_backfill_organization_milestones")


def test_record_inserts_once(organization: Organization) -> None:
    """The first call inserts the row, a second call with the same kind does not."""
    assert OrganizationMilestone.record(organization, Kind.FIRST_EVENT_PUBLISHED) is True
    assert OrganizationMilestone.record(organization, Kind.FIRST_EVENT_PUBLISHED) is False
    assert OrganizationMilestone.objects.filter(organization=organization).count() == 1


def test_record_is_per_kind_and_organization(organization: Organization, user: RevelUser) -> None:
    """A different kind, and a different organization, each record a new row."""
    other = Organization.objects.create(name="Other", slug="other", owner=user)
    assert OrganizationMilestone.record(organization, Kind.FIRST_EVENT_PUBLISHED) is True
    assert OrganizationMilestone.record(organization, Kind.STRIPE_CONNECTED) is True
    assert OrganizationMilestone.record(other, Kind.FIRST_EVENT_PUBLISHED) is True


def _historical_apps() -> Apps:
    return MigrationExecutor(connection).loader.project_state(("events", "0163_backfill_organization_milestones")).apps


def _org(owner: RevelUser, slug: str, **kwargs: t.Any) -> Organization:
    return Organization.objects.create(name=slug, slug=slug, owner=owner, **kwargs)


def _event(org: Organization, status: str) -> Event:
    return Event.objects.create(
        organization=org,
        name=f"e-{status}",
        slug=f"e-{org.slug}-{status}",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        start=timezone.now(),
        status=status,
    )


def _kinds(org: Organization) -> set[str]:
    return set(OrganizationMilestone.objects.filter(organization=org).values_list("kind", flat=True))


def test_backfill_first_event_published(user: RevelUser) -> None:
    """An organization with any non-draft event gets the milestone. A draft-only one does not."""
    published = [_org(user, f"pub-{s}") for s in ("open", "closed", "cancelled")]
    for org, status in zip(published, ("open", "closed", "cancelled")):
        _event(org, status)
    draft_only = _org(user, "draft-only")
    _event(draft_only, "draft")
    _org(user, "no-events")

    migration.backfill_milestones(_historical_apps(), None)
    migration.backfill_milestones(_historical_apps(), None)  # idempotent

    for org in published:
        assert _kinds(org) == {"first_event_published"}
    assert _kinds(draft_only) == set()
    assert OrganizationMilestone.objects.count() == 3


def test_backfill_stripe_connected(user: RevelUser) -> None:
    """Only an organization that can take payments gets the milestone."""
    connected = _org(user, "ok", stripe_account_id="acct_1", stripe_charges_enabled=True, stripe_details_submitted=True)
    no_charges = _org(
        user, "nc", stripe_account_id="acct_2", stripe_charges_enabled=False, stripe_details_submitted=True
    )
    no_details = _org(
        user, "nd", stripe_account_id="acct_3", stripe_charges_enabled=True, stripe_details_submitted=False
    )
    no_account = _org(user, "na", stripe_charges_enabled=True, stripe_details_submitted=True)

    migration.backfill_milestones(_historical_apps(), None)

    assert _kinds(connected) == {"stripe_connected"}
    assert _kinds(no_charges) == _kinds(no_details) == _kinds(no_account) == set()


def test_backfill_skips_an_organization_bound_to_the_platform_account(user: RevelUser, settings: t.Any) -> None:
    """The platform binding is silent plumbing: neither the migration nor the post-deploy util records it."""
    settings.STRIPE_ACCOUNT = "acct_platform"
    bound = _org(
        user, "bound", stripe_account_id="acct_platform", stripe_charges_enabled=True, stripe_details_submitted=True
    )
    connected = _org(
        user, "own", stripe_account_id="acct_own", stripe_charges_enabled=True, stripe_details_submitted=True
    )

    migration.backfill_milestones(_historical_apps(), None)
    backfill_organization_milestones(Organization, Event, OrganizationMilestone)

    assert _kinds(bound) == set()
    assert _kinds(connected) == {"stripe_connected"}


def test_util_is_idempotent_and_follows_the_rules(user: RevelUser) -> None:
    """The shared util gives draft-only organizations nothing, connected ones stripe_connected, and runs twice."""
    published = _org(user, "u-pub")
    _event(published, "open")
    draft_only = _org(user, "u-draft")
    _event(draft_only, "draft")
    connected = _org(
        user, "u-conn", stripe_account_id="acct_u", stripe_charges_enabled=True, stripe_details_submitted=True
    )

    first = backfill_organization_milestones(Organization, Event, OrganizationMilestone)
    second = backfill_organization_milestones(Organization, Event, OrganizationMilestone)

    assert first == second == 2
    assert _kinds(published) == {"first_event_published"}
    assert _kinds(draft_only) == set()
    assert _kinds(connected) == {"stripe_connected"}
    assert OrganizationMilestone.objects.count() == 2
