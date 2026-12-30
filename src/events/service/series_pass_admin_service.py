"""Series pass admin writes: coverage checks and locks (#1618), create, update, tier links, delete.

The coverage locks (#1618) also apply to ``update_series_pass`` when an update changes ``purchasable_by`` or
``currency``: ``SeriesPass.clean``, run by ``full_clean`` on save, takes them.
"""

import typing as t
from uuid import UUID

from django.db import transaction
from django.db.models.deletion import ProtectedError, RestrictedError
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _

from common.utils import update_db_instance
from events.exceptions import SeriesPassCoverageError, SeriesPassHasHoldersError
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    SeriesPass,
    SeriesPassTierLink,
    TicketTier,
)
from events.schema.series_pass import SeriesPassCreateSchema, SeriesPassUpdateSchema
from events.service import (
    ticket_service,
)
from events.tasks import materialize_series_pass_holders
from events.utils.series_pass_coverage import event_coverage_error, series_coverage_error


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
        Excludes any input pair that was already linked with the same tier,
        before the call or earlier in ``links`` (idempotent no-op).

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
        existing_tier_by_event_id[tier_link.event_id] = tier_link.tier_id  # a repeat in the same request is a no-op too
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


@transaction.atomic
def remove_tier_link(series_pass: SeriesPass, tier_link: SeriesPassTierLink) -> None:
    """Remove a covered event from a SeriesPass, provided no non-cancelled holder exists.

    Removing coverage from a pass already sold to someone would orphan their
    materialized ticket for that event, so it's blocked in v1. The pass row is locked before the holder
    check: a purchase in flight commits first, and then its holder refuses the removal (#2071).

    Args:
        series_pass: The SeriesPass the link belongs to.
        tier_link: The SeriesPassTierLink to remove.

    Raises:
        SeriesPassHasHoldersError: If any held pass (other than CANCELLED) exists.
    """
    lock_for_tier_links([series_pass.pk], (), ())
    if series_pass.held_passes.exclude(status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED).exists():
        raise SeriesPassHasHoldersError(
            str(_("Cannot remove coverage from a series pass with active or pending holders."))
        )
    tier_link.delete()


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
    # Read the method from the row locked here, so a stale instance cannot skip the check (#1643).
    method = payload.model_dump(exclude_unset=True).get("payment_method")
    with transaction.atomic():
        locked = SeriesPass.objects.select_related("event_series__organization").select_for_update(of=("self",))
        locked_pass = get_object_or_404(locked, pk=series_pass.pk)
        if method is not None and method != locked_pass.payment_method:
            ticket_service.check_online_tier_prerequisites(
                locked_pass.event_series.organization, TicketTier.PaymentMethod(method)
            )
        # update_db_instance locks the same row again, which does nothing inside this transaction.
        return update_db_instance(locked_pass, payload)
