"""Delivery engine: drain the due deliveries of one destination.

Two layers keep this safe. A cache lock per destination saves work (one drain at a time). The database claim
(``select_for_update(skip_locked=True)`` plus a lease on ``next_attempt_at``) is the correctness layer. HTTP
requests run outside any transaction. Delivery is at-least-once: a crash between the 2xx and the result write
sends one duplicate after the lease ends (after the last allowed attempt, the row is failed instead).
"""

import dataclasses
import time
from datetime import timedelta
from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from common.safe_http import SafeHTTPError, SafeNetworkError, SafeTimeoutError, UnresolvableHostError, safe_request
from webhooks import catalog
from webhooks.models import Delivery, Destination
from webhooks.providers.base import Provider
from webhooks.providers.registry import get_provider
from webhooks.service import limits
from webhooks.service.delivery_outcome import (
    ACTIVE,
    DrainState,
    Result,
    apply_result,
    fail_rows,
    release_unsent,
    retry_schedule,
)
from webhooks.service.destinations import allow_private_targets
from webhooks.types import Outcome, OutgoingRequest, RenderedItem

logger = structlog.get_logger(__name__)

MAX_BATCHES = 5
MAX_DRAIN_SECONDS = 60
LEASE = timedelta(seconds=360)  # Longer than the 300 s Celery hard time limit.
UNKNOWN_TYPE_DELAY = timedelta(minutes=1)
SPLIT_STATUSES = (400, 413)  # A batch that gets one of these may hold one bad item.


@dataclasses.dataclass
class _Drain:
    destination: Destination
    provider: Provider
    credentials: dict[str, object] = dataclasses.field(repr=False)
    rendered: dict[UUID, RenderedItem]
    state: DrainState


def drain_destination(destination_id: UUID) -> tuple[int, bool]:
    """Send the due deliveries of one destination.

    Return the number of deliveries handled and whether due rows remain after a limit stop. The caller
    (the ``webhooks.drain`` task) starts the next drain; the lock is already released when this returns.
    """
    key = limits.lock_key(destination_id)
    token = limits.acquire_lock(key)
    if token is None:
        return 0, False
    try:
        return _drain_locked(destination_id)
    finally:
        limits.release_lock(key, token)


def _drain_locked(destination_id: UUID) -> tuple[int, bool]:
    """Run the batches. Return the handled count and whether due rows remain after a limit stop."""
    destination = Destination.objects.filter(pk=destination_id).first()
    if destination is None:
        return 0, False
    now = timezone.now()
    if not destination.enabled:
        return Delivery.objects.filter(destination=destination, status__in=ACTIVE).update(
            status=Delivery.Status.SKIPPED
        ), False
    if destination.paused_until is not None and destination.paused_until > now:
        return 0, False
    if _switched_off(destination):
        return 0, False  # Queued rows wait and resume when the flag goes on.
    provider = get_provider(destination.provider)
    state = DrainState()
    handled = 0
    exhausted = False
    started = time.monotonic()
    for _ in range(MAX_BATCHES):
        if time.monotonic() - started >= MAX_DRAIN_SECONDS:
            break
        claimed = _claim(destination, provider)
        if not claimed:
            exhausted = True
            break
        handled += len(claimed)
        _process_batch(destination, provider, claimed, state)
        if state.stop:
            break
    if exhausted or state.stop:
        return handled, False
    return handled, Delivery.objects.filter(
        destination=destination, status__in=ACTIVE, next_attempt_at__lte=timezone.now()
    ).exists()


def _switched_off(destination: Destination) -> bool:
    """Return True when a feature flag turns off the sends of this destination."""
    if destination.scope == Destination.Scope.ORGANIZATION and not settings.WEBHOOKS_ORG_ENABLED:
        return True
    return destination.provider == Destination.Provider.GENERIC and not settings.WEBHOOKS_GENERIC_ENABLED


def _claim(destination: Destination, provider: Provider) -> list[Delivery]:
    """Lease the next due deliveries: status sending, one more attempt, next_attempt_at at the lease end."""
    now = timezone.now()
    # A row whose lease ran out on its last allowed attempt crashed its worker every time: stop retrying it.
    Delivery.objects.filter(
        destination_id=destination.pk,
        status=Delivery.Status.SENDING,
        next_attempt_at__lte=now,
        attempts__gt=len(retry_schedule(destination.provider)),
    ).update(status=Delivery.Status.FAILED, error_class="lease_expired")
    with transaction.atomic():
        rows = list(
            Delivery.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(destination_id=destination.pk, status__in=ACTIVE, next_attempt_at__lte=now)
            .select_related("event", "event__organization")
            .order_by("event__created_at", "id")[: provider.max_items_per_claim]
        )
        if rows:
            Delivery.objects.filter(id__in=[d.id for d in rows]).update(
                status=Delivery.Status.SENDING, attempts=F("attempts") + 1, next_attempt_at=now + LEASE
            )
    return rows


def _process_batch(destination: Destination, provider: Provider, claimed: list[Delivery], state: DrainState) -> None:
    """Render a claimed batch and send its requests one by one."""
    rendered = _render_rows(destination, claimed)
    if not rendered:
        return
    try:
        # Read the credentials fresh for each batch: a secret rotation or a URL change applies at once.
        fresh = Destination.objects.only("credentials").get(pk=destination.pk)
        credentials = fresh.get_credentials()
        requests = provider.build_requests(credentials, list(rendered.items()))
    except Exception as exc:  # noqa: BLE001 - a bad batch must not crash the drain. Log the class only.
        fail_rows(rendered.keys(), type(exc).__name__)
        logger.warning(
            "webhooks_batch_render_failed", destination_id=str(destination.pk), error_class=type(exc).__name__
        )
        return
    ctx = _Drain(destination, provider, credentials, rendered, state)
    for request in requests:
        _dispatch(ctx, request, allow_split=True)


def _render_rows(destination: Destination, claimed: list[Delivery]) -> dict[UUID, RenderedItem]:
    """Render each claimed delivery. A row that cannot render fails alone; the others still go."""
    rendered: dict[UUID, RenderedItem] = {}
    for delivery in claimed:
        if delivery.event.type not in catalog.CATALOG:
            # A worker older than the emitter (rolling deploy): give the row back for an upgraded worker.
            # ponytail: a type removed from the catalog is released every minute until retention.
            release_unsent([delivery.id], timezone.now() + UNKNOWN_TYPE_DELAY)
            logger.warning("webhooks_render_unknown_type", destination_id=str(destination.pk))
            continue
        try:
            rendered[delivery.id] = catalog.render(delivery.event, destination)
        except Exception as exc:  # noqa: BLE001 - one bad event must not fail the batch. Log the class only.
            fail_rows([delivery.id], type(exc).__name__)
            logger.warning("webhooks_render_failed", destination_id=str(destination.pk), error_class=type(exc).__name__)
    return rendered


def _dispatch(ctx: _Drain, request: OutgoingRequest, *, allow_split: bool) -> None:
    """Send one request (if limits allow) and write its outcome."""
    now = timezone.now()
    if ctx.state.stop:
        release_unsent(request.delivery_ids, ctx.state.resume_at or now)
        return
    pause_until = limits.take_request_slot(ctx.destination.pk, now)
    if pause_until is not None:
        Destination.objects.filter(pk=ctx.destination.pk).update(paused_until=pause_until)
        ctx.state.stop = True
        ctx.state.resume_at = pause_until
        release_unsent(request.delivery_ids, pause_until)
        return
    # Re-check right before the send: a disable, or a row that left SENDING, since the claim must not go out (#1746).
    # A status check alone is not enough: a row inserted just after a disable can still be claimed.
    # ponytail: a disable that commits after this read can still race one request (re-check to first bytes).
    # Closing that window needs a row lock across the send. Split singles re-enter here, so they re-check too.
    # The re-check runs after take_request_slot on purpose, to stay as close to the send as possible.
    # A skipped request still uses its slot (at most one slot for each stale request).
    live = set(
        Delivery.objects.filter(
            id__in=request.delivery_ids, status=Delivery.Status.SENDING, destination__enabled=True
        ).values_list("id", flat=True)
    )
    if not live:
        # A disabled destination must not keep a SENDING row: a later enable would let the next claim send it.
        Delivery.objects.filter(
            id__in=request.delivery_ids, status=Delivery.Status.SENDING, destination__enabled=False
        ).update(status=Delivery.Status.SKIPPED)
        ctx.state.stop = True
        logger.info("webhooks_send_skipped_stale_claim", destination_id=str(ctx.destination.pk))
        return
    if live != set(request.delivery_ids):
        release_unsent(live, timezone.now())  # The next claim rebuilds the body from the live rows.
        return
    result = _send(ctx, request)
    if (
        allow_split
        and len(request.delivery_ids) > 1
        and result.outcome is Outcome.PERMANENT
        and result.last_status in SPLIT_STATUSES
    ):
        # One bad item must not fail the others: resend each delivery alone. Each single request counts.
        for delivery_id in request.delivery_ids:
            singles = ctx.provider.build_requests(ctx.credentials, [(delivery_id, ctx.rendered[delivery_id])])
            for single in singles:
                _dispatch(ctx, single, allow_split=False)
        return
    apply_result(ctx.destination, request.delivery_ids, result, ctx.state, timezone.now())


def _send(ctx: _Drain, request: OutgoingRequest) -> Result:
    """Send one request outside any transaction and classify what comes back."""
    destination = ctx.destination
    allow_private = allow_private_targets(destination)
    started = time.monotonic()

    def elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    try:
        response = safe_request(
            "POST",
            request.url,
            headers=request.headers,
            content=request.body,
            allowed_hosts=request.allowed_hosts,
            path_pattern=request.path_pattern,
            allow_private=allow_private,
        )
    except (SafeTimeoutError, SafeNetworkError, UnresolvableHostError) as exc:  # A DNS failure is often transient.
        return Result(Outcome.RETRY, None, type(exc).__name__, elapsed_ms())
    except SafeHTTPError as exc:  # Refused target, redirect.
        return Result(Outcome.PERMANENT, None, type(exc).__name__, elapsed_ms())
    classified = ctx.provider.classify(response.status_code, response.headers, response.body)
    ok = classified.outcome is Outcome.SUCCESS
    return Result(
        classified.outcome,
        response.status_code,
        "" if ok else f"http_{response.status_code}",
        elapsed_ms(),
        retry_after=classified.retry_after,
    )
