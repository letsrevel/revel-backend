"""A venue or sector deleted while an event is duplicated answers 409, not a 500 (#1858).

``duplicate_event`` copies the venue of the template event and the venue and sector of each tier. It locks these
rows (``venue_service.lock_venue_links``) before the first write. The tests delete a row "between the read and the
lock", as a concurrent delete that commits first does, and check that the copy answers 409 and writes nothing.
"""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time
from ninja.errors import HttpError
from ninja_jwt.tokens import RefreshToken

from events.models import Event, EventSeries, Organization, TicketTier, Venue, VenueSector
from events.service import recurrence_service, venue_service
from events.service.duplication import duplicate_event

pytestmark = pytest.mark.django_db

MESSAGE = "Another change to the same item happened at the same time. Please try again."


@pytest.fixture
def venue(organization: Organization) -> Venue:
    """A venue of the organization."""
    return Venue.objects.create(organization=organization, name="Hall", capacity=100)


@pytest.fixture
def sector(venue: Venue) -> VenueSector:
    """A sector of ``venue``."""
    return VenueSector.objects.create(venue=venue, name="Floor", capacity=10)


@pytest.fixture
def linked_event(event: Event, event_ticket_tier: TicketTier, venue: Venue, sector: VenueSector) -> Event:
    """The event, with the venue on the event and the venue and sector on its tier."""
    Event.objects.filter(pk=event.pk).update(venue=venue)
    TicketTier.objects.filter(pk=event_ticket_tier.pk).update(venue=venue, sector=sector)
    event.refresh_from_db()
    return event


@pytest.fixture
def foreign_venue(nonmember_user: t.Any) -> Venue:
    """A venue that belongs to another organization."""
    other_org = Organization.objects.create(name="Other Org", slug="other-org", owner=nonmember_user)
    return Venue.objects.create(organization=other_org, name="Foreign", capacity=10)


def _delete_before_lock(delete: t.Callable[[], t.Any]) -> t.Any:
    """Patch ``lock_venue_links`` so ``delete`` runs first, as a concurrent delete that commits before the lock."""
    real = venue_service.lock_venue_links

    def wrapper(*args: t.Any, **kwargs: t.Any) -> bool:
        delete()
        return real(*args, **kwargs)

    return patch.object(venue_service, "lock_venue_links", side_effect=wrapper)


def _assert_nothing_written(event: Event, events_before: int, tiers_before: int) -> None:
    assert Event.objects.count() == events_before
    assert TicketTier.objects.count() == tiers_before
    assert Event.objects.filter(pk=event.pk).exists()


def test_duplicate_copies_venue_and_sector_links(linked_event: Event, venue: Venue, sector: VenueSector) -> None:
    """Happy path: the copy and its tiers keep the venue and the sector."""
    new_event = duplicate_event(linked_event, "Copy", linked_event.start + timedelta(days=7))

    assert new_event.venue_id == venue.pk
    copied = list(new_event.ticket_tiers.filter(sector=sector))
    assert len(copied) == 1
    assert copied[0].venue_id == venue.pk


def test_duplicate_with_venue_deleted_before_lock_answers_409(linked_event: Event, venue: Venue) -> None:
    """The event venue is gone at the lock: 409, no event, no tier."""
    events_before, tiers_before = Event.objects.count(), TicketTier.objects.count()

    with _delete_before_lock(lambda: Venue.objects.filter(pk=venue.pk).delete()):
        with pytest.raises(HttpError) as exc:
            duplicate_event(linked_event, "Copy", linked_event.start + timedelta(days=7))

    assert exc.value.status_code == 409
    assert MESSAGE in str(exc.value.message)
    _assert_nothing_written(linked_event, events_before, tiers_before)


def test_duplicate_with_tier_sector_deleted_before_lock_answers_409(linked_event: Event, sector: VenueSector) -> None:
    """A tier sector is gone at the lock: 409, no event, no tier."""
    events_before, tiers_before = Event.objects.count(), TicketTier.objects.count()

    with _delete_before_lock(lambda: VenueSector.objects.filter(pk=sector.pk).delete()):
        with pytest.raises(HttpError) as exc:
            duplicate_event(linked_event, "Copy", linked_event.start + timedelta(days=7))

    assert exc.value.status_code == 409
    _assert_nothing_written(linked_event, events_before, tiers_before)


def test_duplicate_of_rsvp_only_event_ignores_tier_links(linked_event: Event, sector: VenueSector) -> None:
    """An RSVP-only template copies no tiers, so a missing tier sector does not block the copy."""
    Event.objects.filter(pk=linked_event.pk).update(requires_ticket=False)
    linked_event.refresh_from_db()

    with _delete_before_lock(lambda: VenueSector.objects.filter(pk=sector.pk).delete()):
        new_event = duplicate_event(linked_event, "Copy", linked_event.start + timedelta(days=7))

    assert new_event.pk != linked_event.pk


def test_duplicate_api_answers_409_when_venue_deleted(
    organization_owner_user: t.Any, linked_event: Event, venue: Venue
) -> None:
    """The duplicate route answers 409 with a detail, and writes no event."""
    refresh = RefreshToken.for_user(organization_owner_user)
    client = Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]
    events_before = Event.objects.count()
    url = reverse("api:duplicate_event", kwargs={"event_id": linked_event.pk})
    payload = {"name": "Copy", "start": (linked_event.start + timedelta(days=7)).isoformat()}

    with _delete_before_lock(lambda: Venue.objects.filter(pk=venue.pk).delete()):
        response = client.post(url, data=payload, content_type="application/json")

    assert response.status_code == 409, response.content
    assert MESSAGE in response.json()["detail"]
    assert Event.objects.count() == events_before


@freeze_time("2026-04-06 10:00:00")
def test_generate_series_events_answers_409_when_template_venue_deleted(
    active_series: EventSeries, venue: Venue
) -> None:
    """The materialization hits a deleted venue: 409 and no occurrence is created."""
    assert active_series.template_event is not None
    Event.objects.filter(pk=active_series.template_event.pk).update(venue=venue)
    active_series.template_event.refresh_from_db()
    events_before = Event.objects.count()

    with _delete_before_lock(lambda: Venue.objects.filter(pk=venue.pk).delete()):
        with pytest.raises(HttpError) as exc:
            recurrence_service.generate_series_events(active_series)

    assert exc.value.status_code == 409
    assert Event.objects.count() == events_before
    active_series.refresh_from_db()
    assert active_series.last_generated_until is None


def test_lock_venue_links_true_when_all_exist(organization: Organization, venue: Venue, sector: VenueSector) -> None:
    """All ids exist: True. ``None`` ids and no ids are ignored."""
    assert venue_service.lock_venue_links(organization.pk, venue_ids=[venue.pk, None], sector_ids=[sector.pk])
    assert venue_service.lock_venue_links(organization.pk)


def test_lock_venue_links_false_on_missing_ids(organization: Organization, venue: Venue, sector: VenueSector) -> None:
    """A deleted venue or sector makes the answer False."""
    venue_id, sector_id = venue.pk, sector.pk
    Venue.objects.filter(pk=venue_id).delete()

    assert not venue_service.lock_venue_links(organization.pk, venue_ids=[venue_id])
    assert not venue_service.lock_venue_links(organization.pk, sector_ids=[sector_id])


def test_lock_venue_links_counts_foreign_org_rows_as_missing(organization: Organization, foreign_venue: Venue) -> None:
    """Another organization's venue is not locked and counts as missing."""
    assert not venue_service.lock_venue_links(organization.pk, venue_ids=[foreign_venue.pk])


def test_lock_venue_links_locks_sectors_before_venues(
    organization: Organization, venue: Venue, sector: VenueSector
) -> None:
    """Lock order: the sector query (FOR NO KEY UPDATE) runs before the venue query."""
    with CaptureQueriesContext(connection) as ctx:
        assert venue_service.lock_venue_links(organization.pk, venue_ids=[venue.pk], sector_ids=[sector.pk])

    locks = [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
    assert len(locks) == 2
    assert 'FROM "events_venuesector"' in locks[0]
    assert 'FROM "events_venue"' in locks[1]
    assert "ORDER BY" in locks[0] and "ORDER BY" in locks[1]


def test_duplicate_of_stale_template_whose_venue_was_deleted_answers_409(linked_event: Event, venue: Venue) -> None:
    """Regression (#1858) without a patch: the caller loaded the template, then a venue delete committed.

    The instance still names the venue. Before the fix, the copy wrote the dead link and failed with a server error.
    """
    events_before, tiers_before = Event.objects.count(), TicketTier.objects.count()
    Venue.objects.filter(pk=venue.pk).delete()  # commits after the caller's read; ``linked_event`` is now stale
    assert linked_event.venue_id == venue.pk

    with pytest.raises(HttpError) as exc:
        duplicate_event(linked_event, "Copy", linked_event.start + timedelta(days=7))

    assert exc.value.status_code == 409
    assert MESSAGE in str(exc.value)
    _assert_nothing_written(linked_event, events_before, tiers_before)


def test_lock_venue_links_accepts_str_ids(organization: Organization, venue: Venue, sector: VenueSector) -> None:
    """Tier create and update pass ids from ``model_dump(mode="json")`` (``str``): existing rows must count as found."""
    assert venue_service.lock_venue_links(organization.pk, venue_ids=[str(venue.pk)], sector_ids=[str(sector.pk)])
    venue_service.lock_venue_link(organization.pk, venue_id=str(venue.pk), sector_id=str(sector.pk))
