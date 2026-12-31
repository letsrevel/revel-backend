"""Push/publish orchestration (spec §7.3–7.4). The Celery tasks in ``integrations.tasks`` call in.

Importing remote events into Revel lives in ``integrations.service.import_service``.
"""

import typing as t
from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from events.models import Event, Organization, TicketTier
from integrations import registry
from integrations.enums import IntegrationErrorCode
from integrations.exceptions import (
    BudgetDeferredError,
    IntegrationError,
    ProviderError,
    RetryableProviderError,
    SaleStopDeferredError,
)
from integrations.models import EventLink, PlatformConnection, TierLink
from integrations.providers.base import ListingProvider, RemoteEvent, RemoteEventRef, RemoteTicketClass
from integrations.schema import (
    EventLinkSchema,
    EventListingSchema,
    PauseResultSchema,
    SyncReportEntry,
    TierLinkSchema,
    TierPauseFailureSchema,
)
from integrations.service import connection_service, mapper, outside_sale
from integrations.service.mapper import EventNotEligible
from integrations.service.report import (
    break_link,
    remote_only_entry,
    report_entry,
    sale_stopped_entry,
    write_report,
)

logger = structlog.get_logger(__name__)


def get_link(event: Event, provider_key: str) -> EventLink | None:
    """The event's link for a provider, or None."""
    return EventLink.objects.select_related("connection").filter(event=event, connection__provider=provider_key).first()


def ensure_link(event: Event, connection: PlatformConnection) -> EventLink:
    """Get or create the (pending, unpushed) link for this event on this connection."""
    link, _created = EventLink.objects.get_or_create(
        event=event, connection=connection, defaults={"remote_id": "", "sync_state": EventLink.SyncState.PENDING}
    )
    return link


def active_connection(organization: Organization, provider_key: str) -> PlatformConnection:
    """The org's ACTIVE connection for the provider (404 when absent, 409 when revoked/pending)."""
    conn = connection_service.get_connection(organization, provider_key)
    if conn.status != PlatformConnection.Status.ACTIVE:
        raise IntegrationError(
            IntegrationErrorCode.CONNECTION_REVOKED,
            str(_("The platform connection needs to be re-established.")),
            status=409,
        )
    return conn


def request_push(event: Event, provider_key: str) -> EventLink:
    """Controller entry point: validate, mark pending, schedule the push after commit."""
    try:
        mapper.check_eligible(event)
    except EventNotEligible as e:
        raise IntegrationError(e.code, e.detail) from e
    conn = active_connection(event.organization, provider_key)
    link = ensure_link(event, conn)
    link.sync_state = EventLink.SyncState.PENDING
    link.save(update_fields=["sync_state", "updated_at"])
    from integrations.tasks import push_event_link

    link_id = str(link.id)
    transaction.on_commit(lambda: push_event_link.delay(link_id))
    return link


COUNTS_DEBOUNCE_SECONDS = 30
# Slightly shorter than the countdown so the key expires before the trailing refresh runs: an
# order landing just after that refresh must schedule the next one, not be swallowed by a stale
# key (same reasoning as ``signals.DEBOUNCE_TTL_SECONDS``).
COUNTS_DEBOUNCE_TTL_SECONDS = 25


def counts_debounce_key(link_id: UUID) -> str:
    """Cache key that collapses a burst of order notifications into one refresh."""
    return f"integrations:counts:{link_id}"


def raise_if_budget_low(provider: ListingProvider, provider_key: str) -> None:
    """Raise ``BudgetDeferredError`` below the shared budget reserve (the one definition of that gate).

    Webhook-driven work spends the instance-wide provider budget, so it honours the same
    ``INTEGRATIONS_RATE_RESERVE`` as the reconcile sweep. An unknown budget (``None``) proceeds.
    """
    remaining = provider.remaining_budget()
    if remaining is not None and remaining < settings.INTEGRATIONS_RATE_RESERVE:
        logger.warning("integration_budget_low", provider=provider_key, remaining=remaining)
        raise BudgetDeferredError(IntegrationErrorCode.PROVIDER_RATE_LIMITED, "Provider rate budget is low.")


def refresh_counts(link: EventLink) -> bool:
    """``read_counts`` for a caller that only needs to know whether it worked."""
    return read_counts(link) is not None


def read_counts(link: EventLink) -> RemoteEvent | None:
    """Pull sold counts for every linked class (spec §7.8).

    Task/beat-side: non-transient failures are recorded (revoked marks the connection, missing
    breaks the link, anything else is just logged) and reported through the return value, never
    raised. Transient failures still raise ``RetryableProviderError`` so a caller can back off.

    Returns:
        The listing as just read; ``None`` if a non-transient failure was recorded.
    """
    conn = link.connection
    provider = registry.get_provider(conn.provider)
    try:
        remote = provider.get_event(conn.token(), link.remote_id)
    except ProviderError as e:
        if e.retryable:
            raise RetryableProviderError(e.code, e.provider_message, retryable=True) from e
        if e.code == IntegrationErrorCode.CONNECTION_REVOKED:
            connection_service.mark_revoked(conn)
            return None
        if e.code == IntegrationErrorCode.REMOTE_EVENT_MISSING:
            break_link(link, e.provider_message)
            return None
        logger.warning("integration_counts_refresh_failed", link_id=str(link.id), code=e.code.value)
        return None
    sold = {c.remote_id: c.quantity_sold for c in remote.ticket_classes if c.remote_id}
    now = timezone.now()
    for tl in TierLink.objects.filter(event_link=link, remote_id__in=list(sold)):
        TierLink.objects.filter(pk=tl.pk).update(
            remote_quantity_sold=sold[tl.remote_id], counts_updated_at=now, updated_at=now
        )
    logger.info("integration_counts_refreshed", link_id=str(link.id), classes=len(sold))
    return remote


def _classes_on_sale(tier_links: list[TierLink], listed: dict[str | None, RemoteTicketClass]) -> set[str]:
    """The ids of the classes that Revel manages and that the platform shows now."""
    return {tl.remote_id for tl in tier_links if tl.remote_id in listed and not listed[tl.remote_id].hidden}


def _class_to_send(
    remote: RemoteTicketClass,
    listed: dict[str | None, RemoteTicketClass],
    on_sale: set[str],
    *,
    hide_all: bool,
    keep_hidden: bool,
) -> RemoteTicketClass:
    """The class as the push sends it. See ``_reconcile_tiers`` for ``hide_all`` and ``keep_hidden``."""
    remote_id = remote.remote_id if remote.remote_id in listed else None  # deleted on the platform → recreate it
    starts_sale = remote_id not in on_sale if remote_id else not on_sale
    hidden = hide_all or remote.hidden or (keep_hidden and starts_sale)
    return remote.model_copy(update={"remote_id": remote_id, "hidden": hidden})


def _sync_no_capacity(
    link: EventLink,
    provider: ListingProvider,
    no_capacity: dict[UUID, bool],
    listed: dict[str | None, RemoteTicketClass],
    *,
    hide_all: bool,
    keep_hidden: bool,
) -> dict[str, bool]:
    """Show or hide the existing classes of ``MappedEvent.no_capacity``; everything else about them stays.

    Returns:
        The remote id of each such class, and whether it is hidden now.
    """
    result: dict[str, bool] = {}
    for tl in TierLink.objects.filter(event_link=link, tier__in=no_capacity, remote_id__in=[i for i in listed if i]):
        was_hidden = listed[tl.remote_id].hidden
        hidden = hide_all or no_capacity[t.cast(UUID, tl.tier_id)] or (keep_hidden and was_hidden)
        if hidden != was_hidden:
            provider.set_ticket_class_paused(link.connection.token(), link.remote_id, tl.remote_id, hidden)
        result[tl.remote_id] = hidden
    return result


def _reconcile_tiers(
    link: EventLink,
    provider: ListingProvider,
    mapped: mapper.MappedEvent,
    report: list[SyncReportEntry],
    *,
    existed_before: bool,
    hide_all: bool,
    keep_hidden: bool,
) -> None:
    """Upsert every mappable tier; remove or hide the remote classes *Revel created* (spec §7.3 step 3).

    Only classes carrying a ``TierLink`` are ever deleted or hidden: a class the organizer added
    on the platform itself is left alone and reported as ``remote_only_tier``.

    ``hide_all`` hides every class. ``keep_hidden`` starts no sale: a class that is hidden on the platform
    stays hidden, and a new class is visible only if another managed class is visible now.
    """
    token = link.connection.token()
    tier_links = list(TierLink.objects.filter(event_link=link))
    links_by_tier = {tl.tier_id: tl for tl in tier_links if tl.tier_id is not None}
    # Remote classes present before this push (update path only); `quantity_sold` is the platform's own count.
    remote_before = (
        {c.remote_id: c for c in provider.get_event(token, link.remote_id).ticket_classes} if existed_before else {}
    )
    on_sale = _classes_on_sale(tier_links, remote_before)
    left_alone = _sync_no_capacity(
        link, provider, mapped.no_capacity, remote_before, hide_all=hide_all, keep_hidden=keep_hidden
    )
    upserted: set[str] = set(left_alone)
    any_visible = not all(left_alone.values())
    for m in mapped.tiers:
        tl = links_by_tier.get(m.tier.id)
        remote = _class_to_send(m.remote, remote_before, on_sale, hide_all=hide_all, keep_hidden=keep_hidden)
        any_visible = any_visible or not remote.hidden
        remote_id = provider.upsert_ticket_class(token, link.remote_id, remote)
        upserted.add(remote_id)
        if tl is None:
            TierLink.objects.create(tier=m.tier, event_link=link, remote_id=remote_id)
        elif tl.remote_id != remote_id:
            tl.remote_id = remote_id
            tl.save(update_fields=["remote_id", "updated_at"])
    if keep_hidden and not any_visible:
        report.append(sale_stopped_entry())
    links_by_remote = {tl.remote_id: tl for tl in TierLink.objects.filter(event_link=link)}
    for stale_id, remote_class in remote_before.items():
        if stale_id is None or stale_id in upserted:
            continue
        tl = links_by_remote.get(stale_id)
        if tl is None:
            # Never Revel's: the organizer created this class on the platform. Hands off.
            report.append(remote_only_entry(remote_class.name))
            continue
        # The tier was deleted in Revel (its TierLink survives with tier=None) or became unmappable.
        if max(remote_class.quantity_sold, tl.remote_quantity_sold) == 0:
            provider.delete_ticket_class(token, link.remote_id, stale_id)
            tl.delete()
        elif not remote_class.hidden:
            # `remote_paused` stays untouched: it means "the organizer pressed pause", not this.
            provider.set_ticket_class_paused(token, link.remote_id, stale_id, True)


def _apply_status(link: EventLink, provider: ListingProvider, event: Event, report: list[SyncReportEntry]) -> bool:
    """Mirror Revel's status onto a live listing.

    Returns:
        True when ``link.remote_status`` was changed in memory and has to be persisted. A push
        that leaves it alone must never write the column back: the value was loaded when the
        task started and a webhook may have moved it since.
    """
    token = link.connection.token()
    if link.remote_status != EventLink.RemoteStatus.LIVE:
        return False  # first push and drafts stay drafts; publishing is an explicit action
    if event.status == Event.EventStatus.CANCELLED:
        provider.cancel_event(token, link.remote_id)
        link.remote_status = EventLink.RemoteStatus.CANCELLED
        return True
    if event.status == Event.EventStatus.DRAFT:
        report.append(
            report_entry(
                IntegrationErrorCode.UNPUBLISH_REFUSED,
                str(
                    _("The listing is live and cannot be unpublished from here; cancel it or edit it on the platform.")
                ),
            )
        )
    return False


def _follow_publication(link: EventLink, ref: RemoteEventRef) -> None:
    """Save that the listing is live: it was published on the platform and no notification came (yet).

    Only a row that is still a draft changes: another push or a notification can have moved it meanwhile.
    """
    if ref.status != "live" or link.remote_status != EventLink.RemoteStatus.DRAFT:
        return
    EventLink.objects.filter(pk=link.pk, remote_status=EventLink.RemoteStatus.DRAFT).update(
        remote_status=EventLink.RemoteStatus.LIVE, updated_at=timezone.now()
    )
    link.refresh_from_db(fields=["remote_status"])


def push_link(link: EventLink) -> EventLink:
    """Full-state push. Safe to retry; writes only to integrations models (never to Event/TicketTier)."""
    event = link.event
    conn = link.connection
    provider = registry.get_provider(conn.provider)
    token = conn.token()
    try:
        mapper.check_eligible(event)
    except EventNotEligible as e:
        logger.info("integration_push_ineligible", link_id=str(link.id), code=e.code.value)
        if outside_sale.stop_if_needed(link):
            return link
        return write_report(link, [report_entry(e.code, e.detail)], EventLink.SyncState.FAILED)
    if link.remote_status == EventLink.RemoteStatus.CANCELLED:
        return write_report(link, [], EventLink.SyncState.IN_SYNC)  # a cancelled listing is terminal
    existing_links = {tl.tier_id: tl for tl in TierLink.objects.filter(event_link=link) if tl.tier_id is not None}
    mapped = mapper.map_event(
        event,
        remote_paused={tid: tl.remote_paused for tid, tl in existing_links.items()},
        remote_tier_ids={tid: tl.remote_id for tid, tl in existing_links.items()},
        paused_by_import={tid for tid, tl in existing_links.items() if tl.paused_by_import},
    )
    report = list(mapped.report)
    existed_before = bool(link.remote_id)
    status_changed = False
    try:
        if existed_before:
            update = mapped.remote if mapped.has_listable else mapped.remote.model_copy(update={"currency": ""})
            try:
                ref: RemoteEventRef = provider.update_event(token, link.remote_id, update)
            except ProviderError as e:
                if e.code != IntegrationErrorCode.REMOTE_EVENT_MISSING:
                    raise
                return break_link(link, e.provider_message, report=report)
            _follow_publication(link, ref)
        else:
            ref = provider.create_event(token, conn.remote_account_id, mapped.remote)
            link.remote_id, link.remote_url = ref.remote_id, ref.url
            link.remote_status = EventLink.RemoteStatus.DRAFT
            link.save(update_fields=["remote_id", "remote_url", "remote_status", "updated_at"])
        # Sent even when empty: clearing the description in Revel must clear it remotely too.
        provider.set_description(token, link.remote_id, mapped.remote.description_html)
        live = link.remote_status == EventLink.RemoteStatus.LIVE
        _reconcile_tiers(
            link,
            provider,
            mapped,
            report,
            existed_before=existed_before,
            # A live listing of a cancelled event is cancelled below. The platform can refuse that, so hide first.
            hide_all=live and event.status == Event.EventStatus.CANCELLED,
            keep_hidden=live and event.status == Event.EventStatus.DRAFT,  # a draft neither stops nor starts a sale
        )
        status_changed = _apply_status(link, provider, event, report)
    except ProviderError as e:
        if e.retryable:
            raise RetryableProviderError(e.code, e.provider_message, retryable=True) from e
        if e.code == IntegrationErrorCode.CONNECTION_REVOKED:
            connection_service.mark_revoked(conn)
        refusal = report_entry(e.code, str(_("The platform rejected the update.")), e.provider_message)
        report.append(refusal)
        logger.warning("integration_push_failed", link_id=str(link.id), code=e.code.value)
        write_report(link, report, EventLink.SyncState.FAILED)
        # The push may have put classes on sale before it failed, and it did not cancel the listing.
        outside_sale.stop_if_needed(link, heal=True, refusal=refusal)
        return link
    link.last_pushed_at = timezone.now()
    # `remote_status` is written back only when this push moved it: a concurrent
    # ``event.published`` webhook must not be clobbered by the value loaded at task start.
    fields = ["last_pushed_at", "updated_at"] + (["remote_status"] if status_changed else [])
    link.save(update_fields=fields)
    logger.info("integration_pushed", link_id=str(link.id), provider=conn.provider, remote_id=link.remote_id)
    write_report(link, report, EventLink.SyncState.IN_SYNC)
    # The event or the listing may have changed during the platform calls.
    outside_sale.stop_if_needed(link, heal=True)
    return link


def note_retry(link: EventLink, error: ProviderError, *, exhausted: bool = False) -> EventLink:
    """Record a transient provider failure: ``pending`` while retries remain, ``failed`` once spent."""
    if isinstance(error, SaleStopDeferredError):
        return link  # the report already says that tickets are still on sale
    detail = (
        _("The platform kept refusing the push; try again later.")
        if exhausted
        else _("The platform is busy; the push will be retried shortly.")
    )
    state = EventLink.SyncState.FAILED if exhausted else EventLink.SyncState.PENDING
    # Keep the provider's own code: a 5xx and a transport error are both retryable but arrive as
    # `provider_rejected`, and the codes are a stable contract the frontend renders copy from.
    entry = report_entry(error.code, str(detail), error.provider_message)
    return write_report(link, [entry], state)


def note_failure(link: EventLink, error: Exception) -> EventLink:
    """Record an unexpected failure so the row never claims to be ``pending`` after the task died."""
    entry = report_entry(
        IntegrationErrorCode.PROVIDER_REJECTED, str(_("The push failed unexpectedly.")), str(error) or None
    )
    return write_report(link, [entry], EventLink.SyncState.FAILED)


def to_link_schema(link: EventLink) -> EventLinkSchema:
    """Serialize a link with its tiers and report."""
    provider = registry.get_provider(link.connection.provider)
    tiers = (
        TierLink.objects.filter(event_link=link).select_related("tier").order_by("tier__display_order", "tier__name")
    )
    return EventLinkSchema(
        provider=provider.key,
        display_name=provider.display_name,
        remote_id=link.remote_id,
        remote_url=link.remote_url,
        # django-stubs types CharField.__get__ as `str` even with `choices=`, so mypy needs a hint
        # here; each column only ever holds the corresponding TextChoices value.
        remote_status=t.cast(EventLink.RemoteStatus, link.remote_status),
        sync_state=t.cast(EventLink.SyncState, link.sync_state),
        origin=t.cast(EventLink.Origin, link.origin),
        auto_sync=link.auto_sync,
        effective_auto_sync=link.effective_auto_sync,
        last_pushed_at=link.last_pushed_at,
        last_pulled_at=link.last_pulled_at,
        sync_report=[SyncReportEntry.model_validate(e) for e in link.sync_report],
        tiers=[
            TierLinkSchema(
                tier_id=tl.tier.id,
                tier_name=tl.tier.name,
                remote_id=tl.remote_id,
                remote_quantity_sold=tl.remote_quantity_sold,
                counts_updated_at=tl.counts_updated_at,
                remote_paused=tl.remote_paused,
            )
            for tl in tiers
            if tl.tier is not None  # orphan links keep a deleted tier's remote_id for reconcile only
        ],
    )


def list_listings(event: Event) -> list[EventListingSchema]:
    """One row per enabled provider: the organization's connection state and this event's link, if any.

    Disabled providers are skipped even when a link exists, so a self-hoster who removes the
    credentials sees the listing disappear rather than fail.
    """
    connections = {c.provider: c for c in PlatformConnection.objects.filter(organization=event.organization)}
    links = {
        link.connection.provider: link for link in EventLink.objects.filter(event=event).select_related("connection")
    }
    rows: list[EventListingSchema] = []
    for provider in registry.enabled_providers():
        conn = connections.get(provider.key)
        link = links.get(provider.key)
        rows.append(
            EventListingSchema(
                provider=provider.key,
                display_name=provider.display_name,
                # django-stubs types CharField.__get__ as `str` even with `choices=`; see to_link_schema.
                connection_status=t.cast(PlatformConnection.Status, conn.status) if conn else None,
                link=to_link_schema(link) if link else None,
            )
        )
    return rows


def _require_pushed_link(event: Event, provider_key: str) -> EventLink:
    link = get_link(event, provider_key)
    if link is None or not link.remote_id:
        raise IntegrationError(
            IntegrationErrorCode.PROVIDER_NOT_CONNECTED, str(_("Push the event to the platform first.")), status=404
        )
    if link.sync_state == EventLink.SyncState.BROKEN:
        raise IntegrationError(
            IntegrationErrorCode.REMOTE_EVENT_MISSING,
            str(_("The listing no longer exists on the platform. Push again to recreate it.")),
            status=409,
        )
    return link


def _refuse_if_blocked(event: Event) -> None:
    """A request that puts tickets on sale outside is refused while the event does not fit."""
    if block := mapper.sale_block(event):
        raise IntegrationError(block.code, block.detail)


def publish_link(event: Event, provider_key: str) -> EventLink:
    """Explicit publish (spec §7.4). Synchronous so the organizer sees the platform's answer."""
    link = _require_pushed_link(event, provider_key)
    _refuse_if_blocked(event)
    if link.remote_status == EventLink.RemoteStatus.LIVE:
        return link
    provider = registry.get_provider(provider_key)
    try:
        provider.publish_event(link.connection.token(), link.remote_id)
    except ProviderError as e:
        if e.code == IntegrationErrorCode.REMOTE_EVENT_MISSING:
            link.sync_state, link.remote_id = EventLink.SyncState.BROKEN, ""
            TierLink.objects.filter(event_link=link).delete()
            link.save(update_fields=["sync_state", "remote_id", "updated_at"])
            raise IntegrationError(
                e.code,
                str(_("The listing no longer exists on the platform. Push again to recreate it.")),
                e.provider_message,
                status=409,
            ) from e
        if e.code == IntegrationErrorCode.CONNECTION_REVOKED:
            connection_service.mark_revoked(link.connection)
        status = (
            502
            if e.code in (IntegrationErrorCode.PROVIDER_REJECTED, IntegrationErrorCode.PROVIDER_RATE_LIMITED)
            else 400
        )
        raise IntegrationError(
            e.code, str(_("The platform refused to publish the listing.")), e.provider_message, status=status
        ) from e
    link.remote_status = EventLink.RemoteStatus.LIVE
    link.save(update_fields=["remote_status", "updated_at"])
    logger.info("integration_published", link_id=str(link.id), provider=provider_key)
    outside_sale.stop_after_commit(str(link.id))  # the event may have changed during the platform call
    return link


def set_remote_paused(event: Event, provider_key: str, *, tier_id: UUID | None, paused: bool) -> PauseResultSchema:
    """Kill switch on the platform side (spec §7.7): synchronous, one call per tier, partial failures returned."""
    link = _require_pushed_link(event, provider_key)
    if not paused:
        _refuse_if_blocked(event)
    provider = registry.get_provider(provider_key)
    token = link.connection.token()
    qs = (
        TierLink.objects.filter(event_link=link, tier__isnull=False)
        .select_related("tier")
        .order_by("tier__display_order", "tier__name")
    )
    if tier_id is not None:
        qs = qs.filter(tier_id=tier_id)
    links = list(qs)
    if tier_id is not None and not links:
        raise IntegrationError(
            IntegrationErrorCode.TIER_NOT_LINKED, str(_("This tier is not linked to the platform.")), status=404
        )
    # A resume shows only what a push would show, so it reads the same mapping (#2086). A tier that is in
    # neither ``mapped.tiers`` nor ``mapped.no_capacity`` has no entry and stays hidden.
    hidden_by_tier: dict[UUID, bool] = {}
    if not paused:
        tier_links = {tl.tier_id: tl for tl in TierLink.objects.filter(event_link=link) if tl.tier_id is not None}
        resumed = {tl.tier_id for tl in links}
        mapped = mapper.map_event(
            event,
            remote_paused={tid: tl.remote_paused and tid not in resumed for tid, tl in tier_links.items()},
            remote_tier_ids={tid: tl.remote_id for tid, tl in tier_links.items()},
            paused_by_import={tid for tid, tl in tier_links.items() if tl.paused_by_import},
        )
        hidden_by_tier = {m.tier.id: m.remote.hidden for m in mapped.tiers} | mapped.no_capacity
    updated: list[UUID] = []
    failed: list[TierPauseFailureSchema] = []
    for index, tl in enumerate(links):
        tier = t.cast(TicketTier, tl.tier)
        hidden = paused or hidden_by_tier.get(tier.id, True)
        try:
            provider.set_ticket_class_paused(token, link.remote_id, tl.remote_id, hidden)
        except ProviderError as e:
            revoked = e.code == IntegrationErrorCode.CONNECTION_REVOKED
            failed.append(
                TierPauseFailureSchema(
                    tier_id=tier.id,
                    tier_name=tier.name,
                    code=IntegrationErrorCode.CONNECTION_REVOKED if revoked else IntegrationErrorCode.PAUSE_FAILED,
                    detail=str(_("The platform refused to change this tier's sales state.")),
                    provider_message=e.provider_message,
                )
            )
            if revoked:
                connection_service.mark_revoked(link.connection)
                for remaining in links[index + 1 :]:
                    remaining_tier = t.cast(TicketTier, remaining.tier)
                    failed.append(
                        TierPauseFailureSchema(
                            tier_id=remaining_tier.id,
                            tier_name=remaining_tier.name,
                            code=IntegrationErrorCode.CONNECTION_REVOKED,
                            detail=str(_("The platform connection is no longer valid; this tier was not attempted.")),
                            provider_message=None,
                        )
                    )
                break
            continue
        tl.remote_paused = paused
        tl.save(update_fields=["remote_paused", "updated_at"])
        updated.append(tier.id)
    if not paused:
        outside_sale.stop_after_commit(str(link.id))
    logger.info(
        "integration_remote_pause", link_id=str(link.id), paused=paused, updated=len(updated), failed=len(failed)
    )
    return PauseResultSchema(paused=paused, updated=updated, failed=failed, link=to_link_schema(link))


def set_link_auto_sync(event: Event, provider_key: str, auto_sync: bool | None) -> EventLink:
    """Per-event override of the connection's auto-sync default (null = inherit)."""
    link = get_link(event, provider_key)
    if link is None:
        raise IntegrationError(
            IntegrationErrorCode.PROVIDER_NOT_CONNECTED, str(_("Push the event to the platform first.")), status=404
        )
    link.auto_sync = auto_sync
    link.save(update_fields=["auto_sync", "updated_at"])
    return link
