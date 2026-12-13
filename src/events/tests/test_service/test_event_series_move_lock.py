"""A move of an event into a series waits for a delete of that series (#1784).

A series delete holds the series row ``FOR NO KEY UPDATE``. The foreign-key check of a move takes only
``FOR KEY SHARE``, which does not wait for it. ``lock_series_for_event_move`` takes the stronger lock, so the move
waits. Each test holds the target series lock in a helper thread, then runs the move with a short ``lock_timeout``:
a move that waits fails with ``OperationalError``.

``transaction=True``: the helper thread uses its own connection and must hold a real row lock.
"""

import threading
import typing as t

import pytest
from django.db import OperationalError, connection, transaction
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, EventSeries, Organization
from events.schema import EventEditSchema
from events.service import event_series_service, event_service


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def target_series(organization: Organization) -> EventSeries:
    """The series that the event moves into."""
    return EventSeries.objects.create(organization=organization, name="Target", slug="target")


@pytest.fixture
def series_delete_in_flight(target_series: EventSeries) -> t.Iterator[None]:
    """Hold the target series row ``FOR NO KEY UPDATE`` in another connection, as a series delete does."""
    locked = threading.Event()
    done = threading.Event()
    errors: list[BaseException] = []

    def hold() -> None:
        try:
            with transaction.atomic():
                list(EventSeries.objects.select_for_update(no_key=True, of=("self",)).filter(pk=target_series.pk))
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
        assert locked.wait(timeout=10), "the helper never took the series lock"
        assert not errors, errors
        yield
    finally:
        done.set()
        thread.join(timeout=10)
    assert not errors, errors


def _short_lock_timeout() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '500ms'")


@pytest.mark.django_db(transaction=True)
def test_update_event_moving_into_a_locked_series_waits(
    event: Event, target_series: EventSeries, series_delete_in_flight: None
) -> None:
    """A move into a series that a delete holds blocks on the series lock."""
    payload = EventEditSchema.model_validate({"visibility": event.visibility, "event_series_id": str(target_series.pk)})

    with pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
        _short_lock_timeout()
        event_service.update_event(event, payload)

    event.refresh_from_db()
    assert event.event_series_id != target_series.pk


@pytest.mark.django_db(transaction=True)
def test_update_event_without_a_series_does_not_wait(event: Event, series_delete_in_flight: None) -> None:
    """An edit that names no series takes no series lock, so a delete in flight does not block it."""
    payload = EventEditSchema.model_validate({"max_attendees": 7, "visibility": event.visibility})

    with transaction.atomic():
        _short_lock_timeout()
        updated = event_service.update_event(event, payload)

    assert updated.max_attendees == 7


@pytest.mark.django_db(transaction=True)
def test_admin_change_moving_into_a_locked_series_waits(
    event: Event, target_series: EventSeries, superuser: RevelUser, series_delete_in_flight: None
) -> None:
    """The admin change form takes the series lock before it validates the form."""
    client = Client()
    client.force_login(superuser)
    url = reverse("admin:events_event_change", args=[event.pk])

    with pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
        _short_lock_timeout()
        client.post(url, {"event_series": str(target_series.pk)})

    event.refresh_from_db()
    assert event.event_series_id != target_series.pk


@pytest.mark.django_db
@pytest.mark.parametrize("series_id", [None, "not-a-uuid"])
def test_lock_series_for_event_move_ignores_a_missing_or_invalid_id(
    series_id: str | None, organization: Organization, django_assert_num_queries: t.Any
) -> None:
    """``None`` and a value that is not a UUID run no query and do not raise."""
    with django_assert_num_queries(0):
        event_series_service.lock_series_for_event_move(series_id, organization.pk)


@pytest.mark.django_db(transaction=True)
def test_a_series_of_another_organization_is_not_locked(
    target_series: EventSeries, organization_owner_user: RevelUser, series_delete_in_flight: None
) -> None:
    """An edit that names another organization's series does not wait on it: ``Event.clean`` refuses it later."""
    other = Organization.objects.create(name="Other", slug="other", owner=organization_owner_user)

    with transaction.atomic():
        _short_lock_timeout()
        event_series_service.lock_series_for_event_move(target_series.pk, other.pk)
