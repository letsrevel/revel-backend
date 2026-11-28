"""Series pass service: gate, quotes, ticket materialization, and cancellation.

Purchase orchestration lives in ``series_pass_purchase``.
"""

import dataclasses
import functools
import typing as t
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import structlog
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import F, QuerySet
from django.db.models.deletion import ProtectedError, RestrictedError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.utils import on_commit_independent, update_db_instance
from events.compliance import PaymentChannelCapability
from events.compliance.enforcement import series_pass_online_payment
from events.exceptions import SeriesPassCoverageError, SeriesPassHasHoldersError
from events.models import (
    Event,
    EventSeries,
    EventWaitList,
    HeldSeriesPass,
    Organization,
    Payment,
    Refund,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketSaleSource,
    TicketTier,
)
from events.models.ticket import CancellationSource
from events.schema.series_pass import SeriesPassCreateSchema, SeriesPassUpdateSchema
from events.service import (
    day_membership_service,
    refund_service,
    series_pass_event_checks,
    ticket_number_service,
    ticket_service,
)
from events.service.event_manager import Reasons
from events.service.vat_service import distribute_amount_across_items
from events.tasks import build_attendee_visibility_flags, materialize_series_pass_holders
from events.utils.membership_access import visible_memberships
from notifications.signals.series_pass import send_series_pass_cancelled, send_series_pass_purchased

logger = structlog.get_logger(__name__)

_ZERO = Decimal("0.00")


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
    if series.recurrence_rule_id is not None:
        raise SeriesPassCoverageError(str(_("Series passes are not supported on recurring series.")))
    for event in events:
        if event.event_series_id != series.id:
            # Generic on purpose: ``events`` may be resolved globally, so a foreign event's name must not leak.
            raise SeriesPassCoverageError(str(_("Event does not belong to this series.")))
        if event.status != Event.EventStatus.OPEN:
            raise SeriesPassCoverageError(str(_("Event '%s' is not open.") % event.name))
        if not event.requires_ticket:
            raise SeriesPassCoverageError(str(_("Event '%s' does not require a ticket.") % event.name))
        if event.event_type != Event.EventType.PUBLIC:
            raise SeriesPassCoverageError(
                str(
                    _("Event '%s' is invitation-only or members-only and cannot be covered by a series pass.")
                    % event.name
                )
            )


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


def update_series_pass(series_pass: SeriesPass, payload: SeriesPassUpdateSchema) -> SeriesPass:
    """Update a series pass from the sent fields.

    Args:
        series_pass: The pass to update.
        payload: The update payload; only the fields that the client sent change.

    Returns:
        The updated pass.

    Raises:
        StripeNotConnectedError: If the update sets the payment method to ONLINE and the organization
            has no Stripe Connect.
        BillingInfoRequiredError: If the update sets ONLINE, platform fees apply and billing info is incomplete.
    """
    # An explicit null is left to full_clean (a 400 on the non-null field). A method that the pass already has is
    # not checked, so a legacy ONLINE pass stays editable when the form sends the unchanged method back.
    method = payload.model_dump(exclude_unset=True).get("payment_method")
    if method is not None and method != series_pass.payment_method:
        ticket_service.check_online_tier_prerequisites(
            series_pass.event_series.organization, TicketTier.PaymentMethod(method)
        )
    return update_db_instance(series_pass, payload)


def materialize_tickets(
    held_pass: HeldSeriesPass,
    links: t.Sequence[SeriesPassTierLink],
    status: Ticket.TicketStatus,
    price_paid: Decimal | None = None,
) -> list[Ticket]:
    """bulk_create one ticket per link, skipping events already ticketed for this pass.

    bulk_create bypasses post_save signals by design — per-ticket notifications must
    never fire for pass tickets (spec §Notifications).

    Args:
        held_pass: The HeldSeriesPass the tickets are materialized for.
        links: The tier links to materialize tickets for.
        status: The status to create the tickets with (ACTIVE for free, PENDING otherwise).
        price_paid: Recorded on every created ticket. Pass ``Decimal("0.00")`` when no
            money changes hands for this batch (free passes, extension/backfill grants).
            Leave ``None`` (the default) when the price isn't settled yet — an OFFLINE
            purchase fills it in per-ticket in ``confirm_held_pass_payment``, and an
            ONLINE purchase never sets it, since ``Payment.amount`` is authoritative.

    Returns:
        The created Ticket instances (excludes any skipped as already-ticketed).
    """
    existing_event_ids = set(
        Ticket.objects.filter(held_pass=held_pass)
        .exclude(status=Ticket.TicketStatus.CANCELLED)
        .values_list("event_id", flat=True)
    )
    holder = held_pass.user
    # An erased holder has only the snapshot on the pass (its username is a placeholder); new tickets carry it too.
    guest_name = held_pass.holder_name if holder.erased_at else holder.get_full_name() or holder.username
    tickets = [
        Ticket(
            event_id=link.event_id,
            tier_id=link.tier_id,
            user=held_pass.user,
            held_pass=held_pass,
            status=status,
            guest_name=guest_name,
            holder_email=held_pass.holder_email,
            refund_policy_snapshot=None,
            price_paid=price_paid,
            # The pass, not the request, is the source of truth (#922): backfills and
            # extensions never see a checkout payload.
            attribution=held_pass.attribution,
            sale_source=TicketSaleSource.SERIES_PASS,
        )
        for link in links
        if link.event_id not in existing_event_ids
    ]
    created = Ticket.objects.bulk_create(tickets)
    # Lock order: ... Ticket -> MembershipRecord -> TicketNumberSequence, so grant before numbering.
    day_membership_service.on_tickets_issued(created)  # bulk_create skips the day-membership grant (ACTIVE only)
    ticket_number_service.assign_ticket_numbers(created)  # ...and the post_save numbering
    # ...and the waitlist removal, with the timing of that receiver: ACTIVE always, PENDING only for offline payment.
    if status == Ticket.TicketStatus.ACTIVE or (
        status == Ticket.TicketStatus.PENDING
        and held_pass.series_pass.payment_method == TicketTier.PaymentMethod.OFFLINE
    ):
        remove_holder_from_waitlists(held_pass.user_id, [ticket.event_id for ticket in created])
    return created


def remove_holder_from_waitlists(user_id: UUID, event_ids: t.Sequence[UUID]) -> None:
    """After commit, remove a pass holder from the waitlists of the events that the pass gave a ticket for (#1311).

    ``bulk_create`` and ``bulk_update`` skip the ``post_save`` receiver that removes a ticket holder from the
    waitlist. Independent: a failure is logged and does not stop the other commit callbacks.
    """
    if not event_ids:
        return
    ids = sorted({str(event_id) for event_id in event_ids})

    def remove() -> None:
        deleted, _ = EventWaitList.objects.filter(user_id=user_id, event_id__in=ids).delete()
        if deleted:
            logger.info("series_pass_holder_removed_from_waitlist", user_id=str(user_id), event_ids=ids)

    on_commit_independent(remove, "series_pass_waitlist_removal_failed", user_id=str(user_id))


def rebuild_attendee_visibility(event_ids: t.Iterable[UUID | str]) -> None:
    """Dispatch the attendee count / visibility-flag rebuild once per distinct event, after commit.

    ``bulk_create`` / ``bulk_update`` skip ``post_save``, so series-pass code that grants
    ACTIVE tickets in bulk must trigger the rebuild itself.

    Independent: a failed enqueue is logged with its event id and does not fail the caller or the other
    events. The ``events.reconcile_attendee_counts`` sweep then finds the stale count and dispatches the
    rebuild again, because the bulk writes of these tickets stamp ``updated_at``.
    """
    for event_id in sorted({str(e) for e in event_ids}):
        on_commit_independent(
            functools.partial(build_attendee_visibility_flags.delay, event_id),
            "visibility_flags_dispatch_failed",
            event_id=event_id,
        )


def backfill_missing_tickets(held_pass: HeldSeriesPass) -> list[Ticket]:
    """Grant tickets for covered future events the pass missed while PENDING (CANCELLED events skipped).

    A pass extension (``materialize_series_pass_holders``) only processes ACTIVE
    holders, so a buyer mid-checkout misses any event linked to the pass between
    purchase and activation. Both activation paths (the ``checkout.session.completed``
    webhook and the offline ``confirm_held_pass_payment``) call this to catch up.

    Free of charge — the buyer's payment already covered the events linked when they
    purchased, so every granted ticket's ``price_paid`` is ``0.00``, never the mapped
    tier's price.

    Dispatches the attendee visibility rebuild (after commit) for the events it grants,
    since ``bulk_create`` skips ``post_save``.

    Must run inside a transaction (locks tier, then event rows). Capacity-checked per tier
    and per event: full tiers and full events are skipped and logged, and a holder who is now
    blacklisted for the organization (owners and staff excepted) gets nothing (logged), mirroring
    the extension task.

    Args:
        held_pass: The just-activated pass. Must have ``user`` available.

    Returns:
        The Tickets created (empty if the pass already covers every future event).
    """
    now = timezone.now()
    # A ticket of any status counts, as in the extension and the reconcile sweep: a cancelled pass ticket is never
    # issued again (#1565). An abandoned checkout does not reach here (its pass is cancelled, or its PENDING tickets
    # are deleted), and an event-cancellation ticket cannot meet an un-cancelled event (the un-cancel is refused
    # once the refund sweep started).
    ticketed_event_ids = set(Ticket.objects.filter(held_pass=held_pass).values_list("event_id", flat=True))
    missing_links = list(
        SeriesPassTierLink.objects.filter(series_pass_id=held_pass.series_pass_id, event__start__gte=now)
        .exclude(event__status=Event.EventStatus.CANCELLED)  # No ticket for a cancelled event (#1494).
        .exclude(event_id__in=ticketed_event_ids)
        .select_related("event")
    )
    if not missing_links:
        return []
    # The holder's current blacklist status, re-evaluated at grant time. Org-wide and lock-free, so
    # it runs before the contended tier locks. ponytail: one EligibilityService per call; no
    # cheaper blacklist-only entry point exists yet.
    if series_pass_event_checks.is_blocked_by_blacklist(held_pass.user, missing_links[0].event):
        logger.info("series_pass_backfill_skipped_blacklisted_holder", held_pass_id=str(held_pass.id))
        return []
    # Lock the mapped tiers in pk order (deadlock discipline, mirrors
    # SeriesPassPurchaseService.purchase and the extension task).
    locked = {
        tier.pk: tier
        for tier in TicketTier.objects.select_for_update()
        .filter(pk__in=[link.tier_id for link in missing_links])
        .order_by("pk")
    }
    grantable: list[SeriesPassTierLink] = []
    for link in missing_links:
        tier = locked.get(link.tier_id)
        if tier is None:
            # The covered event (and its tier) was deleted after the links query.
            logger.info(
                "series_pass_backfill_skipped_deleted_event",
                held_pass_id=str(held_pass.id),
                event_id=str(link.event_id),
            )
            continue
        if tier.total_quantity is not None and tier.quantity_sold >= tier.total_quantity:
            logger.info(
                "series_pass_backfill_skipped_full_tier",
                held_pass_id=str(held_pass.id),
                event_id=str(link.event_id),
                tier_id=str(link.tier_id),
            )
            continue
        grantable.append(link)
    # Event-level capacity (events locked after the tiers, pk-ordered), the same rule the purchase applies.
    locked_events = series_pass_event_checks.lock_events_and_find_full(
        [link.event for link in grantable], held_pass.user
    )
    # Cancelled or started after the links query: the row read under the event lock wins (#1496).
    locked_now = timezone.now()
    deleted = {link.event_id for link in grantable if link.event_id not in locked_events.status}
    gone = locked_events.cancelled | {eid for eid, start in locked_events.start.items() if start < locked_now} | deleted
    for link in grantable:
        if link.event_id in gone:
            logger.info(
                "series_pass_backfill_skipped_deleted_event"
                if link.event_id in deleted
                else "series_pass_backfill_skipped_cancelled_or_started_event",
                held_pass_id=str(held_pass.id),
                event_id=str(link.event_id),
            )
        elif link.event_id in locked_events.full:
            logger.info(
                "series_pass_backfill_skipped_full_event",
                held_pass_id=str(held_pass.id),
                event_id=str(link.event_id),
            )
    excluded = gone | locked_events.full
    grantable = [link for link in grantable if link.event_id not in excluded]
    # ponytail: a holder never answered a questionnaire attached to an event linked after purchase; tickets are
    # issued anyway. Upgrade path: gate extension tickets on the questionnaire, or notify holders to answer it.
    created = materialize_tickets(held_pass, grantable, Ticket.TicketStatus.ACTIVE, price_paid=_ZERO)
    if created:
        # One ticket per tier by construction (each covered event has its own tier link).
        TicketTier.objects.filter(pk__in=[ticket.tier_id for ticket in created]).update(
            quantity_sold=F("quantity_sold") + 1
        )
        rebuild_attendee_visibility(ticket.event_id for ticket in created)
    return created


def _claim_and_release_pending_pass(held_pass: HeldSeriesPass) -> bool:
    """Atomically claim one PENDING held pass to CANCELLED and floor-release its SeriesPass counter.

    Shared by ``expire_stranded_held_passes`` (session-keyed) and
    ``expire_held_passes_for_tickets`` (ticket-keyed). Atomic claim: overlapping
    expiry routes (beat sweep, ``payment_intent.canceled`` webhook, user
    ``cancel_pending_checkout``) can each snapshot the same PENDING pass — only the
    route that wins this conditional UPDATE may decrement the pass counter, or
    concurrent claims would double-release it.

    Returns:
        True if this call won the claim (and released the counter).
    """
    claimed = HeldSeriesPass.objects.filter(pk=held_pass.pk, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING).update(
        status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
    )
    if claimed != 1:
        return False
    SeriesPass.objects.filter(pk=held_pass.series_pass_id, quantity_sold__gt=0).update(
        quantity_sold=F("quantity_sold") - 1
    )
    logger.info(
        "series_pass_stranded_checkout_expired",
        held_pass_id=str(held_pass.id),
        series_pass_id=str(held_pass.series_pass_id),
        stripe_session_id=held_pass.stripe_session_id,
    )
    return True


def expire_stranded_held_passes(session_ids: t.Collection[str]) -> int:
    """Cancel PENDING held passes whose Stripe checkout session is dead.

    Shared by every online-payment expiry route that only has the Stripe session id
    to key off of — currently the ``payment_intent.canceled`` webhook — so an
    abandoned or expired pass checkout never strands the buyer: the pass flips to
    CANCELLED (freeing the conditional unique constraint for a re-purchase) and
    ``SeriesPass.quantity_sold`` is floor-decremented.

    Tier counters are intentionally NOT touched here — each expiry route already
    releases tier capacity per ticket.

    Args:
        session_ids: Stripe checkout session ids whose payments expired/died.

    Returns:
        The number of held passes cancelled.
    """
    ids = [sid for sid in session_ids if sid]
    if not ids:
        return 0
    stranded = list(
        HeldSeriesPass.objects.filter(stripe_session_id__in=ids, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING)
    )
    return sum(1 for held_pass in stranded if _claim_and_release_pending_pass(held_pass))


def expire_held_passes_for_tickets(ticket_ids: t.Collection[UUID]) -> int:
    """Cancel PENDING held passes reachable from the given (about-to-be-reclaimed) tickets.

    Session-id-agnostic reclaim for #632: a reserved-but-not-sessioned series pass
    has held_pass.stripe_session_id="" so expire_stranded_held_passes (session-keyed)
    can't find it. The tickets always link to the held pass (materialize_tickets),
    so we reclaim via them — works for sessioned AND un-sessioned reserves. Mirrors
    expire_stranded_held_passes' atomic-claim + SeriesPass.quantity_sold
    floor-decrement (both share ``_claim_and_release_pending_pass``).

    Tier counters are intentionally NOT touched here — each expiry route already
    releases tier capacity per ticket.

    Args:
        ticket_ids: Ids of tickets about to be reclaimed by an expiry route.

    Returns:
        The number of held passes cancelled.
    """
    if not ticket_ids:
        return 0
    stranded = list(
        HeldSeriesPass.objects.filter(
            tickets__id__in=ticket_ids, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING
        ).distinct()
    )
    return sum(1 for held_pass in stranded if _claim_and_release_pending_pass(held_pass))


def _expire_stripe_session(held_pass: HeldSeriesPass) -> None:
    """Best-effort expiry of the pass's pending Stripe Checkout session.

    Prevents a buyer completing payment on a session whose pass the organizer just
    cancelled. Already-expired/completed sessions raise ``InvalidRequestError`` —
    tolerated (logged): the pass is cancelled either way and the
    ``checkout.session.completed`` handler refuses to resurrect cancelled tickets.
    """
    import stripe
    from django.conf import settings

    expire_kwargs: dict[str, t.Any] = {}
    org_stripe_account = held_pass.series_pass.event_series.organization.stripe_account_id
    if org_stripe_account and org_stripe_account != settings.STRIPE_ACCOUNT:
        expire_kwargs["stripe_account"] = org_stripe_account
    try:
        stripe.checkout.Session.expire(held_pass.stripe_session_id, **expire_kwargs)
    except stripe.error.StripeError as exc:
        logger.warning(
            "series_pass_session_expire_failed",
            held_pass_id=str(held_pass.id),
            stripe_session_id=held_pass.stripe_session_id,
            error=str(exc),
        )


def _cancel_locked_tickets(tickets: list[Ticket], cancelled_by: RevelUser, reason: str, now: datetime) -> int:
    """Cancel already-locked pass tickets and release one unit of each tier (floored at zero)."""
    for ticket in tickets:
        ticket.status = Ticket.TicketStatus.CANCELLED
        ticket.cancelled_at = now
        ticket.cancelled_by = cancelled_by
        ticket.cancellation_source = CancellationSource.ORGANIZER
        ticket.cancellation_reason = reason
        ticket.save(
            update_fields=[
                "status",
                "cancelled_at",
                "cancelled_by",
                "cancellation_source",
                "cancellation_reason",
            ]
        )
        TicketTier.objects.filter(pk=ticket.tier_id, quantity_sold__gt=0).update(quantity_sold=F("quantity_sold") - 1)
    return len(tickets)


def _late_free_ticket_ids(late: QuerySet[Ticket], held_pass_pk: t.Any) -> list[t.Any]:
    """Return the ids of ``late`` tickets that have no Payment; log any that have one.

    Only free tickets are expected here: extension and activation backfill create no Payment.
    A ticket with a Payment is not expected. This call does not cancel or refund it; it logs it
    for a manual decision, because its Payment was not locked before the pass lock.
    """
    rows = list(late.values_list("pk", "payment"))
    for ticket_id, payment_id in rows:
        if payment_id is not None:
            logger.warning(
                "series_pass_cancel_skipped_late_paid_ticket", ticket_id=str(ticket_id), held_pass_id=str(held_pass_pk)
            )
    return [ticket_id for ticket_id, payment_id in rows if payment_id is None]


def cancel_held_pass(
    held_pass: HeldSeriesPass,
    cancelled_by: RevelUser,
    reason: str | None = None,
) -> HeldSeriesPass:
    """Organizer-initiated cancellation of an entire series pass.

    Cancels every future, non-checked-in ticket materialized from ``held_pass``;
    past-event and checked-in tickets are left untouched. "Future" is decided when the
    cancel starts for the tickets it already holds. Free tickets added while it waits on
    the pass lock are cancelled with the rest. A ticket with a Payment added in that window
    is not cancelled or refunded; it is logged (``series_pass_cancel_skipped_late_paid_ticket``)
    for a manual decision. Later steps re-check only the ticket status. Refunds any
    successfully-paid ticket (a pass paid online may be mapped to offline/free
    tiers — the Payment row, not the tier's payment method, is authoritative),
    decrements each cancelled ticket's tier ``quantity_sold`` and the pass's own
    ``quantity_sold``, then marks the pass itself CANCELLED. Cancelling an
    already-CANCELLED pass is an idempotent no-op.

    Per-ticket saves in the loop below never emit per-ticket TICKET_CANCELLED
    notifications (``notifications/signals/ticket.py`` gates on ``held_pass_id``);
    instead, a single SERIES_PASS_CANCELLED notification fires to the holder and
    org staff/owners once the cancellation actually commits, carrying the total
    refunded amount and cancelled-ticket count.

    For a PENDING pass with a live Stripe checkout session, the pending Payment
    rows are marked FAILED (so the payment-expiry sweep can't re-release the tier
    capacity this cancellation already freed) and the session is expired at
    Stripe before the SeriesPass, tier and ticket locks, so a late buyer payment
    can't slip through.

    Args:
        held_pass: The HeldSeriesPass to cancel.
        cancelled_by: The organizer/staff user performing the cancellation.
        reason: Optional free-text reason recorded on each cancelled ticket.

    Returns:
        The same HeldSeriesPass instance, now with status CANCELLED.

    Note:
        Mirrors ``cancel_ticket_by_user``'s trade-off: Stripe refunds run
        **inside** this transaction, so a Stripe failure rolls back every ticket/tier
        mutation too. Each refund goes through ``refund_service.issue_refund``, keyed by
        ``idempotency_key=f"refund:{payment.pk}:{sequence}:{amount}"``, so a retry cannot
        double-charge, and Stripe's ``charge.refunded`` webhook self-heals the financial
        state even without one.
    """
    if held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED:
        return held_pass

    now = timezone.now()
    refunded_total = _ZERO
    cancelled_count = 0

    held_pass_pk = held_pass.pk

    def _cancellable_tickets() -> QuerySet[Ticket]:
        return Ticket.objects.filter(held_pass_id=held_pass_pk, event__start__gt=now).exclude(
            status__in=[Ticket.TicketStatus.CANCELLED, Ticket.TicketStatus.CHECKED_IN]
        )

    with transaction.atomic():
        # Decide the candidate tickets before the Payment lock. ``event__start`` can change
        # meanwhile (no lock covers it), so later steps re-check only the status of these ids:
        # every ticket this call cancels had its Payment locked and considered for a refund.
        candidate_ids = list(_cancellable_tickets().values_list("pk", flat=True))

        # Lock order: Payment -> HeldSeriesPass -> SeriesPass -> TicketTier -> Ticket
        # (docs/engineering-notes.md). Across the Stripe refunds only the Payment rows (pk
        # order), their new Refund rows and the HeldSeriesPass row are locked. The SeriesPass,
        # tier and ticket rows are locked after the last Stripe call.
        payments = list(
            Payment.objects.select_for_update(of=("self",)).filter(ticket_id__in=candidate_ids).order_by("pk")
        )
        # Re-read under a row lock and re-check the status: the caller's instance is
        # unlocked, so a concurrent cancel (or expiry route) may have committed
        # CANCELLED after the fast-path check above — cancelling again would
        # double-decrement the pass counter and re-release tier capacity.
        held_pass = (
            HeldSeriesPass.objects.select_for_update(of=("self",))
            .select_related("series_pass__event_series__organization", "user")
            .get(pk=held_pass_pk)
        )
        if held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED:
            return held_pass
        # An extension or activation backfill may have committed tickets while we waited on the
        # HeldSeriesPass lock. Free ones need no refund, so they join the set; nothing can add more
        # while we hold the lock. Build the filter only now: ``pk__in`` copies the list when built.
        candidate_ids += _late_free_ticket_ids(_cancellable_tickets().exclude(pk__in=candidate_ids), held_pass_pk)
        # Lazy: each use below (values_list, select_related) runs a fresh query on these ids.
        still_cancellable = Ticket.objects.filter(pk__in=candidate_ids).exclude(
            status__in=[Ticket.TicketStatus.CANCELLED, Ticket.TicketStatus.CHECKED_IN]
        )
        was_pending = held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING
        if was_pending and held_pass.stripe_session_id:
            # Only Payment and HeldSeriesPass are locked here, so the Stripe call is allowed.
            # Expire before the SeriesPass/tier/ticket locks: the buyer must not pay a cancelled pass.
            _expire_stripe_session(held_pass)

        # Statuses can still change before the tier/ticket lock (check-in locks only the tier and the ticket).
        # lock_tier_then_ticket re-reads the set under the row locks, so only tickets that are still
        # cancellable get cancelled. A ticket checked in after its refund keeps its status and its
        # refund, and is logged.
        cancellable_ids = set(still_cancellable.values_list("pk", flat=True))
        refunded_ticket_ids: set[t.Any] = set()
        for payment in payments:
            if payment.ticket_id not in cancellable_ids:
                continue
            if payment.status == Payment.PaymentStatus.SUCCEEDED and payment.stripe_payment_intent_id:
                refund_row = refund_service.issue_refund(
                    payment,
                    amount=None,  # full remaining
                    initiated_by=cancelled_by,
                    reason="series_pass_cancelled",
                    source=Refund.Source.ORGANIZER_API,
                )
                refunded_total += refund_row.amount
                refunded_ticket_ids.add(payment.ticket_id)
            elif payment.status == Payment.PaymentStatus.PENDING:
                # Never-completed checkout: fail the payment so the expiry sweep
                # (which only processes PENDING payments) can't decrement this
                # ticket's tier a second time after we release it below.
                payment.status = Payment.PaymentStatus.FAILED
                payment.save(update_fields=["status"])

        held_pass.status = HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
        held_pass.save(update_fields=["status"])
        # SeriesPass (the UPDATE locks the row), then tier rows, then ticket rows (purchase's order).
        SeriesPass.objects.filter(pk=held_pass.series_pass_id, quantity_sold__gt=0).update(
            quantity_sold=F("quantity_sold") - 1
        )

        locked_tickets = ticket_service.lock_tier_then_ticket(still_cancellable.select_related("tier", "event"))
        locked_ids = {ticket.pk for ticket in locked_tickets}
        for ticket_id in refunded_ticket_ids - locked_ids:
            # Refunded at Stripe, but the ticket changed meanwhile (e.g. a check-in): leave it as it is.
            # The ``charge.refunded`` webhook records the refund.
            logger.warning("cancel_rolled_back_after_refund", ticket_id=str(ticket_id), held_pass_id=str(held_pass.pk))
        cancelled_count = _cancel_locked_tickets(locked_tickets, cancelled_by, reason or "", now)

    # Only reached when this call actually performed the cancellation (both early
    # returns above exit the function first), so a repeat cancel can't double-notify.
    transaction.on_commit(
        functools.partial(send_series_pass_cancelled, held_pass.pk, refunded_total, cancelled_count, reason or "")
    )

    return held_pass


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


@transaction.atomic
def confirm_held_pass_payment(held_pass: HeldSeriesPass) -> HeldSeriesPass:
    """Offline-payment confirmation: flip a PENDING held pass and its tickets to ACTIVE.

    Mirrors ``ticket_service.confirm_ticket_payment``'s offline-confirmation role, but
    for a whole series pass: every PENDING ticket materialized from ``held_pass`` (all of
    them, by construction — offline/free purchases never create a mix of statuses) is
    activated alongside the pass itself, then the purchase notification fires (offline
    passes must not notify until the organizer confirms payment).

    Each activated ticket's ``price_paid`` is set to its share of ``held_pass.price_paid``
    (via ``distribute_amount_across_items``), so per-ticket admin views and tax-facing
    revenue reports reflect what the buyer actually paid rather than the mapped tier's
    full price.

    Args:
        held_pass: The held pass to confirm. Must have ``series_pass`` selected.

    Returns:
        The same HeldSeriesPass instance, now ACTIVE.

    Raises:
        HttpError 400: If the pass isn't paid OFFLINE, or the held pass isn't PENDING.
    """
    if held_pass.series_pass.payment_method != TicketTier.PaymentMethod.OFFLINE:
        raise HttpError(400, str(_("This series pass is not paid offline.")))

    # Re-read under a row lock and re-check PENDING: the caller's instance is
    # unlocked, so two concurrent confirms (or a confirm/cancel interleave) could
    # both pass an unlocked check and double-send the purchase notification.
    held_pass = (
        HeldSeriesPass.objects.select_for_update(of=("self",))
        .select_related("series_pass", "user")
        .get(pk=held_pass.pk)
    )
    if held_pass.status != HeldSeriesPass.HeldSeriesPassStatus.PENDING:
        raise HttpError(400, str(_("This held pass is not pending.")))

    held_pass.status = HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    held_pass.save(update_fields=["status"])

    # Catch up on events linked to the pass while it sat PENDING (the extension
    # task only materializes for ACTIVE holders). Before the activation below: the
    # backfill locks TicketTier rows, and the canonical lock order is parent row ->
    # TicketTier (pk) -> Ticket -> TicketNumberSequence (docs/engineering-notes.md).
    # It skips events this pass already has (PENDING) tickets for.
    backfill_missing_tickets(held_pass)

    # .update() can't assign a different price_paid per row, so pull the PENDING
    # tickets and set each one's share individually. Ordered by event start (then pk)
    # so the distribution — and which ticket absorbs any rounding remainder — is
    # deterministic regardless of query/insertion order.
    pending_tickets: list[Ticket] = list(
        Ticket.objects.filter(held_pass=held_pass, status=Ticket.TicketStatus.PENDING)
        .select_related("user", "event", "tier")
        .order_by("event__start", "pk")
    )
    if pending_tickets:
        shares = distribute_amount_across_items(held_pass.price_paid, len(pending_tickets))
        now = timezone.now()
        for ticket, share in zip(pending_tickets, shares, strict=True):
            ticket.status = Ticket.TicketStatus.ACTIVE
            ticket.price_paid = share
            ticket.updated_at = now
        # updated_at by hand: bulk_update skips auto_now, and the reconcile sweep finds a lost rebuild by it.
        Ticket.objects.bulk_update(pending_tickets, ["status", "price_paid", "updated_at"])
        day_membership_service.on_tickets_issued(pending_tickets, old_status=Ticket.TicketStatus.PENDING)
        ticket_number_service.assign_ticket_numbers(pending_tickets)
        # The receiver removes on every save to ACTIVE; bulk_update skips it (#1311).
        remove_holder_from_waitlists(held_pass.user_id, [ticket.event_id for ticket in pending_tickets])

    # bulk_update skips post_save, so the attendee count and visibility flags are rebuilt
    # explicitly, once per activated event, after commit. Backfilled events dispatch their own
    # rebuild; backfill skips events the pass already has tickets for, so the sets are disjoint.
    rebuild_attendee_visibility(ticket.event_id for ticket in pending_tickets)
    transaction.on_commit(lambda: send_series_pass_purchased(held_pass.id))
    return held_pass
