"""Tests for the delivery engine: outcomes, retries, splitting, pauses and auto-disable."""

import typing as t
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from freezegun import freeze_time

from common.safe_http import BlockedTargetError, SafeNetworkError, SafeTimeoutError, UnresolvableHostError
from webhooks.models import Delivery, Destination
from webhooks.providers.registry import get_provider
from webhooks.service.delivery import _Drain, drain_destination
from webhooks.service.delivery_outcome import RATE_LIMITED_MAX_AGE, RETRY_SCHEDULE, DrainState, Result, apply_result
from webhooks.tests.helpers import SECRET, URL, embeds, make_deliveries, make_delivery, make_destination, response
from webhooks.types import Outcome, RenderedItem

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 12, 2, 12, 0, 30, tzinfo=UTC)


@pytest.fixture
def send() -> Iterator[MagicMock]:
    """Mock the HTTP call where the engine looks it up. Default answer: 204."""
    with patch("webhooks.service.delivery.safe_request", return_value=response(204)) as mock:
        yield mock


def test_success_marks_delivered_and_resets_counters(send: MagicMock) -> None:
    """A 2xx marks the delivery succeeded and clears the destination failure counters."""
    dest = make_destination(consecutive_failures=3, first_failure_at=datetime(2026, 1, 1, tzinfo=UTC))
    delivery = make_delivery(dest)

    assert drain_destination(dest.id)[0] == 1

    delivery.refresh_from_db()
    dest.refresh_from_db()
    assert (delivery.status, delivery.attempts, delivery.last_status, delivery.error_class) == ("succeeded", 1, 204, "")
    assert delivery.duration_ms is not None
    assert (dest.consecutive_failures, dest.first_failure_at) == (0, None)


def test_discord_coalesces_twelve_deliveries_into_two_claims(send: MagicMock) -> None:
    """12 due deliveries give a claim of 10 and a claim of 2. The first request has 10 embeds."""
    dest = make_destination()
    make_deliveries(dest, 12)

    assert drain_destination(dest.id)[0] == 12

    assert [len(embeds(c)) for c in send.call_args_list] == [10, 2]
    assert Delivery.objects.filter(status="succeeded").count() == 12


def test_retry_schedule_then_failed(send: MagicMock) -> None:
    """Successive 5xx answers back off 30 s, 2 min, 10 min, 1 h, 6 h. The 6th attempt fails the delivery."""
    send.return_value = response(500)
    with freeze_time(T0) as clock:
        dest = make_destination()
        delivery = make_delivery(dest)
        now = T0
        for attempt in range(1, 6):
            drain_destination(dest.id)
            delivery.refresh_from_db()
            assert delivery.status == "pending"
            assert delivery.attempts == attempt
            assert delivery.next_attempt_at == now + RETRY_SCHEDULE[attempt - 1]
            assert delivery.error_class == "http_500"
            now = delivery.next_attempt_at
            clock.move_to(now)
        drain_destination(dest.id)
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == ("failed", 6)
    assert [s.total_seconds() for s in RETRY_SCHEDULE] == [30, 120, 600, 3600, 21600]


@pytest.mark.parametrize(
    ("error", "status", "error_class"),
    [
        (SafeTimeoutError(), "pending", "SafeTimeoutError"),
        (SafeNetworkError(), "pending", "SafeNetworkError"),
        (UnresolvableHostError(), "pending", "UnresolvableHostError"),
        (BlockedTargetError(), "failed", "BlockedTargetError"),
    ],
)
def test_safe_http_errors(send: MagicMock, error: Exception, status: str, error_class: str) -> None:
    """Timeouts, network and DNS errors retry. A refused target fails at once. Only the class name is stored."""
    send.side_effect = error
    dest = make_destination()
    delivery = make_delivery(dest)

    drain_destination(dest.id)

    delivery.refresh_from_db()
    dest.refresh_from_db()
    assert (delivery.status, delivery.error_class, delivery.last_status) == (status, error_class, None)
    assert dest.consecutive_failures == 1
    assert dest.first_failure_at is not None


def test_permanent_4xx_is_not_retried(send: MagicMock) -> None:
    """A single delivery that gets a 400 fails at once."""
    send.return_value = response(400)
    dest = make_destination()
    delivery = make_delivery(dest)

    drain_destination(dest.id)

    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_status, delivery.error_class) == ("failed", 400, "http_400")
    assert send.call_count == 1


def test_coalesced_400_is_resent_singly(send: MagicMock) -> None:
    """A 400 on a batch resends each delivery alone. Only the bad one fails."""

    def fake(*_: t.Any, **kwargs: t.Any) -> t.Any:
        sent = embeds(MagicMock(kwargs=kwargs))
        bad = len(sent) > 1 or sent[0].get("description") == "bad"
        return response(400 if bad else 204)

    send.side_effect = fake
    dest = make_destination()
    good1 = make_delivery(dest, "good1")
    bad = make_delivery(dest, "bad")
    good2 = make_delivery(dest, "good2")

    assert drain_destination(dest.id)[0] == 3

    assert send.call_count == 4  # One batch plus three singles.
    assert [len(embeds(c)) for c in send.call_args_list] == [3, 1, 1, 1]
    statuses = {d.id: d.status for d in Delivery.objects.all()}
    assert statuses == {good1.id: "succeeded", bad.id: "failed", good2.id: "succeeded"}
    assert Delivery.objects.get(pk=bad.id).attempts == 1


def test_forbidden_batch_is_not_split(send: MagicMock) -> None:
    """A 403 on a batch fails every row with one request. Only 400 and 413 split."""
    send.return_value = response(403)
    dest = make_destination()
    make_deliveries(dest, 3)

    drain_destination(dest.id)

    assert send.call_count == 1
    assert list(Delivery.objects.values_list("status", "last_status")) == [("failed", 403)] * 3


def test_coalesced_413_is_resent_singly(send: MagicMock) -> None:
    """A 413 on a batch resends each delivery alone."""
    send.side_effect = lambda *_, **kw: response(413 if len(embeds(MagicMock(kwargs=kw))) > 1 else 204)
    dest = make_destination()
    make_deliveries(dest, 3)

    drain_destination(dest.id)

    assert [len(embeds(c)) for c in send.call_args_list] == [3, 1, 1, 1]
    assert Delivery.objects.filter(status="succeeded").count() == 3


def test_rate_limited_pauses_without_counting_a_failure(send: MagicMock) -> None:
    """A 429 honours Discord's retry_after, refunds the attempt and does not count a failure."""
    send.return_value = response(429, {"retry_after": 12.5})
    with freeze_time(T0):
        dest = make_destination()
        delivery = make_delivery(dest)
        drain_destination(dest.id)

    delivery.refresh_from_db()
    dest.refresh_from_db()
    assert delivery.status == "pending"
    assert delivery.attempts == 0
    assert delivery.next_attempt_at == T0 + timedelta(seconds=12.5)
    assert dest.paused_until == T0 + timedelta(seconds=12.5)
    assert (dest.consecutive_failures, dest.first_failure_at) == (0, None)


def test_rate_limited_retry_after_is_clamped(send: MagicMock) -> None:
    """A retry_after of 10 h is cut to 6 h."""
    send.return_value = response(429, {"retry_after": 10 * 3600})
    with freeze_time(T0):
        dest = make_destination()
        make_delivery(dest)
        drain_destination(dest.id)
    dest.refresh_from_db()
    assert dest.paused_until == T0 + timedelta(hours=6)


def test_rate_limited_zero_retry_after_waits_the_minimum(send: MagicMock) -> None:
    """A retry_after of 0 is the 1 s minimum, not the default used when the value is missing."""
    send.return_value = response(429, {"retry_after": 0})
    with freeze_time(T0):
        dest = make_destination()
        make_delivery(dest)
        drain_destination(dest.id)
    dest.refresh_from_db()
    assert dest.paused_until == T0 + timedelta(seconds=1)


def _pause_after_drain(dest: Destination, now: datetime) -> timedelta:
    """Run one drain at ``now``, clear the pause and return the new pause length."""
    with freeze_time(now):
        Delivery.objects.update(next_attempt_at=now)
        drain_destination(dest.id)
    dest.refresh_from_db()
    assert dest.paused_until is not None
    pause = dest.paused_until - now
    Destination.objects.filter(pk=dest.pk).update(paused_until=None)
    return pause


def test_rate_limited_without_retry_after_doubles_per_consecutive_429(send: MagicMock) -> None:
    """Without a retry_after the pause is 60 s, 120 s, 240 s. A success resets it to 60 s."""
    send.return_value = response(429)
    dest = make_destination()
    make_delivery(dest)

    assert [_pause_after_drain(dest, T0) for _ in range(3)] == [timedelta(seconds=s) for s in (60, 120, 240)]

    send.return_value = response(204)
    with freeze_time(T0):
        Delivery.objects.update(status="pending", next_attempt_at=T0)
        drain_destination(dest.id)
    assert Delivery.objects.get().status == "succeeded"
    send.return_value = response(429)
    Delivery.objects.update(status="pending", next_attempt_at=T0)
    assert _pause_after_drain(dest, T0) == timedelta(seconds=60)


def test_rate_limited_streak_is_capped_at_six_hours(send: MagicMock) -> None:
    """A very long run of 429s never pauses longer than 6 h, and never overflows."""
    send.return_value = response(429)
    dest = make_destination()
    make_delivery(dest)
    with freeze_time(T0):
        cache.set(f"webhooks:429:{dest.id}", 10_000, 3600)

    assert _pause_after_drain(dest, T0) == timedelta(hours=6)


def test_rate_limit_stops_the_rest_of_the_drain(send: MagicMock) -> None:
    """After a 429 no further batch is claimed."""
    send.return_value = response(429, {"retry_after": 5})
    dest = make_destination()
    make_deliveries(dest, 12)

    drain_destination(dest.id)

    assert send.call_count == 1
    assert Delivery.objects.filter(status="pending", attempts=0).count() == 12


def test_rate_limited_fails_deliveries_older_than_a_day_and_gives_back_the_rest(send: MagicMock) -> None:
    """A 429 fails a delivery older than 24 h and keeps its attempt. A young one is given back. The pause applies."""
    dest = make_destination()
    old = make_delivery(dest, "old", status="sending", attempts=3)
    young = make_delivery(dest, "young", status="sending", attempts=1)
    Delivery.objects.filter(pk=old.pk).update(created_at=T0 - RATE_LIMITED_MAX_AGE)
    state = DrainState()

    apply_result(dest, (old.id, young.id), Result(Outcome.RATE_LIMITED, 429, "http_429", 1, 5), state, T0)

    old.refresh_from_db()
    young.refresh_from_db()
    dest.refresh_from_db()
    assert (old.status, old.attempts, old.error_class) == ("failed", 3, "http_429")
    assert (young.status, young.attempts, young.next_attempt_at) == ("pending", 0, T0 + timedelta(seconds=5))
    assert (state.stop, state.resume_at) == (True, T0 + timedelta(seconds=5))
    assert dest.paused_until == T0 + timedelta(seconds=5)
    assert (dest.consecutive_failures, dest.first_failure_at) == (0, None)


def test_gone_disables_the_destination_and_skips_open_deliveries(send: MagicMock) -> None:
    """A Discord 404 disables the destination. The reason holds no URL. Other open rows are skipped."""
    send.return_value = response(404)
    dest = make_destination()
    first = make_delivery(dest)
    later = make_delivery(dest, "later", next_attempt_at=datetime(2999, 1, 1, tzinfo=UTC))

    drain_destination(dest.id)

    dest.refresh_from_db()
    first.refresh_from_db()
    later.refresh_from_db()
    assert dest.enabled is False
    assert dest.disabled_reason == "gone: http_404"
    assert (first.status, later.status) == ("failed", "skipped")


@pytest.mark.parametrize(
    ("failing_for", "disabled"),
    [(timedelta(hours=1), False), (timedelta(hours=25), True)],
)
def test_auto_disable_needs_fifteen_failures_over_24_hours(
    send: MagicMock, failing_for: timedelta, disabled: bool
) -> None:
    """The 15th failure disables the destination only when the run of failures began over 24 h ago."""
    send.return_value = response(500)
    with freeze_time(T0):
        dest = make_destination(consecutive_failures=14, first_failure_at=T0 - failing_for)
        make_delivery(dest)
        drain_destination(dest.id)

    dest.refresh_from_db()
    assert dest.consecutive_failures == 15
    assert dest.enabled is (not disabled)
    assert dest.disabled_reason == ("failing: 15 consecutive failures over 24 h" if disabled else "")


def test_success_in_between_resets_the_failure_run(send: MagicMock) -> None:
    """A success resets the run, so the next failure starts a new one and does not disable."""
    with freeze_time(T0):
        dest = make_destination(consecutive_failures=14, first_failure_at=T0 - timedelta(hours=30))
        make_delivery(dest)
        drain_destination(dest.id)
        send.return_value = response(500)
        make_delivery(dest, "again")
        drain_destination(dest.id)

    dest.refresh_from_db()
    assert dest.enabled is True
    assert dest.consecutive_failures == 1
    assert dest.first_failure_at == T0


def test_failures_count_per_request_not_per_delivery(send: MagicMock) -> None:
    """One failed request that carries 3 deliveries counts one failure."""
    send.return_value = response(500)
    dest = make_destination()
    make_deliveries(dest, 3)

    drain_destination(dest.id)

    dest.refresh_from_db()
    assert dest.consecutive_failures == 1


def test_expired_lease_is_claimed_again(send: MagicMock) -> None:
    """A delivery stuck in sending with a past lease is sent again. A future lease is left alone."""
    dest = make_destination()
    now = datetime.now(UTC)
    stuck = make_delivery(dest, "stuck", status="sending", attempts=1, next_attempt_at=now - timedelta(seconds=5))
    leased = make_delivery(dest, "leased", status="sending", attempts=1, next_attempt_at=now + timedelta(minutes=5))

    assert drain_destination(dest.id)[0] == 1

    stuck.refresh_from_db()
    leased.refresh_from_db()
    assert (stuck.status, stuck.attempts) == ("succeeded", 2)
    assert (leased.status, leased.attempts) == ("sending", 1)


def test_expired_lease_after_last_attempt_fails_instead_of_resending(send: MagicMock) -> None:
    """A row that crashed its worker on every attempt is failed, not claimed forever."""
    dest = make_destination()
    past = datetime.now(UTC) - timedelta(seconds=5)
    poison = make_delivery(dest, "poison", status="sending", attempts=6, next_attempt_at=past)
    last_try = make_delivery(dest, "last", status="sending", attempts=5, next_attempt_at=past)

    assert drain_destination(dest.id)[0] == 1

    poison.refresh_from_db()
    last_try.refresh_from_db()
    assert (poison.status, poison.error_class, poison.attempts) == ("failed", "lease_expired", 6)
    assert (last_try.status, last_try.attempts) == ("succeeded", 6)
    assert send.call_count == 1


def test_disabled_destination_skips_rows_and_sends_nothing(send: MagicMock) -> None:
    """A disabled destination turns its open deliveries into skipped and sends nothing."""
    dest = make_destination(enabled=False)
    make_deliveries(dest, 2)

    assert drain_destination(dest.id)[0] == 2

    send.assert_not_called()
    assert Delivery.objects.filter(status="skipped").count() == 2


def test_paused_destination_sends_nothing(send: MagicMock) -> None:
    """A paused destination keeps its rows pending."""
    dest = make_destination(paused_until=datetime.now(UTC) + timedelta(minutes=5))
    make_deliveries(dest, 2)

    assert drain_destination(dest.id)[0] == 0

    send.assert_not_called()
    assert Delivery.objects.filter(status="pending").count() == 2


def test_destination_deleted_mid_drain_does_not_crash_the_failure_count(send: MagicMock) -> None:
    """If the destination is deleted while a request runs, the failure write finds no row and returns."""
    dest = make_destination()
    delivery = make_delivery(dest, status="sending")
    state = DrainState()
    Destination.objects.filter(pk=dest.pk).delete()

    apply_result(dest, (delivery.id,), Result(Outcome.RETRY, 500, "http_500", 1), state, T0)

    assert not state.stop


def test_result_write_ignores_rows_that_left_sending(send: MagicMock) -> None:
    """A row skipped (for example by a disable) while its request ran keeps its status and fields."""
    dest = make_destination()
    deliveries = make_deliveries(dest, 2)
    ids = tuple(d.id for d in deliveries)
    Delivery.objects.filter(id__in=ids).update(status="skipped")

    apply_result(dest, ids, Result(Outcome.SUCCESS, 204, "", 5), DrainState(), T0)
    apply_result(dest, ids, Result(Outcome.PERMANENT, 400, "http_400", 5), DrainState(), T0)

    assert (
        list(Delivery.objects.filter(id__in=ids).values_list("status", "last_status", "error_class"))
        == [("skipped", None, "")] * 2
    )


def test_drain_reprs_hide_credentials(send: MagicMock) -> None:
    """repr of the drain context leaves out the credentials."""
    dest = make_destination()
    provider = get_provider(dest.provider)
    ctx = _Drain(dest, provider, {"url": URL}, {}, DrainState())
    assert SECRET not in repr(ctx)
    request = provider.build_requests({"url": URL}, [(uuid.uuid4(), RenderedItem(title="t", description="d"))])[0]
    assert SECRET not in repr(request)


def test_missing_destination_returns_zero(send: MagicMock) -> None:
    """An unknown destination id is not an error."""
    import uuid

    assert drain_destination(uuid.uuid4())[0] == 0
    send.assert_not_called()


@pytest.mark.parametrize(
    ("setting", "scope", "expected"),
    [
        (True, Destination.Scope.OPERATOR, True),
        (True, Destination.Scope.ORGANIZATION, False),
        (False, Destination.Scope.OPERATOR, False),
    ],
)
def test_allow_private_only_for_operator_scope_with_setting(
    send: MagicMock, settings: t.Any, organization: t.Any, setting: bool, scope: str, expected: bool
) -> None:
    """allow_private is True only for an operator destination while the setting is on."""
    settings.WEBHOOKS_ALLOW_PRIVATE_TARGETS = setting
    settings.WEBHOOKS_ORG_ENABLED = True
    dest = make_destination(scope, organization if scope == Destination.Scope.ORGANIZATION else None)
    make_delivery(dest)

    drain_destination(dest.id)

    assert send.call_args.kwargs["allow_private"] is expected


def test_organization_deliveries_wait_while_org_webhooks_are_off(
    send: MagicMock, settings: t.Any, organization: t.Any
) -> None:
    """With WEBHOOKS_ORG_ENABLED off, drain and the relay skip organization destinations and the row stays PENDING."""
    from webhooks.service.relay import due_destination_ids

    settings.WEBHOOKS_ORG_ENABLED = False
    dest = make_destination(scope=Destination.Scope.ORGANIZATION, organization=organization)
    delivery = make_delivery(dest)
    now = datetime.now(UTC) + timedelta(minutes=1)

    assert dest.id not in due_destination_ids(now)
    assert drain_destination(dest.id) == (0, False)

    send.assert_not_called()
    delivery.refresh_from_db()
    assert delivery.status == Delivery.Status.PENDING

    settings.WEBHOOKS_ORG_ENABLED = True
    assert dest.id in due_destination_ids(now)
    assert drain_destination(dest.id)[0] == 1
