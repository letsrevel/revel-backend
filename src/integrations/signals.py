"""Reactions to Revel edits.

Opted-in links get a debounced full-state push (spec §7.5). A live listing whose event no longer fits an
outside platform has its sale stopped, with auto-sync on or off.
"""

import typing as t
from functools import partial
from uuid import UUID

import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from common.exception_logging import error_summary
from events.models import Event, EventSeries, OrganizationQuestionnaire, TicketTier, Venue
from integrations import registry
from integrations.models import EventLink, PlatformConnection, TierLink
from integrations.service import mapper, outside_sale
from integrations.service.mapper import EventNotEligible
from questionnaires.models import Questionnaire

logger = structlog.get_logger(__name__)

DEBOUNCE_SECONDS = 30
# Slightly shorter than the countdown so the key expires before the queued push runs: a save
# landing just after that push must schedule the next one, not be swallowed by a stale key.
DEBOUNCE_TTL_SECONDS = 25


def debounce_key(link_id: UUID) -> str:
    """Cache key that collapses a burst of saves into one push."""
    return f"integrations:push:{link_id}"


def schedule_auto_push(event_id: UUID) -> int:
    """Schedule a debounced push for every opted-in, pushed, healthy link of the event. Returns how many."""
    from integrations.tasks import push_event_link

    def _apply_push_async(link_id: str) -> None:
        push_event_link.apply_async(args=(link_id,), countdown=DEBOUNCE_SECONDS)

    links = (
        EventLink.objects.select_related("connection", "event")
        .filter(event_id=event_id, connection__status=PlatformConnection.Status.ACTIVE)
        .exclude(remote_id="")
        .exclude(sync_state=EventLink.SyncState.BROKEN)
    )
    scheduled = 0
    for link in links:
        if not link.effective_auto_sync or link.connection.provider not in registry.PROVIDERS:
            continue
        try:
            mapper.check_eligible(link.event)
        except EventNotEligible:
            continue
        try:
            added = cache.add(debounce_key(link.id), 1, DEBOUNCE_TTL_SECONDS)
        except Exception as e:
            # Fail open: the cache backend raises on connection failures (see the CACHES
            # comment in revel/settings/base.py). A save must never break because of it —
            # skip scheduling this time; the organizer can push manually and the next save retries.
            logger.warning("integration_auto_sync_cache_unavailable", link_id=str(link.id), error=error_summary(e))
            continue
        if not added:
            continue
        EventLink.objects.filter(pk=link.pk).update(sync_state=EventLink.SyncState.PENDING)
        transaction.on_commit(partial(_apply_push_async, str(link.id)))
        scheduled += 1
    if scheduled:
        logger.info("integration_auto_sync_scheduled", event_id=str(event_id), links=scheduled)
    return scheduled


@receiver(post_save, sender=Event, dispatch_uid="integrations_event_saved")
def _on_event_saved(
    sender: type[Event],
    instance: Event,
    raw: bool = False,
    update_fields: frozenset[str] | None = None,
    **kwargs: t.Any,
) -> None:
    if raw or instance.is_template:
        return
    if update_fields is None or not update_fields <= Event.version_exempt_fields:  # counters: every ticket saves one
        outside_sale.schedule_sale_stop([instance.id])
    schedule_auto_push(instance.id)


@receiver(post_save, sender=TicketTier, dispatch_uid="integrations_tier_saved")
def _on_tier_saved(
    sender: type[TicketTier],
    instance: TicketTier,
    raw: bool = False,
    update_fields: frozenset[str] | None = None,
    **kwargs: t.Any,
) -> None:
    if raw:
        return
    # A resume, from any path: a later pause is the organizer's. Only a save that writes the pause decides.
    if (update_fields is None or "sales_paused" in update_fields) and not instance.sales_paused:
        TierLink.objects.filter(tier=instance, paused_by_import=True).update(paused_by_import=False)
    schedule_auto_push(instance.event_id)


@receiver(post_delete, sender=TicketTier, dispatch_uid="integrations_tier_deleted")
def _on_tier_deleted(sender: type[TicketTier], instance: TicketTier, **kwargs: t.Any) -> None:
    schedule_auto_push(instance.event_id)


def _schedule_venue_pushes(venue: Venue) -> None:
    """The venue capacity is part of the quantity that a push sends (#2042). An ended event sells nothing."""
    links = EventLink.objects.filter(event__venue=venue, event__end__gt=timezone.now())
    for event_id in set(links.values_list("event_id", flat=True)):
        schedule_auto_push(event_id)


@receiver(pre_save, sender=Venue, dispatch_uid="integrations_venue_saving")
def _on_venue_saving(
    sender: type[Venue],
    instance: Venue,
    raw: bool = False,
    update_fields: frozenset[str] | None = None,
    **kwargs: t.Any,
) -> None:
    # ``update_venue`` and the admin save every field, so compare with the stored value.
    instance._capacity_changed = (  # type: ignore[attr-defined]
        not raw
        and not instance._state.adding
        and (update_fields is None or "capacity" in update_fields)
        and not Venue.objects.filter(pk=instance.pk, capacity=instance.capacity).exists()
    )


@receiver(post_save, sender=Venue, dispatch_uid="integrations_venue_saved")
def _on_venue_saved(sender: type[Venue], instance: Venue, **kwargs: t.Any) -> None:
    if instance._capacity_changed:  # type: ignore[attr-defined]
        _schedule_venue_pushes(instance)  # after the write: without a transaction the task is queued at once


@receiver(pre_delete, sender=Venue, dispatch_uid="integrations_venue_deleting")
def _on_venue_deleting(sender: type[Venue], instance: Venue, **kwargs: t.Any) -> None:
    # Before the delete: it clears ``Event.venue`` without a ``post_save``. The push runs after commit.
    _schedule_venue_pushes(instance)


def _listing_rules_changed(links: Q) -> None:
    """Questionnaires changed for these listings: stop what no longer fits, push what fits again."""
    event_ids = set(EventLink.objects.filter(links).values_list("event_id", flat=True))
    if not event_ids:
        return
    outside_sale.schedule_sale_stop(event_ids)
    for event_id in event_ids:
        schedule_auto_push(event_id)


@receiver(m2m_changed, sender=OrganizationQuestionnaire.events.through, dispatch_uid="integrations_oq_events")
def _on_questionnaire_events_changed(
    sender: type, instance: t.Any, action: str, pk_set: set[UUID] | None, **kwargs: t.Any
) -> None:
    if isinstance(instance, Event):  # changed from the event's side
        if action.startswith("post_"):
            _listing_rules_changed(Q(event=instance))
    elif action == "pre_clear":  # the links are gone by post_clear
        instance._cleared_event_ids = list(instance.events.values_list("id", flat=True))
    elif action == "post_clear":
        _listing_rules_changed(Q(event_id__in=instance._cleared_event_ids))
    elif action in ("post_add", "post_remove"):
        _listing_rules_changed(Q(event_id__in=pk_set or set()))


@receiver(m2m_changed, sender=OrganizationQuestionnaire.event_series.through, dispatch_uid="integrations_oq_series")
def _on_questionnaire_series_changed(
    sender: type, instance: t.Any, action: str, pk_set: set[UUID] | None, **kwargs: t.Any
) -> None:
    if isinstance(instance, EventSeries):  # changed from the series' side
        if action.startswith("post_"):
            _listing_rules_changed(Q(event__event_series=instance))
    elif action == "pre_clear":
        instance._cleared_series_ids = list(instance.event_series.values_list("id", flat=True))
    elif action == "post_clear":
        _listing_rules_changed(Q(event__event_series_id__in=instance._cleared_series_ids))
    elif action in ("post_add", "post_remove"):
        _listing_rules_changed(Q(event__event_series_id__in=pk_set or set()))


@receiver(post_save, sender=OrganizationQuestionnaire, dispatch_uid="integrations_oq_saved")
def _on_org_questionnaire_saved(
    sender: type[OrganizationQuestionnaire], instance: OrganizationQuestionnaire, raw: bool = False, **kwargs: t.Any
) -> None:
    if raw:
        return
    _listing_rules_changed(Q(event__org_questionnaires=instance) | Q(event__event_series__org_questionnaires=instance))


@receiver(pre_delete, sender=OrganizationQuestionnaire, dispatch_uid="integrations_oq_deleting")
def _on_org_questionnaire_deleting(
    sender: type[OrganizationQuestionnaire], instance: OrganizationQuestionnaire, **kwargs: t.Any
) -> None:
    """Note the listings: a delete removes the links without an ``m2m_changed`` signal."""
    instance._listed_event_ids = list(  # type: ignore[attr-defined]
        EventLink.objects.filter(
            Q(event__org_questionnaires=instance) | Q(event__event_series__org_questionnaires=instance)
        ).values_list("event_id", flat=True)
    )


@receiver(post_delete, sender=OrganizationQuestionnaire, dispatch_uid="integrations_oq_deleted")
def _on_org_questionnaire_deleted(
    sender: type[OrganizationQuestionnaire], instance: OrganizationQuestionnaire, **kwargs: t.Any
) -> None:
    _listing_rules_changed(Q(event_id__in=instance._listed_event_ids))  # type: ignore[attr-defined]


@receiver(post_save, sender=Questionnaire, dispatch_uid="integrations_questionnaire_saved")
def _on_questionnaire_saved(
    sender: type[Questionnaire],
    instance: Questionnaire,
    raw: bool = False,
    update_fields: frozenset[str] | None = None,
    **kwargs: t.Any,
) -> None:
    if raw or (update_fields is not None and "status" not in update_fields):
        return
    _listing_rules_changed(
        Q(event__org_questionnaires__questionnaire=instance)
        | Q(event__event_series__org_questionnaires__questionnaire=instance)
    )
