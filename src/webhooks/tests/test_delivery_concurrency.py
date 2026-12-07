"""Tests for the row lock of the claim. They need a second real connection."""

import threading
import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, transaction

from webhooks.models import Delivery, Destination
from webhooks.providers.registry import get_provider
from webhooks.service import destinations
from webhooks.service.delivery import _claim, _process_batch
from webhooks.service.delivery_outcome import DrainState
from webhooks.tests.helpers import make_deliveries, make_delivery, make_destination, response


@pytest.mark.django_db(transaction=True)
def test_claim_skips_rows_locked_by_another_connection() -> None:
    """A real row lock held on a second connection must not block the claim: it takes only the free row.

    Needs ``transaction=True``: the lock is only visible to another connection after a real commit.
    """
    dest = make_destination()
    locked, free = make_deliveries(dest, 2)
    holding, release = threading.Event(), threading.Event()
    errors: list[BaseException] = []

    def hold_lock() -> None:
        try:
            with transaction.atomic():
                Delivery.objects.select_for_update().get(pk=locked.pk)
                holding.set()
                release.wait(timeout=30)
        except BaseException as exc:  # noqa: BLE001 - surface it in the main thread
            errors.append(exc)
            holding.set()
        finally:
            connection.close()

    thread = threading.Thread(target=hold_lock)
    thread.start()
    claimed: list[Delivery] = []
    try:
        assert holding.wait(timeout=10)
        # A bounded wait makes the claim fail, not hang, when skip_locked is missing.
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '2s'")
        claimed.extend(_claim(dest, get_provider(dest.provider)))
    finally:
        release.set()
        thread.join(timeout=10)
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = 0")

    assert not errors
    assert [d.pk for d in claimed] == [free.pk]
    locked.refresh_from_db()
    assert (locked.status, locked.attempts) == ("pending", 0)


@pytest.fixture
def send() -> t.Iterator[MagicMock]:
    """Mock the HTTP call where the engine looks it up."""
    with patch("webhooks.service.delivery.safe_request", return_value=response(204)) as mock:
        yield mock


@pytest.mark.django_db
def test_drain_after_disable_sends_nothing(send: MagicMock) -> None:
    """A batch claimed before a disable is not sent. The rows stay skipped and the drain stops (#1746)."""
    dest = make_destination()
    make_deliveries(dest, 2)
    provider = get_provider(dest.provider)
    claimed = _claim(dest, provider)
    destinations.set_enabled(dest, False)
    state = DrainState()

    _process_batch(dest, provider, claimed, state)

    send.assert_not_called()
    assert state.stop is True
    assert set(Delivery.objects.values_list("status", flat=True)) == {"skipped"}


@pytest.mark.django_db
def test_disabled_destination_with_sending_row_sends_nothing(send: MagicMock) -> None:
    """A row that a late fan-out insert left SENDING on a disabled destination is not sent."""
    dest = make_destination()
    make_delivery(dest)
    provider = get_provider(dest.provider)
    claimed = _claim(dest, provider)
    Destination.objects.filter(pk=dest.pk).update(enabled=False)
    state = DrainState()

    _process_batch(dest, provider, claimed, state)

    send.assert_not_called()
    assert state.stop is True
    assert Delivery.objects.get().status == "skipped"


@pytest.mark.django_db
def test_partial_batch_is_released_not_sent(send: MagicMock) -> None:
    """When one row of a claimed request left SENDING, the stale body is not sent. The live row goes back."""
    dest = make_destination()
    first, second = make_deliveries(dest, 2)
    provider = get_provider(dest.provider)
    claimed = _claim(dest, provider)
    Delivery.objects.filter(pk=first.pk).update(status=Delivery.Status.FAILED)
    state = DrainState()

    _process_batch(dest, provider, claimed, state)

    send.assert_not_called()
    assert state.stop is False
    second.refresh_from_db()
    assert (second.status, second.attempts) == ("pending", 0)


@pytest.mark.django_db
def test_enable_skips_a_late_pending_row_of_a_disabled_destination() -> None:
    """A late fan-out insert can leave a live row on a disabled destination. An enable must not revive it."""
    dest = make_destination(enabled=False, disabled_reason="disabled by the organization")
    late = make_delivery(dest)

    destinations.set_enabled(dest, True)

    late.refresh_from_db()
    assert late.status == Delivery.Status.SKIPPED
    dest.refresh_from_db()
    assert dest.enabled is True


@pytest.mark.django_db
def test_enable_of_an_enabled_destination_keeps_its_pending_rows() -> None:
    dest = make_destination()
    pending = make_delivery(dest)

    destinations.set_enabled(dest, True)

    pending.refresh_from_db()
    assert pending.status == Delivery.Status.PENDING
