"""Tests for the row lock of the claim. They need a second real connection."""

import threading

import pytest
from django.db import connection, transaction

from webhooks.models import Delivery
from webhooks.providers.registry import get_provider
from webhooks.service.delivery import _claim
from webhooks.tests.helpers import make_deliveries, make_destination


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
