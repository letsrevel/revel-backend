"""Event update service.

Owns the side-effecting workflows for creating and editing an event:

- ``create_event``: creates the event, then links any inline
  ``series_pass_links`` (see ``update_event``'s note on the same field).
- ``update_event``: applies an ``EventEditSchema`` payload, marks series
  occurrences as ``is_modified`` when a real field change occurs, and
  triggers waitlist side effects on capacity / waitlist-open transitions.
- ``update_status``: applies a status transition and dispatches the
  matching waitlist side effects (end pending offers on CANCELLED,
  re-process the waitlist when the event becomes OPEN).
- ``update_slug``: enforces per-organization slug uniqueness and persists
  the new slug.
- ``upload_event_image`` / ``delete_event_image``: change the logo or cover art under the event lock.
- ``update_event_schedule``: replaces the event's display-only schedule
  (full-array replace of the relative-offset session list).

The controller layer (``events/controllers/event_admin/core.py``) must not
read/diff/dispatch around these flows directly; it should call into this
module so all the side effects stay in one place.
"""

import typing as t
from uuid import UUID

from django.core.files import File
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import RevelUser
from common.concurrency import check_if_match
from common.service.upload_service import safe_save_uploaded_file
from common.thumbnails.service import delete_image_with_derivatives
from common.utils import update_db_instance
from events import models
from events.exceptions import EventRefundsStartedError
from events.schema import EventCreateSchema, EventEditSchema, SeriesPassLinkInputSchema
from events.service import (
    day_member_cancellation,
    day_membership_service,
    event_series_service,
    org_visibility,
    series_pass_service,
    venue_service,
)
from events.service.discount_code_service import codes_scoped_to, deactivate_codes_orphaned_by_delete
from events.service.held_pass_dates import store_ends_of_removed_tickets_after_commit
from events.service.pending_checkout import lock_for_cascade_delete
from events.service.reservation_release import queue_release_of_unpaid_reservations
from events.service.sold_ticket_guard import (
    EVENT_HAS_RSVPS_MESSAGE,
    EVENT_HAS_TICKETS_MESSAGE,
    refuse_delete_with_rsvps,
    refuse_delete_with_sold_tickets,
)
from events.service.waitlist_service import end_all_pending_offers, enqueue_waitlist_processing
from events.suppression import suppress_event_notifications_to
from events.tasks import materialize_series_pass_holders
from events.utils.schedule import EventScheduleSession
from events.utils.visibility_settings import build_visibility_settings_update, validate_visibility_settings


class SlugAlreadyExistsError(Exception):
    """Raised when an event slug update collides with an existing event in the same org."""

    def __init__(self, slug: str) -> None:
        """Initialise the error with the slug that collided."""
        super().__init__(f"Event slug '{slug}' already exists in this organization.")
        self.slug = slug


def _link_series_passes(event: models.Event, links: list[SeriesPassLinkInputSchema] | None) -> None:
    """Create a ``SeriesPassTierLink`` for each requested (series pass, tier) pair.

    Each entry covers ``event`` via ``tier_id``, using one ``add_tier_links`` call per
    pass so the coverage gate and materialization dispatch stay scoped per pass. The
    ``event_series`` filter on the ``SeriesPass`` lookup 404s a pass from the wrong
    series (or any pass at all, when ``event`` has no series) before the coverage gate
    or model validation ever runs.

    Args:
        event: The event the links attach to (already persisted, with its final
            ``event_series``).
        links: The requested links, or ``None``/empty when the client omitted the field.

    Raises:
        django.http.Http404: If a ``series_pass_id`` doesn't resolve to a ``SeriesPass``
            on ``event.event_series``.
        events.exceptions.SeriesPassCoverageError: If ``event`` fails the coverage gate.
        django.core.exceptions.ValidationError: If ``tier_id`` fails model validation.
    """
    if not links:
        return
    for link in links:
        # Filter by ``event_series_id`` (not the ``event_series`` FK descriptor): the
        # latter can serve a stale cached object after ``update_db_instance`` changes
        # ``event_series_id`` via a plain ``setattr``, which doesn't invalidate Django's
        # forward-FK cache.
        series_pass = get_object_or_404(
            models.SeriesPass, pk=link.series_pass_id, event_series_id=event.event_series_id
        )
        series_pass_service.add_tier_links(series_pass, [{"event_id": event.id, "tier_id": link.tier_id}])


def _field_changed(field: str, before: t.Any, after: t.Any) -> bool:
    """Whether an edited field's value actually differs, for the occurrence diff.

    A plain ``!=`` is right for the scalar types ``EventEditSchema`` exposes, but
    wrong for ``visibility_settings``: it is a JSON blob whose empty form and its
    explicitly-spelled-out all-defaults form mean the same thing. Comparing the
    raw dicts would report ``{}`` → ``{"show_capacity": true}`` as a change and
    flip ``is_modified=True``, permanently detaching the occurrence from template
    propagation over an edit that changed nothing. Frontends that round-trip the
    whole settings object on every save would trip this on the first edit.

    Args:
        field: The field name being compared.
        before: The pre-update value.
        after: The post-update value.

    Returns:
        True when the values differ in meaning, not merely in representation.
    """
    if field == "visibility_settings":
        return validate_visibility_settings(before) != validate_visibility_settings(after)
    return bool(before != after)


@transaction.atomic
def create_event(
    organization: models.Organization,
    payload: EventCreateSchema,
    *,
    created_by: RevelUser | None = None,
    can_change_org: bool = False,
) -> models.Event:
    """Create an event and link any inline ``series_pass_links``.

    Args:
        organization: The organization the event belongs to.
        payload: The validated create payload.
        created_by: The user creating the event. An event created OPEN sends them no "New Event" (#1769).
        can_change_org: Whether the requester may edit the org settings, so ``payload.org_visibility`` applies (#1882).

    Returns:
        The newly created ``Event``.
    """
    create_kwargs = payload.model_dump(exclude={"series_pass_links", "org_visibility"})
    # A plain dump keeps datetimes as ``datetime`` objects, which
    # ``Event.objects.create`` needs — but it also leaves any enum member
    # inside ``visibility_settings`` (e.g. ``address_visibility``) un-stringified.
    # Overwrite just that key with a json-mode dump so the in-memory instance
    # never holds a ``ResourceVisibility`` member, mirroring the edit path's
    # ``build_visibility_settings_update``.
    create_kwargs["visibility_settings"] = payload.visibility_settings.model_dump(mode="json")
    if payload.series_pass_links:
        # The pass and tier locks of the links come before the venue lock below (lock order, #1618).
        series_pass_service.lock_for_tier_links(
            {link.series_pass_id for link in payload.series_pass_links},
            {link.tier_id for link in payload.series_pass_links},
            [],
        )
    # A live event may need a more visible org (#1882). The org lock comes after the tier locks, before the venue.
    locked_org = (
        org_visibility.lock_organization(organization.pk) if payload.status in org_visibility.LIVE_STATUSES else None
    )
    # Before the insert: clean() reads the venue, and a venue delete must not slip in under the new link (#1814).
    venue_service.lock_venue_link(organization.pk, venue_id=payload.venue_id)
    with suppress_event_notifications_to(created_by.id if created_by else None):
        event = models.Event.objects.create(organization=organization, **create_kwargs)
    org_visibility.ensure_org_visibility(
        locked_org,
        before=None,
        after=org_visibility.required_for_event(event),
        requested=payload.org_visibility,
        can_change_org=can_change_org,
    )
    _link_series_passes(event, payload.series_pass_links)
    return event


@transaction.atomic
def update_event(
    event: models.Event,
    payload: EventEditSchema,
    *,
    requested_by: RevelUser | None = None,
    if_match: str | None = None,
    can_change_org: bool = False,
) -> models.Event:
    """Apply ``payload`` to ``event`` and fire waitlist side effects.

    Behavior:
      * Snapshots the persisted values for the fields the client explicitly
        sent (``model_dump(exclude_unset=True)``) so we can diff against
        the post-update state. This must happen BEFORE
        ``update_db_instance`` mutates the instance.
      * If the event is a series occurrence (``occurrence_index is not None``
        and not already modified) and any of the sent fields actually
        changed, flips ``is_modified=True`` so the occurrence is protected
        from future template propagation. A no-op PUT does NOT mark it
        modified.
      * If ``effective_capacity`` grew, enqueues a waitlist processing
        pass — newly available seats may unblock waitlisted users.
      * If ``waitlist_open`` flipped True → False, ends all pending
        offers — those users would otherwise see ghost offers for a
        closed waitlist.

    Args:
        event: The event to update. Must not be a template (the controller
            uses ``Event.objects.for_user()`` which already filters those out).
        payload: The validated edit payload.
        requested_by: The user performing the edit. They get no "Event
            Updated" for their own change (#1769); other staff still do.
        if_match: The ``If-Match`` header value, or ``None``. The compare runs under the event row lock,
            after the pass, tier and target-series locks (lock order #1618, #1784). A mismatch raises
            ``PreconditionFailedError``.
        can_change_org: Whether the requester may edit the org settings, so ``payload.org_visibility`` applies (#1882).

    Returns:
        The refreshed ``Event`` instance after the update.
    """
    if payload.series_pass_links:
        # The event save below locks the event row, so the pass and tier rows of the new links come first (#1618).
        # The event itself is locked below, after the series: no event here.
        series_pass_service.lock_for_tier_links(
            {link.series_pass_id for link in payload.series_pass_links},
            {link.tier_id for link in payload.series_pass_links},
            [],
        )
    # A new visibility, start or end can make the event need a more visible org (#1882). The org lock comes
    # before the series and event locks (Organization -> EventSeries -> Event).
    widening_fields = {"visibility", "start", "end"} & payload.model_fields_set
    locked_org = org_visibility.lock_organization(event.organization_id) if widening_fields else None
    # A move into a series must wait for a delete of that series, or the delete cascades the moved event (#1784).
    event_series_service.lock_series_for_event_move(payload.event_series_id, event.organization_id)

    # Merge partial visibility toggles onto the stored blob rather than replacing
    # it: naming one toggle must not silently re-enable the ones left out. Merge onto
    # the locked row, not the instance the caller loaded earlier, or a concurrent
    # toggle change is lost (#1783). The event lock comes after the tier locks (#1618).
    locked = get_object_or_404(models.Event.objects.select_for_update(), pk=event.pk)
    # The venue comes after the event in the lock order; before the write, as clean() reads the venue (#1814).
    venue_service.lock_venue_link(event.organization_id, venue_id=payload.venue_id)

    # Snapshot waitlist-relevant state before the update so we can detect capacity increases and
    # waitlist_open True -> False transitions. From the locked row: another edit may have committed since the load.
    old_effective_capacity = locked.effective_capacity
    was_waitlist_open = locked.waitlist_open
    old_start, old_end = locked.start, locked.end
    required_before = org_visibility.required_for_event(locked)

    # Snapshot for occurrence diff, from the locked row too: a template propagation that committed since the
    # caller loaded the event must not read as a change of this edit. Comparing against ``model_dump`` gives
    # us exactly the fields the client tried to set, which is what ``update_db_instance`` will write.
    track_is_modified = locked.occurrence_index is not None and not locked.is_modified
    pre_values: dict[str, t.Any] = {}
    if track_is_modified:
        payload_fields = set(payload.model_dump(exclude_unset=True, exclude={"org_visibility"}).keys())
        pre_values = {f: getattr(locked, f, None) for f in payload_fields if hasattr(locked, f)}

    with suppress_event_notifications_to(requested_by.id if requested_by else None):
        updated_event = update_db_instance(
            event,
            payload,
            exclude={"series_pass_links", "org_visibility"},
            if_match=if_match,
            **build_visibility_settings_update(locked.visibility_settings, payload),
        )
    org_visibility.ensure_org_visibility(
        locked_org,
        before=required_before,
        after=org_visibility.required_for_event(updated_event),
        requested=payload.org_visibility,
        can_change_org=can_change_org,
    )
    _link_series_passes(updated_event, payload.series_pass_links)

    # Mark occurrences as modified only when a persisted field actually
    # changed. Comparing against the pre-update snapshot avoids marking
    # idempotent no-op PUTs as manual edits.
    #
    # The ``!=`` comparison is reliable for the simple types
    # ``EventEditSchema`` actually exposes (str, int, bool, datetime).
    # GIS Point objects or cross-tz datetimes could compare unequal for
    # structurally-identical values, but neither is exposed here.
    # ``visibility_settings`` is the one exception and is normalized — see
    # ``_field_changed``.
    if track_is_modified and pre_values:
        changed = any(_field_changed(field, pre_values[field], getattr(updated_event, field)) for field in pre_values)
        if changed:
            updated_event.is_modified = True
            updated_event.save(update_fields=["is_modified"])

    # Day memberships follow the event window until the event has ended (then the record is frozen).
    if (updated_event.start != old_start or updated_event.end != old_end) and old_end > timezone.now():
        day_membership_service.resync_event_window(updated_event)

    # If the effective capacity grew, freshly-available seats may unblock
    # waitlisted users — enqueue a processing pass.
    if updated_event.effective_capacity > old_effective_capacity:
        enqueue_waitlist_processing(updated_event.id)

    # If the waitlist was just closed, end any pending offers — those
    # users would otherwise see a "ghost" offer for a now-closed waitlist.
    if was_waitlist_open and not updated_event.waitlist_open:
        end_all_pending_offers(updated_event.id)

    return updated_event


def _dispatch_series_pass_coverage(event: models.Event) -> None:
    """After commit, issue an un-cancelled, not yet started event's tickets to the holders of each covering pass."""
    if event.start < timezone.now():
        return
    pass_ids = models.SeriesPassTierLink.objects.filter(event_id=event.id).values_list("series_pass_id", flat=True)
    for pass_id in sorted(str(pass_id) for pass_id in pass_ids):
        transaction.on_commit(_series_pass_materialization(pass_id, str(event.id)), robust=True)


def _series_pass_materialization(series_pass_id: str, event_id: str) -> t.Callable[[], None]:
    # A named closure, not a partial: a robust on_commit logs failures via ``__qualname__``.
    def dispatch_series_pass_materialization() -> None:
        materialize_series_pass_holders.delay(series_pass_id, [event_id])

    return dispatch_series_pass_materialization


def _run_waitlist_when_opened(event: models.Event, old_status: str) -> None:
    """Enqueue a waitlist run when the event becomes OPEN: there are no offers in any other status."""
    if event.status == models.Event.EventStatus.OPEN and old_status != models.Event.EventStatus.OPEN:
        enqueue_waitlist_processing(event.id)


def end_open_claims(event_id: UUID, *, refund_tickets: bool) -> None:
    """End what people still hold open on a cancelled event: waitlist offers, unpaid reservations and day members.

    Runs on every CANCELLED call, also on an event that is already cancelled. With ``refund_tickets`` the refund
    sweep releases the reservations.
    """
    end_all_pending_offers(event_id)
    day_member_cancellation.queue_for_event(event_id)  # with or without refunds: ACTIVE tickets can stay (#2072)
    if not refund_tickets:
        queue_release_of_unpaid_reservations(event_id)


@transaction.atomic
def update_status(
    event: models.Event,
    new_status: models.Event.EventStatus,
    *,
    cancellation_reason: str | None = None,
    refund_tickets: bool = False,
    initiated_by: RevelUser | None = None,
    org_visibility_target: models.Organization.Visibility | None = None,
    can_change_org: bool = False,
) -> models.Event:
    """Transition an event's status and fire matching waitlist/refund side effects.

    Behavior:
      * Persists ``status = new_status`` via ``update_fields``.
        Event-opening notifications are emitted by the ``post_save`` signal
        in ``events/signals/event.py``; we do not call them directly.
      * On transition to CANCELLED, persists ``cancellation_reason`` (an
        empty string when none is supplied) and ends all PENDING
        ``WaitlistOffer``s for this event — outstanding offers are
        meaningless once the event is gone.
      * On every CANCELLED call without ``refund_tickets``, queues the release of
        the unpaid (PENDING) reservations on commit.
      * On transition AWAY from CANCELLED (un-cancel), clears any stale
        ``cancellation_reason`` (it describes a specific cancellation). Raises ``EventRefundsStartedError`` if the
        bulk refund sweep already started — that process is irreversible.
        When the event has not started, also dispatches
        ``materialize_series_pass_holders`` (on commit) for every series pass
        that covers the event, whatever the new status is (OPEN, CLOSED or
        DRAFT): a pass bought while the event was CANCELLED has no ticket for
        it (#1494). The task skips holders that already have one and checks
        capacity. It gives no ticket for a DRAFT event: the reconcile sweep
        issues it once the event is OPEN or CLOSED (#1645). A transition
        between two other statuses does not dispatch.
      * On transition to OPEN, from any other status, enqueues a waitlist
        processing pass: there are no offers while the event is not open.
      * On transition to CANCELLED with ``refund_tickets=True``, ALWAYS
        dispatches the bulk cancel-and-refund sweep on commit —
        ``tickets_refund_started_at`` is stamped only the first time (a no-op
        if already set). The sweep itself is idempotent per ticket, so
        re-POSTing ``update-status/cancelled`` with the flag (e.g. after a
        crashed/partial run) is the supported way to resume it.
      * Locks the event row (``select_for_update``) before reading/stamping
        ``tickets_refund_started_at`` so two concurrent calls can't both
        observe the un-set stamp and race on the un-cancel guard / dispatch.

    Requires an active transaction: the function re-fetches ``event`` under
    ``select_for_update()`` as its first step, which raises
    ``TransactionManagementError`` outside one. The ``@transaction.atomic``
    decorator on this function provides it, so a direct call is always safe;
    it also means every write here (or a rollback) is scoped to that block,
    not the caller's.

    Args:
        event: The event to mutate. Only its ``pk`` is used — the instance
            itself is discarded in favor of a freshly locked re-fetch (see
            Returns).
        new_status: The target status.
        cancellation_reason: Optional organizer-supplied reason, honored only
            when ``new_status`` is CANCELLED; ignored for other transitions.
        refund_tickets: Only honored when ``new_status`` is CANCELLED: cancel
            every ticket and refund online payments in the background.
        initiated_by: The user requesting the transition. They get no "New
            Event" when they publish (#1769), and the refund sweep runs with
            them as the acting user.
        org_visibility_target: The ``org_visibility`` of the request. When the new
            status makes the event need a more visible org, the org is raised to it
            in this transaction (#1882), if ``can_change_org`` (the requester may edit the org settings).
        can_change_org: Whether the requester may edit the org settings (``edit_organization``
            and, for an app token, its scope). Only then does ``org_visibility_target`` apply.

    Returns:
        The updated ``Event`` — a distinct, freshly re-fetched instance
        (``select_for_update().get(pk=event.pk)``), not the ``event`` object
        the caller passed in.

    Raises:
        EventRefundsStartedError: On an un-cancel attempt after the bulk
            refund sweep already started for this event.
        OrgVisibilityTooLowError: The event goes live, the org is less visible than
            it needs, and ``org_visibility_target`` is not an allowed value.
    """
    # Organization -> Event (lock order). Only a live target status can need more org visibility (#1882).
    locked_org = (
        org_visibility.lock_organization(event.organization_id) if new_status in org_visibility.LIVE_STATUSES else None
    )
    event = get_object_or_404(models.Event.objects.select_for_update(), pk=event.pk)
    required_before = org_visibility.required_for_event(event)
    old_status = event.status
    if old_status == models.Event.EventStatus.CANCELLED and new_status != models.Event.EventStatus.CANCELLED:
        if event.tickets_refund_started_at is not None:
            raise EventRefundsStartedError()

    update_fields = ["status"]
    event.status = new_status

    if new_status == models.Event.EventStatus.CANCELLED:
        event.cancellation_reason = cancellation_reason or ""
        update_fields.append("cancellation_reason")
    elif old_status == models.Event.EventStatus.CANCELLED:
        # The reason described the prior cancellation; don't let it resurrect.
        event.cancellation_reason = ""
        update_fields.append("cancellation_reason")

    org_visibility.ensure_org_visibility(
        locked_org,
        before=required_before,
        after=org_visibility.required_for_event(event),
        requested=org_visibility_target,
        can_change_org=can_change_org,
    )
    with suppress_event_notifications_to(initiated_by.id if initiated_by else None):
        event.save(update_fields=update_fields)

    if new_status == models.Event.EventStatus.CANCELLED:
        end_open_claims(event.id, refund_tickets=refund_tickets)
    elif old_status == models.Event.EventStatus.CANCELLED:
        _dispatch_series_pass_coverage(event)
    _run_waitlist_when_opened(event, old_status)

    if new_status == models.Event.EventStatus.CANCELLED and refund_tickets:
        if event.tickets_refund_started_at is None:
            event.tickets_refund_started_at = timezone.now()
            event.save(update_fields=["tickets_refund_started_at"])
        event_id, actor_id = str(event.id), str(initiated_by.id) if initiated_by else None

        def _dispatch_refund_sweep() -> None:
            from events.tasks.refunds import refund_cancelled_event_tickets

            refund_cancelled_event_tickets.delay(event_id, actor_id)

        # ATOMIC_REQUESTS: never .delay() inside the request transaction.
        # Always dispatch (not gated on the stamp): the parent fans out
        # per-ticket subtasks that are individually idempotent, so
        # re-dispatching is the supported resume path for a partial run.
        transaction.on_commit(_dispatch_refund_sweep)

    return event


@transaction.atomic
def update_slug(event: models.Event, slug: str, *, if_match: str | None = None) -> models.Event:
    """Rename an event's slug, enforcing per-organization uniqueness.

    Args:
        event: The event whose slug should change. The function locks and re-reads it.
        slug: The new slug (already validated by the schema for format).
        if_match: The ``If-Match`` header value. It is compared with the locked row before the write.
            ``None`` or an empty value skips the check.

    Returns:
        The updated ``Event``.

    Raises:
        PreconditionFailedError: ``if_match`` is set and does not match the event.
        SlugAlreadyExistsError: If another event in the same organization
            already uses this slug.
    """
    locked = get_object_or_404(models.Event.objects.select_for_update(), pk=event.pk)
    check_if_match(locked, if_match)
    if models.Event.objects.filter(organization_id=locked.organization_id, slug=slug).exclude(pk=locked.pk).exists():
        raise SlugAlreadyExistsError(slug)

    locked.slug = slug
    locked.save(update_fields=["slug"])
    return locked


@transaction.atomic
def update_event_schedule(
    event: models.Event, sessions: list[EventScheduleSession], *, if_match: str | None = None
) -> models.Event:
    """Replace an event's schedule with the provided sessions (full-array replace).

    Args:
        event: The event to update. The function locks and re-reads it.
        sessions: Validated schedule sessions (order preserved as authored).
        if_match: The ``If-Match`` header value. It is compared with the locked row before the write.
            ``None`` or an empty value skips the check.

    Returns:
        The updated event.

    Raises:
        PreconditionFailedError: ``if_match`` is set and does not match the event.
    """
    locked = get_object_or_404(models.Event.objects.select_for_update(), pk=event.pk)
    check_if_match(locked, if_match)
    locked.schedule = [s.model_dump(mode="json") for s in sessions]
    locked.save(update_fields=["schedule", "updated_at"])  # full_clean re-validates via clean()
    return locked


@transaction.atomic
def upload_event_image(
    event: models.Event,
    field: t.Literal["logo", "cover_art"],
    file: File,  # type: ignore[type-arg]
    uploader: RevelUser,
    *,
    if_match: str | None = None,
) -> models.Event:
    """Replace the logo or cover art of an event, after the optional ``If-Match`` check.

    The event row stays locked while the file is stored (the shared upload helper does the validation, the
    write and the audit). Derived images are made after commit.

    Raises:
        PreconditionFailedError: ``if_match`` is set and does not match the event.
    """
    locked = get_object_or_404(models.Event.objects.select_for_update(no_key=True), pk=event.pk)
    check_if_match(locked, if_match)
    return safe_save_uploaded_file(instance=locked, field=field, file=file, uploader=uploader)


@transaction.atomic
def delete_event_image(
    event: models.Event, field: t.Literal["logo", "cover_art"], *, if_match: str | None = None
) -> models.Event:
    """Remove the logo or cover art of an event and its derived images, after the optional ``If-Match`` check.

    Raises:
        PreconditionFailedError: ``if_match`` is set and does not match the event.
    """
    locked = get_object_or_404(models.Event.objects.select_for_update(no_key=True), pk=event.pk)
    check_if_match(locked, if_match)
    delete_image_with_derivatives(locked, field)
    return locked


# Translated message used by the controller when surfacing
# ``SlugAlreadyExistsError`` to clients. Kept here so the service owns the
# canonical wording while the controller only does HTTP mapping.
SLUG_ALREADY_EXISTS_MESSAGE = _("An event with this slug already exists in your organization.")


@transaction.atomic
def delete_event(event: models.Event) -> None:
    """Delete an event with no tickets, or only PENDING ones; those cascade, so their discount code uses are given back.

    The open Stripe Checkout sessions of the cascaded PENDING payments are expired after commit. The
    payments, tiers, the event and its tickets are locked first, in the global lock order
    (``lock_for_cascade_delete``). The statuses are read under those locks, so no PENDING ticket can be confirmed
    between the check and the delete.

    Raises:
        EventHasTicketsError: The event has an ACTIVE, CHECKED_IN or CANCELLED ticket (#1784). Its payments are
            financial records we keep, so the organizer cancels the event instead.
        EventHasRSVPsError: The event has not ended and has a YES or MAYBE RSVP (#1817).

    A discount code whose only scope targets are deleted with the event is deactivated, not widened (#1812).
    """
    tickets = models.Ticket.objects.filter(event=event)
    events = models.Event.objects.filter(pk=event.pk)
    tiers = models.TicketTier.objects.filter(event=event)
    # lock_tickets: a ticket with no Payment row (an offline series pass) could otherwise become ACTIVE meanwhile.
    code_ids = lock_for_cascade_delete(
        tickets,
        tiers=tiers,
        parents=[events],
        lock_tickets=True,
        codes=codes_scoped_to(events=events, tiers=tiers),
    )
    refuse_delete_with_sold_tickets(tickets, EVENT_HAS_TICKETS_MESSAGE)
    refuse_delete_with_rsvps(events, EVENT_HAS_RSVPS_MESSAGE)
    deactivate_codes_orphaned_by_delete(code_ids, events=events, tiers=tiers)
    store_ends_of_removed_tickets_after_commit(tickets)  # an unpaid pass ticket can have no tier link (#2100)
    event.delete()
