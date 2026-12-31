"""Series pass holder lifecycle: ticket materialization, backfill, visibility rebuild, offline confirmation."""

import functools
import typing as t
from decimal import Decimal
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from common.utils import on_commit_independent
from events.models import (
    CheckboxAcceptance,
    EventWaitList,
    HeldSeriesPass,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketSaleSource,
    TicketTier,
)
from events.service import (
    checkbox_service,
    day_membership_service,
    reservation_release,
    series_pass_event_checks,
    ticket_number_service,
)
from events.service.vat_service import distribute_amount_across_items
from events.tasks import build_attendee_visibility_flags
from notifications.signals.series_pass import send_series_pass_purchased
from webhooks.service import org_events

logger = structlog.get_logger(__name__)

_ZERO = Decimal("0.00")


def materialize_tickets(
    held_pass: HeldSeriesPass,
    links: t.Sequence[SeriesPassTierLink],
    status: Ticket.TicketStatus,
    price_paid: Decimal | None = None,
    checkbox_acceptance: CheckboxAcceptance | None = None,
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
        checkbox_acceptance: The buyer's answers of the purchase (#2071). A ticket points at them only when
            they say something about its event or tier. Leave ``None`` for tickets issued later.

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
            # Before bulk_create: the day-membership grant copies the answers to the member register.
            checkbox_acceptance=checkbox_acceptance
            if checkbox_acceptance
            and checkbox_service.answers_for_ticket(checkbox_acceptance.answers, link.event_id, link.tier_id)
            else None,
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


def _missing_links(held_pass: HeldSeriesPass) -> list[SeriesPassTierLink]:
    """The links of future events that the pass has no ticket for, whatever the status of the event."""
    # A ticket of any status counts, as in the extension and the reconcile sweep: a cancelled pass ticket is never
    # issued again (#1565). An abandoned checkout does not reach here (its pass is cancelled, or its PENDING tickets
    # are deleted), and an event-cancellation ticket can meet an un-cancelled event only when it was an unpaid
    # reservation: it was released, its share is off the pass price (or refunded), and it does not come back.
    ticketed_event_ids = set(Ticket.objects.filter(held_pass=held_pass).values_list("event_id", flat=True))
    return list(
        SeriesPassTierLink.objects.filter(series_pass_id=held_pass.series_pass_id, event__start__gte=timezone.now())
        .exclude(event_id__in=ticketed_event_ids)
        .select_related("event")
        .defer("event__checkboxes")
    )


def lock_before_activation(held_passes: t.Collection[HeldSeriesPass], ticket_ids: t.Collection[UUID]) -> None:
    """Take every tier and event lock of an activation before its first ticket number (#2072).

    The backfill numbers its tickets, and the tickets that are already there come after it. So the locks of both are
    taken here, once: ``SeriesPass`` (then no link can be added), tiers, events. DRAFT events are included: one can
    be published before the backfill reads it. Call it before :func:`backfill_missing_tickets`, with the
    ``HeldSeriesPass`` rows locked.

    Args:
        held_passes: The passes that the caller activates. Empty for a payment without a pass.
        ticket_ids: The PENDING tickets that the caller issues.
    """
    links: list[SeriesPassTierLink] = []
    if held_passes:
        passes = SeriesPass.objects.select_for_update(no_key=True, of=("self",))
        passes = passes.filter(pk__in={held.series_pass_id for held in held_passes})
        list(passes.order_by("pk").values_list("pk", flat=True))
        links = [link for held in held_passes for link in _missing_links(held)]
    ticket_number_service.lock_parents_before_issue(ticket_ids, links)


def backfill_missing_tickets(held_pass: HeldSeriesPass) -> list[Ticket]:
    """Grant tickets for covered future events the pass missed while PENDING (CANCELLED and DRAFT events skipped).

    A pass extension (``materialize_series_pass_holders``) only processes ACTIVE
    holders, so a buyer mid-checkout misses any event linked to the pass between
    purchase and activation. Both activation paths (the ``checkout.session.completed``
    webhook and the offline ``confirm_held_pass_payment``) call this to catch up.

    Free of charge — the buyer's payment already covered the events linked when they
    purchased, so every granted ticket's ``price_paid`` is ``0.00``, never the mapped
    tier's price.

    Dispatches the attendee visibility rebuild (after commit) for the events it grants,
    since ``bulk_create`` skips ``post_save``.

    Must run inside a transaction, after :func:`lock_before_activation`: it locks tier, then event rows, and numbers
    its tickets. Capacity-checked per tier
    and per event: full tiers and full events are skipped and logged. A holder who is
    blacklisted for the organization, or who holds a members-only pass and is not an ACTIVE member,
    gets nothing (logged; owners and staff excepted), mirroring the extension task.

    Args:
        held_pass: The just-activated pass. Must have ``user`` available.

    Returns:
        The Tickets created (empty if the pass already covers every future event).
    """
    missing_links = [
        link
        for link in _missing_links(held_pass)
        if link.event.status not in series_pass_event_checks.NO_HOLDER_TICKET_STATUSES  # #1494, #1645
    ]
    if not missing_links:
        return []
    if refusal := series_pass_event_checks.refuses_new_tickets(held_pass, [link.event for link in missing_links]):
        logger.info(f"series_pass_backfill_skipped_{refusal}_holder", held_pass_id=str(held_pass.id))
        return []
    # Lock the mapped tiers in pk order (deadlock discipline, mirrors
    # SeriesPassPurchaseService.purchase and the extension task).
    locked = {
        tier.pk: tier
        for tier in TicketTier.objects.select_for_update()
        .defer("checkboxes")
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
    # Cancelled, in draft or started after the links query: the row read under the event lock wins (#1496, #1645).
    locked_now = timezone.now()
    deleted = {link.event_id for link in grantable if link.event_id not in locked_events.status}
    gone = locked_events.no_holder_ticket(locked_now) | deleted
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
    full price. A ticket whose event is cancelled is released first, and its share comes off the price.

    Args:
        held_pass: The held pass to confirm. Must have ``series_pass`` selected.

    Returns:
        The same HeldSeriesPass instance, now ACTIVE.

    Raises:
        HttpError 400: If the pass isn't paid OFFLINE, or the held pass isn't PENDING, or all its events are cancelled.
    """
    if held_pass.series_pass.payment_method != TicketTier.PaymentMethod.OFFLINE:
        raise HttpError(400, str(_("This series pass is not paid offline.")))

    # Re-read under a row lock and re-check PENDING: the caller's instance is
    # unlocked, so two concurrent confirms (or a confirm/cancel interleave) could
    # both pass an unlocked check and double-send the purchase notification.
    held_pass = get_object_or_404(
        HeldSeriesPass.objects.select_for_update(of=("self",)).select_related("series_pass", "user"),
        pk=held_pass.pk,
    )
    if held_pass.status != HeldSeriesPass.HeldSeriesPassStatus.PENDING:
        raise HttpError(400, str(_("This held pass is not pending.")))

    # An event can be cancelled while its release job has not run yet: only the tickets that stay are confirmed.
    reservation_release.release_cancelled_events_of_pass(held_pass)
    held_pass.refresh_from_db(fields=["status", "price_paid"])
    if held_pass.status != HeldSeriesPass.HeldSeriesPassStatus.PENDING:
        raise HttpError(400, str(_("This held pass is not pending.")))

    held_pass.status = HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    held_pass.save(update_fields=["status"])

    # Catch up on events linked to the pass while it sat PENDING (the extension
    # task only materializes for ACTIVE holders). Before the activation below: the
    # backfill locks TicketTier rows, and the canonical lock order is parent row ->
    # TicketTier (pk) -> Ticket -> TicketNumberSequence (docs/engineering-notes.md).
    # It skips events this pass already has (PENDING) tickets for.
    pending = Ticket.objects.filter(held_pass=held_pass, status=Ticket.TicketStatus.PENDING)
    lock_before_activation([held_pass], set(pending.values_list("pk", flat=True)))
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
    org_events.emit_series_pass_sold(held_pass)
    return held_pass
