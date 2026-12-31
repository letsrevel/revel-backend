"""Celery entry points for the integrations app. Every task pins ``name=``."""

import typing as t
from datetime import timedelta
from uuid import UUID

import structlog
from celery import shared_task
from celery.exceptions import MaxRetriesExceededError
from django.utils import timezone

from integrations import registry
from integrations.exceptions import BudgetDeferredError, RetryableProviderError

logger = structlog.get_logger(__name__)

MAX_RETRIES = 5
WEBHOOK_MAX_RETRIES = 3
# A delivery held back by a low shared budget is re-enqueued on its own countdown (not a retry, so
# WEBHOOK_MAX_RETRIES is untouched) until it is older than the cap, then it is marked FAILED.
WEBHOOK_BUDGET_DEFER_COUNTDOWN_SECONDS = 15 * 60
WEBHOOK_BUDGET_DEFER_MAX_AGE = timedelta(hours=24)
# Lifetime of a connection's deferred-delivery slot: two countdowns, so a lost task frees the slot.
WEBHOOK_DEFERRED_SLOT_TTL_SECONDS = 2 * WEBHOOK_BUDGET_DEFER_COUNTDOWN_SECONDS
RETRY_BACKOFF_SECONDS = 30
RETRY_BACKOFF_MAX_SECONDS = 600


def _retry_countdown(retries: int) -> int:
    """Exponential backoff, capped, for the next push attempt."""
    return min(int(RETRY_BACKOFF_SECONDS * 2**retries), RETRY_BACKOFF_MAX_SECONDS)


@shared_task(bind=True, name="integrations.push_event_link", max_retries=MAX_RETRIES)
def push_event_link(self: t.Any, link_id: str) -> None:
    """Push one event link's full state to its platform (spec §7.3).

    The link row must never lie: a transient failure keeps it ``pending`` and schedules a retry,
    an exhausted retry budget or any unexpected exception writes ``failed`` before propagating.

    Args:
        self: Celery task instance (automatically passed when bind=True).
        link_id: UUID of the ``EventLink`` to push.
    """
    from integrations.models import EventLink
    from integrations.service import sync_service

    link = (
        EventLink.objects.select_related("event", "connection", "event__organization", "event__venue")
        .filter(id=link_id)
        .first()
    )
    if link is None:
        logger.info("integration_push_skipped_missing_link", link_id=link_id)
        return
    if link.connection.status != link.connection.Status.ACTIVE:
        logger.info("integration_push_skipped_inactive_connection", link_id=link_id)
        return
    if link.connection.provider not in registry.PROVIDERS:
        logger.info("integration_push_skipped_disabled_provider", link_id=link_id, provider=link.connection.provider)
        return
    try:
        sync_service.push_link(link)
    except RetryableProviderError as e:
        sync_service.note_retry(link, e)
        try:
            raise self.retry(exc=e, countdown=_retry_countdown(self.request.retries))
        except MaxRetriesExceededError, RetryableProviderError:
            # Celery raises MaxRetriesExceededError when the budget is spent — except when an
            # ``exc`` is passed, where it re-raises that exception instead (which it also does
            # whenever the task is called directly). Either way the row must not stay pending.
            if self.request.retries >= MAX_RETRIES:
                sync_service.note_retry(link, e, exhausted=True)
            raise
    except Exception as e:
        sync_service.note_failure(link, e)
        raise


@shared_task(bind=True, name="integrations.stop_outside_sale", max_retries=MAX_RETRIES)
def stop_outside_sale(self: t.Any, link_id: str) -> None:
    """Stop the outside sale of an event that no longer fits, whether auto-sync is on or off.

    The service writes the outcome to the link's report, also before it asks for a retry. The reconcile
    sweep repeats a stop that did not go through.

    Args:
        self: Celery task instance (automatically passed when bind=True).
        link_id: UUID of the ``EventLink`` to stop.
    """
    from integrations.models import EventLink
    from integrations.service import outside_sale

    link = EventLink.objects.select_related("event", "connection").filter(id=link_id).first()
    if (
        link is None
        or link.connection.status != link.connection.Status.ACTIVE
        or link.connection.provider not in registry.PROVIDERS
    ):
        logger.info("integration_sale_stop_skipped", link_id=link_id)
        return
    try:
        outside_sale.stop_if_needed(link, heal=True)  # the caller decided that no push cancels the listing
    except RetryableProviderError as e:
        raise self.retry(exc=e, countdown=_retry_countdown(self.request.retries))


@shared_task(name="integrations.import_remote_event")
def import_remote_event(job_id: str) -> None:
    """Run one queued ``ImportJob`` (spec §7.6); the row records the outcome either way."""
    from integrations.models import ImportJob
    from integrations.service import import_service

    job = ImportJob.objects.select_related("connection__organization").filter(id=job_id).first()
    if job is None:
        logger.info("integration_import_skipped_missing_job", job_id=job_id)
        return
    if job.status != ImportJob.Status.QUEUED:
        # A plain read, not a claim: two concurrent deliveries can both pass it, and the
        # (connection, remote_id) uniqueness race inside import_remote_event settles that case.
        logger.info("integration_import_skipped_already_run", job_id=job_id, status=job.status)
        return
    import_service.run_import_job(job)


@shared_task(
    bind=True, name="integrations.handle_webhook_delivery", max_retries=WEBHOOK_MAX_RETRIES, ignore_result=True
)
def handle_webhook_delivery(self: t.Any, delivery_id: str) -> None:
    """Process one recorded webhook delivery (spec §8).

    ``handle_delivery`` leaves a retryable failure RECEIVED so the retry can finish it, so this
    task owns the other half of that contract: once the budget is spent the row is marked FAILED
    rather than claiming pending work forever.

    While the shared budget is low, each connection keeps one deferred delivery (its slot); every
    other deferred delivery of that connection is finished at once instead of re-enqueued.

    Args:
        self: Celery task instance (automatically passed when bind=True).
        delivery_id: UUID (as a string) of the ``WebhookDelivery`` row to process.
    """
    from integrations.models import WebhookDelivery
    from integrations.service import webhook_service

    # Only a RECEIVED row is pending work: a redelivered message (acks_late) must not process it twice.
    row = (
        WebhookDelivery.objects.filter(id=delivery_id, outcome=WebhookDelivery.Outcome.RECEIVED)
        .values_list("created_at", "connection_id")
        .first()
    )
    if row is None:
        logger.info("integration_webhook_skipped_missing_or_finished_delivery", delivery_id=delivery_id)
        return
    created_at, connection_id = row
    deferred = False
    try:
        webhook_service.handle_delivery(UUID(delivery_id))
    except BudgetDeferredError:
        if timezone.now() - created_at >= WEBHOOK_BUDGET_DEFER_MAX_AGE:
            logger.warning("integration_webhook_budget_defer_expired", delivery_id=delivery_id)
            webhook_service.mark_exhausted(UUID(delivery_id))
            return
        if not webhook_service.hold_deferred_slot(connection_id, delivery_id, WEBHOOK_DEFERRED_SLOT_TTL_SECONDS):
            webhook_service.finish_coalesced(UUID(delivery_id), connection_id)
            return
        # A fresh task, not self.retry(): the retry counter stays free for real provider errors.
        handle_webhook_delivery.apply_async(args=(delivery_id,), countdown=WEBHOOK_BUDGET_DEFER_COUNTDOWN_SECONDS)
        deferred = True
    except RetryableProviderError as e:
        try:
            raise self.retry(exc=e, countdown=_retry_countdown(self.request.retries))
        except MaxRetriesExceededError, RetryableProviderError:
            # Same shape as push_event_link: Celery re-raises the passed ``exc`` instead of
            # MaxRetriesExceededError, and does so too when the task is called directly.
            if self.request.retries >= WEBHOOK_MAX_RETRIES:
                webhook_service.mark_exhausted(UUID(delivery_id))
            raise
    finally:
        if not deferred:
            webhook_service.release_deferred_slot(connection_id, delivery_id)


@shared_task(
    name="integrations.refresh_link_counts",
    autoretry_for=(RetryableProviderError,),
    retry_backoff=RETRY_BACKOFF_SECONDS,
    retry_backoff_max=RETRY_BACKOFF_MAX_SECONDS,
    max_retries=3,
)
def refresh_link_counts(link_id: str) -> None:
    """Trailing edge of the counts debounce (spec §7.8).

    Scheduled after an immediate refresh so the last order of a burst — every notification
    that arrived inside the debounce window and was answered without a fetch — is still
    reflected in the stored counts.

    Args:
        link_id: UUID (as a string) of the ``EventLink`` whose counts to refresh.
    """
    from integrations.models import EventLink
    from integrations.service import sync_service

    link = EventLink.objects.select_related("connection").filter(id=link_id).first()
    if link is None:
        logger.info("integration_counts_skipped_missing_link", link_id=link_id)
        return
    if link.connection.status != link.connection.Status.ACTIVE:
        logger.info("integration_counts_skipped_inactive_connection", link_id=link_id)
        return
    if link.connection.provider not in registry.PROVIDERS:
        logger.info("integration_counts_skipped_disabled_provider", link_id=link_id, provider=link.connection.provider)
        return
    try:
        sync_service.raise_if_budget_low(registry.get_provider(link.connection.provider), link.connection.provider)
    except BudgetDeferredError:
        # The reconcile sweep restores counts once the budget recovers; keep retries for real provider errors.
        logger.info("integration_counts_skipped_budget_low", link_id=link_id)
        return
    sync_service.refresh_counts(link)


@shared_task(name="integrations.reconcile_counts")
def reconcile_counts() -> dict[str, int]:
    """Beat: 15-minute count reconcile (spec §7.8), budget-aware (§7.7a)."""
    from integrations.service import reconcile_service

    summary = reconcile_service.reconcile_counts()
    return {"refreshed": summary.refreshed, "skipped_for_budget": summary.skipped_for_budget, "failed": summary.failed}


@shared_task(name="integrations.prune_webhook_deliveries")
def prune_webhook_deliveries() -> int:
    """Beat: daily retention sweep of the audit rows (webhook deliveries and finished import jobs)."""
    from integrations.service import reconcile_service

    return reconcile_service.prune_webhook_deliveries() + reconcile_service.prune_import_jobs()


@shared_task(name="integrations.disconnect_after_ownership_transfer")
def disconnect_after_ownership_transfer(transfer_id: str) -> None:
    """Disconnect every platform connection of an organization after an ownership transfer (#1668).

    The previous owner connected the accounts, so the new owner starts clean. Two phases:

    1. One transaction locks the transfer, copies each connection into memory, deletes all rows of the
       organization and stamps ``integrations_disconnected_at``. The stamp makes a repeat run do nothing,
       so a run that comes late cannot delete a connection the new owner made after the stamp.
    2. Without a transaction or a lock, the remote webhook and token of each copy are revoked. A failure is
       logged and skipped.

    The stamp means "the local rows are gone". It does not mean "the remote revoke worked". A crash between
    the two phases loses only the remote revoke: the tokens are already gone on our side.
    """
    from django.db import transaction

    from events.models import OrganizationOwnershipTransfer, OwnershipTransferStatus
    from integrations.models import PlatformConnection
    from integrations.service import connection_service

    with transaction.atomic():
        transfer = OrganizationOwnershipTransfer.objects.select_for_update().filter(pk=transfer_id).first()
        if (
            transfer is None
            or transfer.status != OwnershipTransferStatus.COMPLETED
            or not transfer.disconnect_integrations
            or transfer.integrations_disconnected_at is not None
        ):
            logger.info("integration_disconnect_after_transfer_skipped", transfer_id=transfer_id)
            return
        connections = PlatformConnection.objects.filter(organization_id=transfer.organization_id)
        remote = []
        for pk in connections.values_list("pk", flat=True):
            try:
                conn = PlatformConnection.objects.get(pk=pk)
                remote.append((conn.provider, conn.token(), conn.webhook_remote_id, str(pk)))
            except Exception as e:  # noqa: BLE001 - an unreadable stored token must not block the delete and the stamp
                logger.warning(
                    "integration_disconnect_token_unreadable", connection_id=str(pk), error_type=type(e).__name__
                )
        connections.delete()
        transfer.integrations_disconnected_at = timezone.now()
        transfer.save(update_fields=["integrations_disconnected_at", "updated_at"])

    for provider_key, token, webhook_remote_id, connection_id in remote:
        provider = registry.PROVIDERS.get(provider_key)
        if provider is None:
            logger.warning("integration_disconnect_provider_unavailable", provider=provider_key)
            continue
        try:
            connection_service.revoke_remote(provider, token, webhook_remote_id)
        except Exception as e:  # noqa: BLE001 - the rows are gone; one dead remote must not stop the others
            logger.warning(
                "integration_disconnect_remote_failed",
                provider=provider_key,
                connection_id=connection_id,
                error_type=type(e).__name__,
            )
    logger.info("integration_disconnected_after_transfer", transfer_id=transfer_id, connections=len(remote))
