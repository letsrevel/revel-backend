"""An RSVP write waits for an event delete in flight (#1824).

An event delete holds the event row ``FOR UPDATE``. The foreign-key check of the RSVP insert takes only
``FOR KEY SHARE`` at commit, which does not wait for it. The RSVP paths lock the event first, so they wait. The test
holds the event lock in a helper thread, then runs the write with a short ``lock_timeout``: a write that waits fails
with ``OperationalError``.

``transaction=True``: the helper thread uses its own connection and must hold a real row lock.
"""

import threading
import typing as t
from datetime import datetime
from unittest.mock import patch

import pytest
from django.db import OperationalError, connection, transaction

from accounts.models import RevelUser
from events.models import Event, EventRSVP, Organization
from events.service import rsvp_admin_service
from events.service.event_manager import EventManager


@pytest.fixture
def rsvp_event(organization: Organization, next_week: datetime) -> Event:
    """A public event that takes RSVPs without a ticket."""
    return Event.objects.create(
        organization=organization,
        name="RSVP Lock Event",
        slug="rsvp-lock-event",
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        status=Event.EventStatus.OPEN,
        requires_ticket=False,
        start=next_week,
    )


@pytest.fixture
def event_delete_in_flight(rsvp_event: Event) -> t.Iterator[None]:
    """Hold the event row ``FOR UPDATE`` in another connection, as ``delete_event`` does."""
    locked = threading.Event()
    done = threading.Event()
    errors: list[BaseException] = []

    def hold() -> None:
        try:
            with transaction.atomic():
                list(Event.objects.select_for_update().filter(pk=rsvp_event.pk))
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
        assert locked.wait(timeout=10), "the helper never took the event lock"
        assert not errors, errors
        yield
    finally:
        done.set()
        thread.join(timeout=10)
    assert not errors, errors


@pytest.mark.django_db(transaction=True)
def test_event_manager_rsvp_waits_for_a_locked_event(
    rsvp_event: Event, nonmember_user: RevelUser, event_delete_in_flight: None
) -> None:
    """The member RSVP blocks on the event lock, and nothing is written."""
    manager = EventManager(nonmember_user, rsvp_event)

    # The write must not run: a write that only waits at commit (foreign-key check) would also time out.
    with (
        patch.object(EventRSVP, "save", side_effect=AssertionError("wrote before the event lock")),
        pytest.raises(OperationalError, match="lock timeout"),
        transaction.atomic(),
    ):
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '500ms'")
        manager.rsvp(EventRSVP.RsvpStatus.NO)

    assert EventRSVP.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_staff_upsert_rsvp_waits_for_a_locked_event(
    rsvp_event: Event, nonmember_user: RevelUser, event_delete_in_flight: None
) -> None:
    """The staff RSVP blocks on the event lock, and nothing is written."""
    # The write must not run: a write that only waits at commit (foreign-key check) would also time out.
    with (
        patch.object(EventRSVP, "save", side_effect=AssertionError("wrote before the event lock")),
        pytest.raises(OperationalError, match="lock timeout"),
        transaction.atomic(),
    ):
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '500ms'")
        rsvp_admin_service.upsert_rsvp(rsvp_event, nonmember_user, "no", "")

    assert EventRSVP.objects.count() == 0
