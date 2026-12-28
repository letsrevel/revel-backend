"""Beat-driven housekeeping (spec §7.7a, §7.8, §8): count reconcile within the rate budget, delivery pruning."""

import typing as t
from dataclasses import dataclass
from datetime import timedelta

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db.models import Exists, F, Min, OuterRef, QuerySet
from django.utils import timezone

from events.models import OrganizationQuestionnaire
from integrations import registry
from integrations.enums import IntegrationErrorCode
from integrations.exceptions import BudgetDeferredError, RetryableProviderError
from integrations.models import EventLink, ImportJob, PlatformConnection, WebhookDelivery
from integrations.providers.base import ListingProvider, RemoteEvent
from integrations.service import outside_sale, sync_service

logger = structlog.get_logger(__name__)

RECONCILE_LOCK_KEY = "integrations:reconcile:lock"
# Longer than any healthy sweep, short enough that a worker killed mid-sweep frees the lock
# before the next beat tick but one.
RECONCILE_LOCK_TTL_SECONDS = 900


@dataclass(frozen=True)
class ReconcileSummary:
    """Outcome tallies for one ``reconcile_counts`` sweep."""

    refreshed: int
    skipped_for_budget: int
    failed: int


def links_due_for_reconcile() -> QuerySet[EventLink]:
    """Live listings of upcoming events on active connections, stalest counts first."""
    # Min(...) over the to-many join is a GROUP BY, not a DISTINCT — never use .distinct() here (#880 planner trap).
    return (
        EventLink.objects.select_related("connection", "event")
        .filter(
            remote_status=EventLink.RemoteStatus.LIVE,
            connection__status=PlatformConnection.Status.ACTIVE,
            event__end__gt=timezone.now(),
        )
        .exclude(sync_state=EventLink.SyncState.BROKEN)
        .filter(tier_links__isnull=False)
        .annotate(
            stalest=Min("tier_links__counts_updated_at"),
            screened=Exists(
                OrganizationQuestionnaire.objects.screening(
                    event=OuterRef("event_id"), series=OuterRef("event__event_series_id")
                ).filter(organization=OuterRef("event__organization_id"))
            ),
        )
        .order_by(F("stalest").asc(nulls_first=True), "id")
    )


def _stop_if_no_longer_fits(link: EventLink, provider: ListingProvider, remote: RemoteEvent, *, screened: bool) -> None:
    """Stop a listing that still sells although its event no longer fits, using the listing just read.

    This covers a change that scheduled no stop and repeats a stop that the platform refused. It also corrects
    a report that still says "on sale" after the classes were hidden another way.

    Raises:
        BudgetDeferredError: The shared budget is below the reserve; the stop waits for the next run.
    """
    if not outside_sale.must_stop(link, link.event, heal=True, screened=screened):
        return
    says_on_sale = any(row["code"] == IntegrationErrorCode.SALE_STOP_FAILED for row in link.sync_report)
    if not says_on_sale and not outside_sale.has_class_on_sale(link, remote):
        return
    sync_service.raise_if_budget_low(provider, link.connection.provider)
    outside_sale.stop_if_needed(link, remote, heal=True)


def reconcile_counts() -> ReconcileSummary:
    """Refresh counts for due links, per provider, until the shared budget reaches the reserve.

    Guarded against overlap: a sweep that outlives its 15-minute beat interval would otherwise
    have a second one racing it through the same links and spending the same shared budget.
    """
    if not cache.add(RECONCILE_LOCK_KEY, 1, RECONCILE_LOCK_TTL_SECONDS):
        logger.info("integration_reconcile_skipped_overlap")
        return ReconcileSummary(0, 0, 0)
    try:
        return _reconcile_counts()
    finally:
        cache.delete(RECONCILE_LOCK_KEY)


def _reconcile_counts() -> ReconcileSummary:
    """The sweep itself; ``reconcile_counts`` holds the overlap lock around it."""
    refreshed = skipped = failed = 0
    stopped: set[str] = set()
    unknown_budget_logged: set[str] = set()
    for link in links_due_for_reconcile():
        key = link.connection.provider
        if key in stopped or key not in registry.PROVIDERS:
            skipped += 1
            continue
        provider = registry.get_provider(key)
        remaining = provider.remaining_budget()
        if remaining is None and key not in unknown_budget_logged:
            logger.info("integration_reconcile_budget_unknown", provider=key)
            unknown_budget_logged.add(key)
        if remaining is not None and remaining < settings.INTEGRATIONS_RATE_RESERVE:
            logger.warning("integration_reconcile_budget_low", provider=key, remaining=remaining)
            stopped.add(key)
            skipped += 1
            continue
        try:
            remote = sync_service.read_counts(link)
            if remote is None:
                failed += 1
            else:
                refreshed += 1
                _stop_if_no_longer_fits(link, provider, remote, screened=t.cast(bool, link.__dict__["screened"]))
        except BudgetDeferredError:
            stopped.add(key)
        except RetryableProviderError as e:
            logger.warning("integration_reconcile_transient", provider=key, link_id=str(link.id), code=e.code.value)
            stopped.add(key)
            failed += 1
        except Exception:
            logger.exception("integration_reconcile_link_failed", link_id=str(link.id))
            failed += 1
    logger.info("integration_reconcile_done", refreshed=refreshed, skipped=skipped, failed=failed)
    return ReconcileSummary(refreshed=refreshed, skipped_for_budget=skipped, failed=failed)


def prune_webhook_deliveries() -> int:
    """Delete audit rows past the retention window."""
    cutoff = timezone.now() - timedelta(days=settings.INTEGRATIONS_WEBHOOK_DELIVERY_RETENTION_DAYS)
    deleted, _ = WebhookDelivery.objects.filter(created_at__lt=cutoff).delete()
    logger.info("integration_webhook_deliveries_pruned", deleted=deleted)
    return deleted


def prune_import_jobs() -> int:
    """Delete import jobs past the same retention window, whatever their status.

    A job still ``queued`` after weeks was stranded (its task was never dispatched); keeping it
    would only make the row immortal.
    """
    cutoff = timezone.now() - timedelta(days=settings.INTEGRATIONS_WEBHOOK_DELIVERY_RETENTION_DAYS)
    deleted, _ = ImportJob.objects.filter(created_at__lt=cutoff).delete()
    logger.info("integration_import_jobs_pruned", deleted=deleted)
    return deleted
