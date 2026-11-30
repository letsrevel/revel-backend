"""Series pass service: gate and quotes.

Purchase orchestration lives in ``series_pass_purchase``. The holder lifecycle, cancellation and admin writes
live in their own modules (#1642) and are re-exported here, so callers keep using ``series_pass_service``.
"""

import dataclasses
import typing as t
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models.deletion import ProtectedError, RestrictedError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import RevelUser
from events.compliance import PaymentChannelCapability
from events.compliance.enforcement import series_pass_online_payment
from events.exceptions import SeriesPassCoverageError, SeriesPassHasHoldersError
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    Organization,
    SeriesPass,
    SeriesPassTierLink,
    TicketTier,
)
from events.schema.series_pass import SeriesPassCreateSchema
from events.service import (
    ticket_service,
)
from events.service.event_manager import Reasons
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
from events.tasks import materialize_series_pass_holders
from events.utils.membership_access import visible_memberships
from events.utils.series_pass_coverage import event_coverage_error, series_coverage_error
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
    links = series_pass.tier_links.select_related("event__venue__city", "event__city", "event__organization")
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


class TierLinkInput(t.TypedDict):
    """One (event, tier) pair to link to a SeriesPass."""

    event_id: UUID
    tier_id: UUID


def validate_events_coverable(series: EventSeries, events: t.Sequence[Event]) -> None:
    """Enforce the enable-time coverage gate for a series pass.

    Every event covered by a series pass must be "simple": it must belong to
    the given series (which must itself be non-recurring), be OPEN, require a
    ticket, and be PUBLIC (neither invitation-only nor members-only). Admission
    questionnaires do not block coverage: pass *purchase* requires them instead
    (``series_pass_questionnaires.check_series_questionnaires``).

    Args:
        series: The EventSeries the pass belongs to.
        events: The events the pass is meant to cover.

    Raises:
        SeriesPassCoverageError: If the series is recurring, or any event
            fails the coverage gate.
    """
    if error := series_coverage_error(series):
        raise SeriesPassCoverageError(error)
    for event in events:
        if error := event_coverage_error(series, event):
            raise SeriesPassCoverageError(error)


def lock_for_tier_links(
    series_pass_ids: t.Collection[UUID], tier_ids: t.Collection[UUID], event_ids: t.Collection[UUID]
) -> list[Event]:
    """Lock the rows that a new tier link depends on, in the global lock order (#1618).

    SeriesPass, then TicketTier, then Event, each in pk order (``docs/engineering-notes.md``, "Lock order"), all
    ``FOR NO KEY UPDATE``. The coverage checks of a rule change lock the same row (``events.utils.coverage_lock``),
    so a link and a change that would break the rule cannot both pass: the second one waits and then reads the
    committed state of the first.

    Returns:
        The locked events, read after the lock.
    """
    for model, ids in ((SeriesPass, series_pass_ids), (TicketTier, tier_ids)):
        list(
            model.objects.select_for_update(no_key=True, of=("self",))
            .filter(pk__in=ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    return list(Event.objects.select_for_update(no_key=True, of=("self",)).filter(pk__in=event_ids).order_by("pk"))


@transaction.atomic
def add_tier_links(
    series_pass: SeriesPass, links: list[TierLinkInput], materialize: bool = True
) -> list[SeriesPassTierLink]:
    """Create and full-clean tier links for a series pass, after the coverage gate.

    Idempotent per (event, tier): re-sending a pair that's already linked with the
    SAME tier is a silent no-op (so re-PUTting an event's ``series_pass_links``, or
    re-POSTing the same extend payload, doesn't 400 the whole request on a unique-
    constraint violation). Re-covering an already-linked event with a DIFFERENT tier
    is rejected instead of silently repointing coverage, which could strand tickets
    already materialized under the old tier.

    Args:
        series_pass: The SeriesPass to attach links to.
        links: Event/tier id pairs to link.
        materialize: When True (default) and links were created, dispatch
            Task 10's Celery materialization so existing ACTIVE holders are
            granted free tickets for the newly-covered events. Pass False for
            the initial-creation path (``create_series_pass``), where there
            are no holders yet.

    Returns:
        The newly-created ``SeriesPassTierLink`` instances, in input order.
        Excludes any input pair that was already linked with the same tier
        (idempotent no-op).

    Raises:
        SeriesPassCoverageError: If any requested event id doesn't exist, any
            covered event fails the coverage gate, or an already-covered event
            is re-linked to a different tier.
        django.core.exceptions.ValidationError: If a link fails model-level
            validation (tier/event/series/currency/seat-mode mismatch).
    """
    requested_event_ids = {link["event_id"] for link in links}
    events = lock_for_tier_links([series_pass.pk], {link["tier_id"] for link in links}, requested_event_ids)
    series_pass.refresh_from_db(fields=["purchasable_by", "currency"])  # the link checks read them as committed
    if len(events) != len(requested_event_ids):
        raise SeriesPassCoverageError(str(_("One or more events do not exist.")))
    validate_events_coverable(series_pass.event_series, events)

    events_by_id = {event.id: event for event in events}
    existing_tier_by_event_id = dict(
        series_pass.tier_links.filter(event_id__in=requested_event_ids).values_list("event_id", "tier_id")
    )

    created: list[SeriesPassTierLink] = []
    for link in links:
        existing_tier_id = existing_tier_by_event_id.get(link["event_id"])
        if existing_tier_id is not None:
            if existing_tier_id != link["tier_id"]:
                raise SeriesPassCoverageError(
                    str(
                        _("Event '%s' is already covered by this pass via a different tier.")
                        % events_by_id[link["event_id"]].name
                    )
                )
            continue  # Same (event, tier) already linked — idempotent no-op.
        tier_link = SeriesPassTierLink(series_pass=series_pass, event_id=link["event_id"], tier_id=link["tier_id"])
        tier_link.save()  # TimeStampedModel.save() already full_cleans.
        created.append(tier_link)
    if materialize and created:
        event_ids = [str(link.event_id) for link in created]
        # robust=True: a failed enqueue does not fail the request; reconcile_series_pass_tickets issues the tickets.
        transaction.on_commit(_holder_materialization(str(series_pass.id), event_ids), robust=True)
    return created


def _holder_materialization(series_pass_id: str, event_ids: list[str]) -> t.Callable[[], None]:
    # A named closure, not a partial or a lambda: a robust on_commit logs failures via ``__qualname__``.
    def dispatch_holder_materialization() -> None:
        materialize_series_pass_holders.delay(series_pass_id, event_ids)

    return dispatch_holder_materialization


def create_series_pass(series: EventSeries, payload: SeriesPassCreateSchema) -> SeriesPass:
    """Create a SeriesPass and its tier links in a single transaction.

    Args:
        series: The EventSeries the pass belongs to.
        payload: The admin-supplied create payload; its ``tier_links`` are converted
            to ``TierLinkInput`` pairs via ``tier_links_as_inputs``.

    Returns:
        The created SeriesPass with its tier links attached.

    Raises:
        SeriesPassCoverageError: If the series is recurring or a covered
            event fails the coverage gate.
        django.core.exceptions.ValidationError: If the pass or a tier link
            fails model validation.
        StripeNotConnectedError: If the pass is ONLINE and the organization has no Stripe Connect.
        BillingInfoRequiredError: If the pass is ONLINE, platform fees apply and billing info is incomplete.
    """
    ticket_service.check_online_tier_prerequisites(series.organization, payload.payment_method)
    with transaction.atomic():
        series_pass = SeriesPass(event_series=series, **payload.model_dump(exclude={"tier_links"}))
        series_pass.save()  # TimeStampedModel.save() already full_cleans.
        # materialize=False: no holders can exist yet for a pass that is only just being created.
        add_tier_links(series_pass, payload.tier_links_as_inputs, materialize=False)
    return series_pass


def delete_series_pass(series_pass: SeriesPass) -> None:
    """Permanently delete a SeriesPass, provided no non-cancelled holder exists.

    ``HeldSeriesPass.series_pass`` is ``on_delete=PROTECT`` by design, to preserve the
    purchase/attendance audit trail — so even a pass whose only holders are CANCELLED
    can still be undeletable (e.g. a cancelled holder can keep past-event/checked-in
    tickets, which ``cancel_held_pass`` deliberately leaves untouched). Rather than
    force-purging that history, a lingering ``ProtectedError`` is surfaced as the same
    409 the explicit non-cancelled check raises. ``Ticket.held_pass`` is
    ``on_delete=RESTRICT`` instead (not PROTECT), so it can raise the sibling
    ``RestrictedError`` here too — see the field's comment in ``events/models/ticket.py``.

    Args:
        series_pass: The SeriesPass to delete.

    Raises:
        SeriesPassHasHoldersError: If any non-cancelled held pass exists, or deleting
            would violate a protected/restricted FK from historical holder/ticket records.
    """
    if series_pass.held_passes.exclude(status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED).exists():
        raise SeriesPassHasHoldersError(str(_("Cannot delete a series pass with active or pending holders.")))
    try:
        series_pass.delete()
    except (ProtectedError, RestrictedError) as exc:
        raise SeriesPassHasHoldersError(str(_("Cannot delete a series pass with historical holder records."))) from exc


def remove_tier_link(series_pass: SeriesPass, tier_link: SeriesPassTierLink) -> None:
    """Remove a covered event from a SeriesPass, provided no non-cancelled holder exists.

    Removing coverage from a pass already sold to someone would orphan their
    materialized ticket for that event, so it's blocked in v1.

    Args:
        series_pass: The SeriesPass the link belongs to.
        tier_link: The SeriesPassTierLink to remove.

    Raises:
        SeriesPassHasHoldersError: If any held pass (other than CANCELLED) exists.
    """
    if series_pass.held_passes.exclude(status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED).exists():
        raise SeriesPassHasHoldersError(
            str(_("Cannot remove coverage from a series pass with active or pending holders."))
        )
    tier_link.delete()
