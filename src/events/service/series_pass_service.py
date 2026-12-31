"""Series pass service: quotes and visibility.

Purchase orchestration lives in ``series_pass_purchase``. The holder lifecycle, cancellation and admin writes
live in their own modules (#1642). The public names that this module had before the split are re-exported here,
so existing callers keep working. ``update_series_pass`` was never here: import it from ``series_pass_admin_service``.
"""

import dataclasses
import typing as t
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import RevelUser
from events.compliance import PaymentChannelCapability
from events.compliance.enforcement import series_pass_online_payment
from events.models import (
    Event,
    Organization,
    SeriesPass,
)
from events.service.event_manager import Reasons
from events.service.series_pass_admin_service import (
    TierLinkInput,
    add_tier_links,
    create_series_pass,
    delete_series_pass,
    lock_for_tier_links,
    remove_tier_link,
    validate_events_coverable,
)
from events.service.series_pass_cancellation_service import (
    cancel_held_pass,
    expire_held_passes_for_tickets,
    expire_stranded_held_passes,
)
from events.service.series_pass_holder_service import (
    backfill_missing_tickets,
    confirm_held_pass_payment,
    materialize_tickets,
    rebuild_attendee_visibility,
    remove_holder_from_waitlists,
)
from events.utils.membership_access import visible_memberships
from events.utils.tier_pricing import online_quote_floor

_ZERO = Decimal("0.00")

__all__ = [
    "SeriesPassQuote",
    "TierLinkInput",
    "add_tier_links",
    "backfill_missing_tickets",
    "cancel_held_pass",
    "confirm_held_pass_payment",
    "create_series_pass",
    "delete_series_pass",
    "expire_held_passes_for_tickets",
    "expire_stranded_held_passes",
    "get_quote",
    "lock_for_tier_links",
    "materialize_tickets",
    "pass_visible_to_user",
    "rebuild_attendee_visibility",
    "remove_holder_from_waitlists",
    "remove_tier_link",
    "validate_events_coverable",
    "visible_passes",
]


@dataclasses.dataclass(frozen=True)
class SeriesPassQuote:
    """Current pro-rata price and purchasability for a series pass."""

    price: Decimal
    passed_events: int
    remaining_events: int
    currency: str
    purchasable: bool
    reason: str | None
    online_payment: PaymentChannelCapability
    # The covered events counted as remaining: not started and not cancelled.
    upcoming_event_ids: frozenset[UUID]


def get_quote(
    series_pass: SeriesPass, now: datetime | None = None, *, check_event_status: bool = True
) -> SeriesPassQuote:
    """Current pro-rata price, purchasability and online-payment capability for a pass.

    Select ``event_series__organization__city`` on the pass to keep the compliance decision
    query-free (the covered events' venue countries come with the tier links).

    A pass is not purchasable while any upcoming covered event is not OPEN (``EventStatusGate``'s
    condition). The purchase passes ``check_event_status=False`` because it runs the real gate
    per event itself (richer payload, owners/staff exempt). Per-user gates are never part of the quote.

    A CANCELLED covered event (#1494) counts like a started one: it gives one pro-rata discount
    step (once, also when it is in the past), it is not remaining and it does not block the sale.
    Every other non-OPEN status of an upcoming covered event blocks.
    """
    now = now or timezone.now()
    links = series_pass.tier_links.select_related("event__venue__city", "event__city", "event__organization").defer(
        "event__checkboxes"
    )
    upcoming = [
        link.event for link in links if link.event.start >= now and link.event.status != Event.EventStatus.CANCELLED
    ]
    passed = len(links) - len(upcoming)
    remaining = len(upcoming)
    price = max(series_pass.price - passed * series_pass.pro_rata_discount, _ZERO).quantize(Decimal("0.01"))
    price = online_quote_floor(price, series_pass.payment_method)  # an ONLINE pass is never below the minimum (#1629)

    reason: str | None = None
    if not series_pass.is_active:
        reason = str(_("This pass is not on sale."))
    elif series_pass.sales_start_at and now < series_pass.sales_start_at:
        reason = str(_("Sales have not started yet."))
    elif series_pass.sales_end_at and now > series_pass.sales_end_at:
        reason = str(_("Sales have ended."))
    elif remaining < 2:
        reason = str(_("Not enough remaining events; buy a regular ticket instead."))
    elif series_pass.total_quantity is not None and series_pass.quantity_sold >= series_pass.total_quantity:
        reason = str(_("This pass is sold out."))
    elif check_event_status and any(event.status != Event.EventStatus.OPEN for event in upcoming):
        reason = str(_(Reasons.EVENT_IS_NOT_OPEN))

    return SeriesPassQuote(
        price=price,
        passed_events=passed,
        remaining_events=remaining,
        currency=series_pass.currency,
        purchasable=reason is None,
        reason=reason,
        # Same price and covered events the checkout gate is asked about (#1081).
        online_payment=series_pass_online_payment(
            series_pass.event_series.organization, series_pass.payment_method, price, upcoming
        ),
        upcoming_event_ids=frozenset(event.pk for event in upcoming),
    )


def pass_visible_to_user(series_pass: SeriesPass, user: RevelUser | AnonymousUser) -> bool:
    """Pass-level visibility, given the series it belongs to is already visible.

    v1 simplification: mirrors ``TicketTier``'s tier-visibility convention (PUBLIC/UNLISTED
    visible to everyone, MEMBERS_ONLY requires an active membership, STAFF_ONLY/PRIVATE are
    staff/owner-only) without the invitation-based branch — ``SeriesPass.clean()`` already
    rejects INVITED/INVITED_AND_MEMBERS, so no invitation-linked visibility exists to replicate.

    Args:
        series_pass: The pass to check (``event_series__organization`` should be
            select_related to avoid an extra query).
        user: The requesting user, possibly anonymous.

    Returns:
        Whether the pass is visible to the user.
    """
    org = series_pass.event_series.organization
    if not user.is_anonymous and (user.is_superuser or user.is_staff or org.is_owner_or_staff(user)):
        return True
    if series_pass.visibility in SeriesPass.Visibility.publicly_accessible():
        return True
    if series_pass.visibility == SeriesPass.Visibility.MEMBERS_ONLY and not user.is_anonymous:
        return visible_memberships().filter(user=user, organization=org).exists()
    return False


def visible_passes(
    passes: t.Iterable[SeriesPass], org: Organization, user: RevelUser | AnonymousUser
) -> list[SeriesPass]:
    """Filter a list of series passes (all belonging to ``org``) by visibility to ``user``.

    ``pass_visible_to_user`` re-derives the owner/staff and active-membership checks on
    every call; running it per pass over a list would cost up to two extra queries per
    pass. Here both checks are computed once for the whole list.

    Args:
        passes: The passes to filter. Must all belong to ``org``.
        org: The organization the passes belong to.
        user: The requesting user, possibly anonymous.

    Returns:
        The subset of ``passes`` visible to ``user``, in input order.
    """
    is_privileged = not user.is_anonymous and (user.is_superuser or user.is_staff or org.is_owner_or_staff(user))
    is_member = (
        not is_privileged
        and not user.is_anonymous
        and (visible_memberships().filter(user=user, organization=org).exists())
    )

    def _visible(series_pass: SeriesPass) -> bool:
        if is_privileged:
            return True
        if series_pass.visibility in SeriesPass.Visibility.publicly_accessible():
            return True
        return series_pass.visibility == SeriesPass.Visibility.MEMBERS_ONLY and is_member

    return [series_pass for series_pass in passes if _visible(series_pass)]
