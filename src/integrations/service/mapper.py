"""Revel models → neutral provider shapes (spec §7.2). Pure translation, no provider I/O."""

import html
import re
import typing as t
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from django.conf import settings
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.geos import Point
from django.contrib.gis.measure import D
from django.utils.html import strip_tags
from django.utils.translation import gettext as _

from common.sanitizers import render_markdown
from events.models import Event, OrganizationQuestionnaire, TicketTier
from geo.models import City
from integrations.enums import IntegrationErrorCode
from integrations.providers.base import RemoteEvent, RemoteTicketClass, RemoteVenue
from integrations.schema import SyncReportEntry

SUMMARY_MAX_CHARS = 140
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")
_NON_HEADING_BLOCK = re.compile(r"<(p|li|blockquote)[^>]*>(.*?)</\1>", re.DOTALL)
_HEADING_BLOCK = re.compile(r"<(h[1-6])[^>]*>(.*?)</\1>", re.DOTALL)


class EventNotEligible(Exception):
    """The event cannot be listed on any external platform (spec §7.1)."""

    def __init__(self, code: IntegrationErrorCode, detail: str) -> None:
        """Initialize with the stable error code and a human-readable detail."""
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class MappedTier:
    """A mappable ticket tier paired with its neutral representation."""

    tier: TicketTier
    remote: RemoteTicketClass


@dataclass(frozen=True)
class MappedEvent:
    """The neutral event, its mappable tiers, and the sync report for skipped tiers.

    ``no_capacity`` holds the tiers that are skipped only because Revel does not know their capacity, with the
    answer of ``tier_hidden``. A push does not create, change or delete their class. It only shows or hides it.

    ``has_listable`` is false when no tier can be listed and no class of ``no_capacity`` is on the platform. The
    currency of ``remote`` then says nothing about the listing, so only a new listing takes it.
    """

    remote: RemoteEvent
    tiers: list[MappedTier]
    report: list[SyncReportEntry]
    no_capacity: dict[UUID, bool]
    has_listable: bool


def has_required_checkbox(obj: Event | TicketTier) -> bool:
    """Whether the event or tier has a required checkbox (#2071). A sale outside asks none."""
    return any(box["required"] for box in obj.checkboxes)


def _access_block(event: Event, screened: bool | None) -> EventNotEligible | None:
    """Why an event that is no draft is not open to everybody, so an outside platform cannot sell it."""
    if event.event_type != Event.EventType.PUBLIC:
        return EventNotEligible(
            IntegrationErrorCode.EVENT_PRIVATE, _("Only public events can be listed on external platforms.")
        )
    if event.status == Event.EventStatus.CLOSED:
        return EventNotEligible(IntegrationErrorCode.EVENT_CLOSED, _("Closed events cannot be listed externally."))
    if event.visibility not in Event.Visibility.publicly_accessible():
        return EventNotEligible(
            IntegrationErrorCode.EVENT_HIDDEN, _("Only public or unlisted events can be listed externally.")
        )
    if has_required_checkbox(event):
        return EventNotEligible(
            IntegrationErrorCode.EVENT_REQUIRED_CHECKBOX,
            _("Events with a required checkbox cannot be listed externally."),
        )
    if screened is None:
        screened = (
            OrganizationQuestionnaire.objects.screening(event=event.pk, series=event.event_series_id)
            .filter(organization=event.organization_id)
            .exists()
        )
    if screened:
        return EventNotEligible(
            IntegrationErrorCode.EVENT_QUESTIONNAIRE,
            _("Events with an admission questionnaire cannot be listed externally."),
        )
    return None


def check_eligible(event: Event) -> None:
    """Raise ``EventNotEligible`` unless the event may be pushed.

    A draft or cancelled event is not checked for closed status, visibility or questionnaire. The push of a
    draft with a live listing shows no ticket class that is hidden there, so it does not start a sale again.
    The push of a cancelled event cancels the listing.
    """
    if event.event_type != Event.EventType.PUBLIC:
        raise EventNotEligible(
            IntegrationErrorCode.EVENT_PRIVATE, _("Only public events can be listed on external platforms.")
        )
    if event.is_open_ended:
        raise EventNotEligible(
            IntegrationErrorCode.EVENT_OPEN_ENDED, _("The event needs an end time to be listed externally.")
        )
    if not event.requires_ticket:
        raise EventNotEligible(
            IntegrationErrorCode.EVENT_NO_TICKETS, _("Only ticketed events can be listed externally.")
        )
    if event.status in (Event.EventStatus.DRAFT, Event.EventStatus.CANCELLED):
        return
    if block := _access_block(event, None):
        raise block


def sale_block(event: Event, *, screened: bool | None = None) -> EventNotEligible | None:
    """Why the event must not be on sale outside, or ``None``.

    A draft never blocks: an imported event stays a draft while its sale runs on the platform. An event
    without an end time or without tickets cannot be pushed, but that does not stop a running sale.

    Args:
        event: The event to check.
        screened: Whether the event has an admission questionnaire, when the caller already knows.
    """
    if event.status == Event.EventStatus.DRAFT:
        return None
    if event.status == Event.EventStatus.CANCELLED:
        return EventNotEligible(IntegrationErrorCode.EVENT_CANCELLED, _("The event is cancelled."))
    return _access_block(event, screened)


def event_timezone(event: Event) -> str:
    """IANA zone for the listing: the event city's zone when known, else the instance default."""
    city = event.city
    if city is not None and city.timezone:
        return str(city.timezone)
    return str(settings.TIME_ZONE)


def _collapse_whitespace(text: str) -> str:
    """Collapse runs of whitespace (including embedded newlines) to single spaces."""
    return re.sub(r"\s+", " ", text).strip()


def _first_block_text(pattern: re.Pattern[str], rendered: str) -> str:
    """First non-empty, whitespace-collapsed text among a compiled block-tag pattern's matches."""
    for _tag, block in pattern.findall(rendered):
        candidate = _collapse_whitespace(html.unescape(strip_tags(block)))
        if candidate:
            return candidate
    return ""


def summary_from_markdown(md: str | None) -> str:
    """Plain-text first sentence of the description, truncated to the provider cap.

    A heading is a worse public summary than real body text, so non-heading blocks
    (``p``, ``li``, ``blockquote``) are tried first, in document order; only when none of
    those carries text does the first heading (``h1``-``h6``) serve as the fallback; only
    when that is empty too does the whole rendered text (whitespace-collapsed) get used.
    """
    if not md:
        return ""
    # Drop render_markdown's truncation marker so it can never be picked as the summary.
    rendered = render_markdown(md).removesuffix("<p>…</p>")
    fragment = _first_block_text(_NON_HEADING_BLOCK, rendered) or _first_block_text(_HEADING_BLOCK, rendered)
    text = fragment or _collapse_whitespace(html.unescape(strip_tags(rendered)))
    if not text:
        return ""
    first = _SENTENCE_END.split(text, maxsplit=1)[0].strip()
    if len(first) > SUMMARY_MAX_CHARS:
        return first[: SUMMARY_MAX_CHARS - 1] + "…"
    return first


def _venue(event: Event) -> RemoteVenue | None:
    if event.is_virtual or not (event.address or event.city_id):
        return None
    point = event.location
    return RemoteVenue(
        name=event.name,
        address=event.address or "",
        city=event.city.name if event.city else "",
        country=event.city.iso2.upper() if event.city else "",
        latitude=point.y if point else None,
        longitude=point.x if point else None,
    )


def tier_hidden(tier: TicketTier, remote_paused: bool, *, paused_by_import: bool = False) -> bool:
    """Whether the class of a tier must be hidden, when no skip rule of ``map_event`` applies.

    Read by ``map_event``, which the push and ``sync_service.set_remote_paused`` (resume) both use. A resume
    keeps a skipped tier hidden (#2086). The exception is a tier in ``MappedEvent.no_capacity``: its class
    takes the answer of this function.

    ``paused_by_import`` (``TierLink.paused_by_import``) means that Revel cannot sell the tier, not that the
    organizer stopped the sale. A pause by the delete of a membership tier still counts: the tier was restricted.
    """
    return (
        tier.visibility != TicketTier.Visibility.PUBLIC
        or tier.purchasable_by != TicketTier.PurchasableBy.PUBLIC
        or (tier.sales_paused and (not paused_by_import or tier.paused_by_tier_delete))
        or remote_paused
    )


def _tier_skip_before_currency(tier: TicketTier, event: Event) -> tuple[IntegrationErrorCode, str] | None:
    """Every skip rule that does not depend on the event's chosen currency."""
    if tier.price_type != TicketTier.PriceType.FIXED:
        return IntegrationErrorCode.TIER_VARIABLE_PRICE, _("Pay-what-you-can tiers cannot be listed externally.")
    # Precedence when several reasons match (first wins): variable price, restricted to membership
    # tiers (tier_members_only), grants a day membership (tier_grants_membership), a required checkbox
    # (tier_required_checkbox), non-public purchasable_by (tier_purchase_restricted), then seated / offline / capacity.
    # `restricted_to_membership_tiers` is prefetched by map_event()'s queryset, so `.exists()`
    # here reuses that prefetch cache (0 queries per tier) — chaining a `.filter()` on it
    # instead would bypass the cache and reintroduce an N+1 across tiers.
    if tier.restricted_to_membership_tiers.exists():
        return IntegrationErrorCode.TIER_MEMBERS_ONLY, _("Membership-restricted tiers cannot be listed externally.")
    # A sale on the external platform creates no Revel ticket, so it could never grant the day membership.
    if tier.grants_membership_tier_id:
        return IntegrationErrorCode.TIER_GRANTS_MEMBERSHIP, _(
            "Not listed: this tier grants a day membership, which can only be issued through Revel."
        )
    # Nobody would give the required answer. A required checkbox of the event is in ``_access_block``.
    if has_required_checkbox(tier):
        return IntegrationErrorCode.TIER_REQUIRED_CHECKBOX, _(
            "Not listed: this ticket has a required checkbox, which can only be answered on Revel."
        )
    # The platform cannot check membership or invitations, so only tiers anyone may buy are listed (#1332).
    if tier.purchasable_by != TicketTier.PurchasableBy.PUBLIC:
        return IntegrationErrorCode.TIER_PURCHASE_RESTRICTED, _(
            "Tiers limited to members, invitees or non-members cannot be listed externally."
        )
    # A sale on the external platform is one person per ticket and creates no group.
    if tier.people_per_ticket > 1:
        return IntegrationErrorCode.TIER_GROUP, _("Group tickets cannot be listed externally.")
    if tier.seat_assignment_mode != TicketTier.SeatAssignmentMode.NONE:
        return IntegrationErrorCode.TIER_SEATED, _("Seated tiers cannot be listed externally.")
    if tier.payment_method not in (TicketTier.PaymentMethod.ONLINE, TicketTier.PaymentMethod.FREE):
        return IntegrationErrorCode.TIER_OFFLINE_PAYMENT, _(
            "Tiers paid offline or at the door cannot be listed externally."
        )
    if tier.total_quantity is None and event.effective_capacity == 0:
        return IntegrationErrorCode.TIER_NO_CAPACITY, _(
            "Set a quantity on the tier or a maximum attendance on the event."
        )
    return None


def _tier_skip(tier: TicketTier, event: Event, currency: str) -> tuple[IntegrationErrorCode, str] | None:
    skip = _tier_skip_before_currency(tier, event)
    # The capacity comes last: ``MappedEvent.no_capacity`` needs the tiers that have no other reason.
    if skip is not None and skip[0] != IntegrationErrorCode.TIER_NO_CAPACITY:
        return skip
    if tier.currency != currency:
        return IntegrationErrorCode.TIER_CURRENCY_MISMATCH, _(
            "The platform allows one currency per event; this tier uses another."
        )
    return skip


def _majority_currency(tiers: list[TicketTier]) -> str:
    if not tiers:
        return str(settings.DEFAULT_CURRENCY)
    counts = Counter(tier.currency for tier in tiers)
    top = max(counts.values())
    return next(tier.currency for tier in tiers if counts[tier.currency] == top)  # first tier wins ties


def map_event(
    event: Event,
    *,
    remote_paused: dict[UUID, bool],
    remote_tier_ids: dict[UUID, str],
    paused_by_import: t.Collection[UUID] = (),
) -> MappedEvent:
    """Build the neutral event and its mappable tiers; unmappable tiers become report entries."""
    tiers = list(
        event.ticket_tiers.prefetch_related("restricted_to_membership_tiers").order_by("display_order", "name")
    )
    # Vote only among tiers that are otherwise listable: counting tiers that will be skipped for
    # another reason can elect a currency none of the survivors use, rejecting every tier.
    # A tier without a known capacity votes when its class is on the platform, because that class stays there.
    listable = [
        tier
        for tier in tiers
        if (skip := _tier_skip_before_currency(tier, event)) is None
        or (skip[0] == IntegrationErrorCode.TIER_NO_CAPACITY and tier.id in remote_tier_ids)
    ]
    currency = _majority_currency(listable or tiers)
    report: list[SyncReportEntry] = []
    mapped: list[MappedTier] = []
    no_capacity: dict[UUID, bool] = {}
    for tier in tiers:
        hidden = tier_hidden(tier, remote_paused.get(tier.id, False), paused_by_import=tier.id in paused_by_import)
        skip = _tier_skip(tier, event, currency)
        if skip is not None:
            code, detail = skip
            if code == IntegrationErrorCode.TIER_NO_CAPACITY:
                no_capacity[tier.id] = hidden
            report.append(SyncReportEntry(scope="tier", tier_id=tier.id, tier_name=tier.name, code=code, detail=detail))
            continue
        # The Revel checkout limits the whole event to its effective capacity (0 = unlimited), so a tier
        # with its own quantity is not listed above it either (#2115).
        capacity = event.effective_capacity
        quantity = tier.total_quantity if tier.total_quantity is not None else capacity
        if capacity and quantity is not None:
            quantity = min(quantity, capacity)
        mapped.append(
            MappedTier(
                tier=tier,
                remote=RemoteTicketClass(
                    remote_id=remote_tier_ids.get(tier.id),
                    name=tier.name,
                    price=Decimal(tier.price),
                    currency=tier.currency,
                    is_free=tier.price == 0,
                    quantity_total=quantity,
                    sales_start=tier.sales_start_at,
                    sales_end=tier.sales_end_at,
                    hidden=hidden,
                    description=tier.description or "",
                ),
            )
        )
    if not event.cover_art:
        report.append(
            SyncReportEntry(
                scope="event", code=IntegrationErrorCode.IMAGE_MISSING, detail=_("The listing has no cover image yet.")
            )
        )
    remote = RemoteEvent(
        name=event.name,
        summary=summary_from_markdown(event.description),
        description_html=render_markdown(event.description),
        start=event.start,
        end=event.end,
        timezone=event_timezone(event),
        is_virtual=event.is_virtual,
        listed=event.visibility == Event.Visibility.PUBLIC,
        venue=_venue(event),
        currency=currency,
    )
    return MappedEvent(remote=remote, tiers=mapped, report=report, no_capacity=no_capacity, has_listable=bool(listable))


def nearest_city(latitude: float, longitude: float, *, max_km: int = 50) -> City | None:
    """Closest known city to a coordinate, for imports (spec §7.6)."""
    point = Point(longitude, latitude, srid=4326)
    return (
        City.objects.filter(location__dwithin=(point, D(km=max_km)))
        .annotate(distance=Distance("location", point))
        .order_by("distance")
        .first()
    )
