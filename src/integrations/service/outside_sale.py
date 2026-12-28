"""Stop the sale of a live listing whose event no longer fits an outside platform.

A stop hides every ticket class that Revel manages. ``TierLink.remote_paused`` is left as it is (it records
the organizer's pause), so the next push of an event that fits again puts the classes back.
"""

import typing as t
from uuid import UUID

import structlog
from django.db import transaction
from django.utils.translation import gettext as _

from events.models import Event
from integrations import registry
from integrations.enums import IntegrationErrorCode
from integrations.exceptions import ProviderError, SaleStopDeferredError
from integrations.models import EventLink, PlatformConnection, TierLink
from integrations.providers.base import RemoteEvent
from integrations.schema import SyncReportEntry
from integrations.service import connection_service, mapper
from integrations.service.mapper import EventNotEligible
from integrations.service.report import (
    break_link,
    remote_only_entry,
    report_entry,
    sale_stopped_entry,
    write_report,
)
from integrations.tasks import stop_outside_sale

logger = structlog.get_logger(__name__)


def must_stop(
    link: EventLink, event: Event, *, heal: bool = False, screened: bool | None = None
) -> EventNotEligible | None:
    """Why this listing's sale has to be stopped now, or ``None``.

    A cancelled event with auto-sync on is left to the push, which cancels the listing, if the event may be
    pushed. ``heal`` stops that one too. Use it where no such push follows: at the end of a push, after a
    publication, and in the reconcile sweep.
    """
    block = mapper.sale_block(event, screened=screened)
    if block is None:
        return None
    if block.code == IntegrationErrorCode.EVENT_CANCELLED and link.effective_auto_sync and not heal:
        try:
            mapper.check_eligible(event)
        except EventNotEligible:
            return block
        return None
    return block


def has_class_on_sale(link: EventLink, remote: RemoteEvent) -> bool:
    """Whether the listing shows a ticket class that Revel manages."""
    visible = [c.remote_id for c in remote.ticket_classes if not c.hidden and c.remote_id]
    return TierLink.objects.filter(event_link=link, remote_id__in=visible).exists()


def stop_if_needed(
    link: EventLink,
    remote: RemoteEvent | None = None,
    *,
    heal: bool = False,
    refusal: SyncReportEntry | None = None,
) -> bool:
    """Read the link and its event again and stop the sale of a live listing that no longer fits.

    Args:
        link: The listing; it is refreshed in place.
        remote: The listing as the platform has it, when the caller just read it.
        heal: See ``must_stop``.
        refusal: The row of the push that the platform refused just now; it stays in the report.

    Returns:
        True if a stop ran (the outcome is in the link's report).

    Raises:
        SaleStopDeferredError: The platform is busy; the report already says so.
    """
    link.refresh_from_db()
    if (
        link.remote_status != EventLink.RemoteStatus.LIVE
        or not link.remote_id
        or link.sync_state == EventLink.SyncState.BROKEN
    ):
        return False
    # Not ``link.event``: that object was loaded before the platform calls, and it is the caller's.
    block = must_stop(link, Event.objects.get(pk=link.event_id), heal=heal)
    if block is None:
        return False
    entries = [report_entry(block.code, block.detail)] + ([refusal] if refusal else [])
    if remote is None:
        remote = _read_listing(link, entries)
        if remote is None:
            return True
        # The event can fit again since the first read: the platform call takes time.
        if must_stop(link, Event.objects.get(pk=link.event_id), heal=heal) is None:
            return False
    logger.info("integration_sale_stop", link_id=str(link.id), code=block.code.value)
    _stop(link, remote, entries)
    return True


def _failed_entry(provider_message: str | None, tl: TierLink | None = None) -> SyncReportEntry:
    return report_entry(
        IntegrationErrorCode.SALE_STOP_FAILED,
        str(_("The sale could not be stopped. Tickets are still on sale on the platform.")),
        provider_message,
        tier=tl.tier if tl else None,
    )


def _deferred(link: EventLink, entries: list[SyncReportEntry], e: ProviderError) -> SaleStopDeferredError:
    write_report(link, entries, EventLink.SyncState.FAILED)
    return SaleStopDeferredError(e.code, e.provider_message, retryable=True)


def _read_listing(link: EventLink, entries: list[SyncReportEntry]) -> RemoteEvent | None:
    """The listing as the platform has it; ``None`` when the failure to read it is written to the report."""
    conn = link.connection
    try:
        return registry.get_provider(conn.provider).get_event(conn.token(), link.remote_id)
    except ProviderError as e:
        if e.code == IntegrationErrorCode.REMOTE_EVENT_MISSING:
            break_link(link, e.provider_message, report=entries)
            return None
        entries.append(_failed_entry(e.provider_message))
        if e.retryable:
            raise _deferred(link, entries, e) from e
        if e.code == IntegrationErrorCode.CONNECTION_REVOKED:
            connection_service.mark_revoked(conn)
        write_report(link, entries, EventLink.SyncState.FAILED)
        return None


def _hide_classes(
    link: EventLink, managed: list[TierLink], remote: RemoteEvent, entries: list[SyncReportEntry]
) -> bool:
    """Hide every visible class that Revel manages; add a row for each refusal.

    Returns:
        True if the platform hid all of them.
    """
    conn = link.connection
    provider = registry.get_provider(conn.provider)
    token = conn.token()
    visible = {c.remote_id for c in remote.ticket_classes if not c.hidden}
    stopped = True
    for tl in managed:
        if tl.remote_id not in visible:
            continue
        try:
            provider.set_ticket_class_paused(token, link.remote_id, tl.remote_id, True)
        except ProviderError as e:
            stopped = False
            entries.append(_failed_entry(e.provider_message, tl))
            logger.warning("integration_sale_stop_failed", link_id=str(link.id), code=e.code.value)
            if e.retryable:
                raise _deferred(link, entries, e) from e
            if e.code == IntegrationErrorCode.CONNECTION_REVOKED:
                connection_service.mark_revoked(conn)
                break
    return stopped


def _stop(link: EventLink, remote: RemoteEvent, entries: list[SyncReportEntry]) -> None:
    """Hide the managed classes of the listing just read, and write the report. ``entries`` holds the reason."""
    managed = list(
        TierLink.objects.filter(event_link=link)
        .select_related("tier")
        .order_by("tier__display_order", "tier__name", "remote_id")
    )
    if _hide_classes(link, managed, remote, entries):
        entries.append(sale_stopped_entry())
    ours = {tl.remote_id for tl in managed}
    entries.extend(remote_only_entry(c.name) for c in remote.ticket_classes if c.remote_id not in ours)
    write_report(link, entries, EventLink.SyncState.FAILED)


def stop_after_commit(link_id: str) -> None:
    """Queue the stop task. It reads the event again and does nothing while the event fits.

    Publish and resume call this too: their request holds row locks, so it must not make the calls of a stop.
    """

    def send() -> None:
        stop_outside_sale.delay(link_id)

    transaction.on_commit(send, robust=True)


def schedule_sale_stop(event_ids: t.Iterable[UUID], *, heal: bool = False) -> None:
    """Queue a stop, after commit, for each live listing of these events that no longer fits.

    Args:
        event_ids: The events that changed.
        heal: See ``must_stop``.
    """
    links = (
        EventLink.objects.select_related("connection", "event")
        .filter(
            event_id__in=list(event_ids),
            remote_status=EventLink.RemoteStatus.LIVE,
            connection__status=PlatformConnection.Status.ACTIVE,
        )
        .exclude(remote_id="")
        .exclude(sync_state=EventLink.SyncState.BROKEN)
    )
    for link in links:
        if link.connection.provider in registry.PROVIDERS and must_stop(link, link.event, heal=heal):
            stop_after_commit(str(link.id))
