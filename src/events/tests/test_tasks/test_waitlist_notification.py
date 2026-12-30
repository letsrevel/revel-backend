"""Tests for send_waitlist_offer_notification_task."""

import concurrent.futures
import datetime as dt
import threading
import time
import typing as t
import uuid
from unittest import mock

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, WaitlistOffer
from events.service.waitlist_service import reactivate_admin_offer
from events.tasks import send_waitlist_offer_notification_task
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.dispatcher import create_notification

pytestmark = pytest.mark.django_db


# The task uses function-scoped imports to keep the events.tasks module loadable
# on the Celery worker without pulling notifications eagerly. Patch the signal at
# its source so the test does not rely on a module-level alias inside events.tasks.
_NOTIFICATION_REQUESTED_PATH = "notifications.signals.notification_requested.send"
_CREATE_NOTIFICATION_PATH = "notifications.service.signal_handlers.create_notification"


def _make_offer(event: Event, user: RevelUser, is_cutoff: bool = False) -> WaitlistOffer:
    return WaitlistOffer.objects.create(
        event=event,
        user=user,
        expires_at=timezone.now() + dt.timedelta(hours=24),
        batch_id=uuid.uuid4(),
        is_cutoff_batch=is_cutoff,
    )


def _notices(user: RevelUser) -> QuerySet[Notification]:
    return Notification.objects.filter(user=user, notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE)


def test_dispatches_with_correct_notification_type_and_user(event: Event, revel_user_factory: RevelUserFactory) -> None:
    u = revel_user_factory()
    offer = _make_offer(event, u)

    result = send_waitlist_offer_notification_task(str(offer.id))

    assert result["status"] == "sent"
    assert _notices(u).get().context["offer_id"] == str(offer.id)


def test_context_payload_has_required_fields(event: Event, revel_user_factory: RevelUserFactory) -> None:
    u = revel_user_factory()
    offer = _make_offer(event, u)

    with mock.patch(_NOTIFICATION_REQUESTED_PATH) as mocked:
        send_waitlist_offer_notification_task(str(offer.id))

    ctx = mocked.call_args.kwargs["context"]
    required = {
        "event_id",
        "event_name",
        "event_start",
        "event_start_formatted",
        "event_url",
        "organization_id",
        "organization_name",
        "offer_id",
        "expires_at",
        "expires_at_formatted",
        "time_remaining_formatted",
        "is_cutoff_batch",
    }
    assert required.issubset(ctx.keys())
    assert ctx["event_id"] == str(event.id)
    assert ctx["offer_id"] == str(offer.id)
    assert ctx["is_cutoff_batch"] is False


def test_marks_notified_at(event: Event, revel_user_factory: RevelUserFactory) -> None:
    u = revel_user_factory()
    offer = _make_offer(event, u)

    send_waitlist_offer_notification_task(str(offer.id))

    offer.refresh_from_db()
    assert offer.notified_at is not None


def test_skips_non_pending_offer(event: Event, revel_user_factory: RevelUserFactory) -> None:
    u = revel_user_factory()
    offer = _make_offer(event, u)
    offer.status = WaitlistOffer.WaitlistOfferStatus.EXPIRED
    offer.save(update_fields=["status"])

    with mock.patch(_NOTIFICATION_REQUESTED_PATH) as mocked:
        result = send_waitlist_offer_notification_task(str(offer.id))

    assert result["status"] == "skipped"
    mocked.assert_not_called()


def test_skips_already_expired_pending_offer(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """PENDING offers past their ``expires_at`` (zombie rows) are not notified."""
    u = revel_user_factory()
    offer = WaitlistOffer.objects.create(
        event=event,
        user=u,
        expires_at=timezone.now() - dt.timedelta(minutes=1),
        batch_id=uuid.uuid4(),
    )
    assert offer.status == WaitlistOffer.WaitlistOfferStatus.PENDING  # past expiry, not yet swept

    with mock.patch(_NOTIFICATION_REQUESTED_PATH) as mocked:
        result = send_waitlist_offer_notification_task(str(offer.id))

    assert result == {"status": "skipped", "offer_id": str(offer.id)}
    mocked.assert_not_called()


def test_skips_missing_offer(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """Unknown offer id is a no-op (returns skipped)."""
    bogus = str(uuid.uuid4())

    with mock.patch(_NOTIFICATION_REQUESTED_PATH) as mocked:
        result = send_waitlist_offer_notification_task(bogus)

    assert result == {"status": "skipped", "offer_id": bogus}
    mocked.assert_not_called()


def test_cutoff_batch_context_flag(event: Event, revel_user_factory: RevelUserFactory) -> None:
    u = revel_user_factory()
    offer = _make_offer(event, u, is_cutoff=True)

    with mock.patch(_NOTIFICATION_REQUESTED_PATH) as mocked:
        send_waitlist_offer_notification_task(str(offer.id))

    ctx = mocked.call_args.kwargs["context"]
    assert ctx["is_cutoff_batch"] is True


def _raise_error(**kwargs: t.Any) -> t.NoReturn:
    raise RuntimeError("boom")


def _run_invalid_sql(**kwargs: t.Any) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM no_such_table")


@pytest.mark.parametrize("failure", [_raise_error, _run_invalid_sql], ids=["exception", "database-error"])
def test_failed_creation_leaves_the_offer_unnotified(
    event: Event, revel_user_factory: RevelUserFactory, failure: t.Callable[..., None]
) -> None:
    u = revel_user_factory()
    offer = _make_offer(event, u)

    with mock.patch(_CREATE_NOTIFICATION_PATH, side_effect=failure) as create:
        result = send_waitlist_offer_notification_task(str(offer.id))

    create.assert_called_once()
    assert result == {"status": "failed", "offer_id": str(offer.id)}
    offer.refresh_from_db()  # the connection is still usable
    assert offer.notified_at is None
    assert not _notices(u).exists()


def test_second_run_sends_nothing(event: Event, revel_user_factory: RevelUserFactory) -> None:
    u = revel_user_factory()
    offer = _make_offer(event, u)

    send_waitlist_offer_notification_task(str(offer.id))
    result = send_waitlist_offer_notification_task(str(offer.id))

    assert result["status"] == "skipped"
    assert _notices(u).count() == 1


def test_reactivated_offer_gets_a_new_notice(event: Event, revel_user_factory: RevelUserFactory) -> None:
    u = revel_user_factory()
    offer = _make_offer(event, u)
    send_waitlist_offer_notification_task(str(offer.id))
    WaitlistOffer.objects.filter(pk=offer.pk).update(status=WaitlistOffer.WaitlistOfferStatus.REVOKED)

    reactivate_admin_offer(event_id=event.pk, offer_id=offer.pk, expires_at=timezone.now() + dt.timedelta(hours=1))
    result = send_waitlist_offer_notification_task(str(offer.id))

    assert result["status"] == "sent"
    assert _notices(u).count() == 2


def _wait_for_a_blocked_session() -> None:
    """Return when another session waits for a row lock."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return
        time.sleep(0.02)
    raise AssertionError("The second task never waited for the first.")


@pytest.mark.django_db(transaction=True)
def test_two_concurrent_runs_send_one_notice(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """Real transactions: two threads must see the offer and the row lock of each other.

    The second task starts while the first one holds the offer lock.
    """
    u = revel_user_factory()
    offer = _make_offer(event, u)
    holding, release = threading.Event(), threading.Event()

    def held_create(**kwargs: t.Any) -> Notification:
        holding.set()
        assert release.wait(timeout=30)
        return create_notification(**kwargs)

    def run() -> str:
        try:
            return str(send_waitlist_offer_notification_task(str(offer.id))["status"])
        finally:
            connection.close()

    with (
        mock.patch(_CREATE_NOTIFICATION_PATH, side_effect=held_create),
        mock.patch("notifications.tasks.dispatch_notification.delay"),
        concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
    ):
        try:
            first = pool.submit(run)
            assert holding.wait(timeout=20)
            second = pool.submit(run)
            _wait_for_a_blocked_session()
        finally:
            release.set()
        results = [first.result(timeout=30), second.result(timeout=30)]

    assert results == ["sent", "skipped"]
    assert _notices(u).count() == 1
