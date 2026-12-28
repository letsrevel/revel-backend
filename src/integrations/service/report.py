"""The sync report of a listing: what the organizer reads about the last thing Revel did with it."""

from django.utils.translation import gettext as _

from events.models import TicketTier
from integrations.enums import IntegrationErrorCode
from integrations.models import EventLink, TierLink
from integrations.schema import SyncReportEntry


def report_entry(
    code: IntegrationErrorCode, detail: str, provider_message: str | None = None, *, tier: TicketTier | None = None
) -> SyncReportEntry:
    """Build one report row."""
    return SyncReportEntry(
        scope="tier" if tier else "event",
        tier_id=tier.id if tier else None,
        tier_name=tier.name if tier else None,
        code=code,
        detail=detail,
        provider_message=provider_message,
    )


def remote_only_entry(name: str) -> SyncReportEntry:
    """The report row of a ticket class that the organizer made on the platform."""
    return SyncReportEntry(
        scope="tier",
        tier_id=None,
        tier_name=name,
        code=IntegrationErrorCode.REMOTE_ONLY_TIER,
        detail=str(_("This ticket class exists only on the platform and is left untouched.")),
    )


def sale_stopped_entry() -> SyncReportEntry:
    """The report row of a listing on which no class that Revel manages is on sale."""
    return report_entry(IntegrationErrorCode.SALE_STOPPED, str(_("Ticket sales on the platform are stopped.")))


def write_report(link: EventLink, entries: list[SyncReportEntry], state: str) -> EventLink:
    """Replace the link's report and sync state."""
    link.sync_report = [e.model_dump(mode="json") for e in entries]
    link.sync_state = state
    link.save(update_fields=["sync_report", "sync_state", "updated_at"])
    return link


def break_link(
    link: EventLink, provider_message: str | None, *, report: list[SyncReportEntry] | None = None
) -> EventLink:
    """The remote listing is gone: clear the id, drop tier links, mark broken (shared by push and refresh).

    ``report`` lets a caller mid-push (which already has an in-flight report list with this
    attempt's mapper entries) keep those instead of falling back to the link's last saved report.
    """
    link.remote_id = ""
    TierLink.objects.filter(event_link=link).delete()
    link.save(update_fields=["remote_id", "updated_at"])
    entries = list(report) if report is not None else [SyncReportEntry.model_validate(e) for e in link.sync_report]
    entries.append(
        report_entry(
            IntegrationErrorCode.REMOTE_EVENT_MISSING,
            str(_("The listing no longer exists on the platform. Push again to recreate it.")),
            provider_message,
        )
    )
    return write_report(link, entries, EventLink.SyncState.BROKEN)
