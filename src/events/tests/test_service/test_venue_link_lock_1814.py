"""A tier link write waits for a sector delete in flight (#1814).

A sector delete holds the sector row ``FOR NO KEY UPDATE``. The foreign-key check of a link takes only
``FOR KEY SHARE`` at commit, which does not wait for it. ``lock_venue_link`` takes the stronger lock before the write,
so the write waits. The test holds the sector lock in a helper thread, then runs the write with a short
``lock_timeout``: a write that waits fails with ``OperationalError``.

``transaction=True``: the helper thread uses its own connection and must hold a real row lock.
"""

import threading
import typing as t

import pytest
from django.db import OperationalError, connection, transaction

from events.models import Event, Organization, TicketTier, Venue, VenueSector
from events.schema import EventEditSchema, TicketTierUpdateSchema
from events.service import event_update_service, ticket_service


@pytest.fixture
def sector(organization: Organization) -> VenueSector:
    """A sector of the event's organization."""
    venue = Venue.objects.create(organization=organization, name="Lock Venue", capacity=50)
    return VenueSector.objects.create(venue=venue, name="Floor", capacity=10)


@pytest.fixture
def sector_delete_in_flight(sector: VenueSector) -> t.Iterator[None]:
    """Hold the sector row ``FOR NO KEY UPDATE`` in another connection, as ``delete_sector`` does."""
    locked = threading.Event()
    done = threading.Event()
    errors: list[BaseException] = []

    def hold() -> None:
        try:
            with transaction.atomic():
                list(VenueSector.objects.select_for_update(no_key=True).filter(pk=sector.pk))
                locked.set()
                done.wait(timeout=30)
        except BaseException as exc:  # noqa: BLE001 - reported to the main thread below
            errors.append(exc)
            locked.set()
        finally:
            connection.close()

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert locked.wait(timeout=10), "the helper never took the sector lock"
        assert not errors, errors
        yield
    finally:
        done.set()
        thread.join(timeout=10)
    assert not errors, errors


@pytest.mark.django_db(transaction=True)
def test_update_ticket_tier_linking_a_locked_sector_waits(
    event_ticket_tier: TicketTier, sector: VenueSector, sector_delete_in_flight: None
) -> None:
    """A link to a sector that a delete holds blocks on the sector lock, and nothing is written."""
    with pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '500ms'")
        ticket_service.update_ticket_tier(
            event_ticket_tier, TicketTierUpdateSchema.model_validate({"sector_id": sector.pk})
        )

    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.sector_id is None


@pytest.fixture
def venue(organization: Organization) -> Venue:
    """A venue of the event's organization."""
    return Venue.objects.create(organization=organization, name="Lock Venue 2", capacity=50)


@pytest.fixture
def venue_delete_in_flight(venue: Venue) -> t.Iterator[None]:
    """Hold the venue row ``FOR NO KEY UPDATE`` in another connection, as ``delete_venue`` does."""
    locked = threading.Event()
    done = threading.Event()
    errors: list[BaseException] = []

    def hold() -> None:
        try:
            with transaction.atomic():
                list(Venue.objects.select_for_update(no_key=True).filter(pk=venue.pk))
                locked.set()
                done.wait(timeout=30)
        except BaseException as exc:  # noqa: BLE001 - reported to the main thread below
            errors.append(exc)
            locked.set()
        finally:
            connection.close()

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert locked.wait(timeout=10), "the helper never took the venue lock"
        assert not errors, errors
        yield
    finally:
        done.set()
        thread.join(timeout=10)
    assert not errors, errors


@pytest.mark.django_db(transaction=True)
def test_update_event_linking_a_locked_venue_waits(event: Event, venue: Venue, venue_delete_in_flight: None) -> None:
    """A venue link to a venue that a delete holds blocks on the venue lock, and nothing is written."""
    with pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '500ms'")
        event_update_service.update_event(event, EventEditSchema.model_validate({"venue_id": venue.pk}))

    event.refresh_from_db()
    assert event.venue_id is None
