"""Service for recurring event materialization and management."""

import enum
import typing as t
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import structlog
from dateutil.parser import isoparse
from django.db import models as db_models
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from pydantic import BaseModel

from events.exceptions import OrgVisibilityTooLowError
from events.models import Event, EventSeries, Organization, RecurrenceRule
from events.models.event_series import MAX_GENERATION_WINDOW_WEEKS
from events.service import org_visibility
from events.service.duplication import duplicate_event
from events.service.event_update_service import end_open_claims
from events.service.waitlist_service import end_all_pending_offers
from events.suppression import suppress_event_notifications
from events.utils.recurrence_validators import MAX_DTSTART_LOOKBACK_DAYS
from events.utils.visibility_settings import build_visibility_settings_update

logger = structlog.get_logger(__name__)


class PropagateScope(enum.StrEnum):
    """Scope of template-change propagation to materialized occurrences."""

    NONE = "none"
    FUTURE_UNMODIFIED = "future_unmodified"
    ALL_FUTURE = "all_future"


# Fields safe to propagate from template to occurrences. Excludes dates (start, end),
# status, slugs, FK references, and computed fields — these are per-occurrence state.
# ``address`` and ``location`` are kept together as a coupled pair so we never leave an
# occurrence with a text address that disagrees with its PostGIS Point.
PROPAGATABLE_FIELDS = frozenset(
    {
        "name",
        "description",
        "invitation_message",
        "event_type",
        "visibility",
        "max_attendees",
        "max_tickets_per_user",
        "waitlist_open",
        "requires_full_profile",
        "potluck_open",
        "accept_rsvp_notes",
        "check_in_lead_minutes",
        "accept_invitation_requests",
        "can_attend_without_login",
        "accept_guest_questionnaires",
        "require_ticket_names",
        "is_open_ended",
        "address",
        "location",
        "visibility_settings",
        "checkboxes",
    }
)

# ``address`` + ``location`` are stored on Event as a coupled pair (human-readable
# address text + PostGIS Point). Propagating one without the other would leave
# occurrences with mismatched coordinates, so we always write both together.
_COUPLED_FIELD_GROUPS: tuple[frozenset[str], ...] = (frozenset({"address", "location"}),)


# Checked against the other values of the occurrence, so the row is read under its lock: the visibility against the
# status and end (#1882), the lead time against the check-in closing time (#1996). The waitlist flag is read to
# see which occurrences close (#1803).
_FIELDS_CHECKED_UNDER_LOCK = frozenset({"visibility", "check_in_lead_minutes", "waitlist_open"})


def materialize_occurrence(series: EventSeries, dt: datetime, index: int, *, publish: bool | None = None) -> Event:
    """Generate a single Event from the series template.

    Calls duplicate_event() for deep cloning with series-specific overrides
    (occurrence_index and status) applied atomically in the initial create.
    The duplicate_event() call already uses suppress_default_tier_creation() internally.
    ``publish`` (default: ``series.auto_publish``) makes the occurrence OPEN instead of DRAFT;
    the caller has already checked the org visibility (#1882).
    """
    template = series.template_event
    if not template:
        raise ValueError("Series has no template event.")

    publish = series.auto_publish if publish is None else publish
    status_override = Event.EventStatus.OPEN if publish else None

    event = duplicate_event(
        template_event=template,
        new_name=template.name,
        new_start=dt,
        occurrence_index=index,
        status_override=status_override,
    )

    logger.info(
        "occurrence_materialized",
        series_id=str(series.id),
        event_id=str(event.id),
        occurrence_dt=dt.isoformat(),
        index=index,
        status=event.status,
    )
    return event


def generate_series_events(
    series: EventSeries,
    until_override: datetime | None = None,
    *,
    org_visibility_target: Organization.Visibility | None = None,
    on_low_org: t.Literal["raise", "draft"] = "draft",
    can_change_org: bool = False,
) -> list[Event]:
    """Generate events for a recurring series within the rolling window.

    Skips excluded dates (exdates) and already-existing occurrences.
    Wraps batch in suppress_event_notifications() to prevent per-event spam.

    Concurrency: the whole computation runs inside a single
    ``transaction.atomic`` block that starts by taking a ``select_for_update``
    lock on the series row. That serializes concurrent callers (e.g. the
    daily beat fan-out overlapping with a manual-generation button press)
    so we cannot read stale ``last_generated_until`` / ``existing_starts``
    and double-insert the same (series, start) pair. Without the lock, two
    concurrent runs would compute the same gap, call ``duplicate_event``
    with the same deterministic slug inputs, and race on the
    ``(organization, slug)`` unique constraint.

    The materialization loop and the ``last_generated_until`` bump happen
    inside this same atomic block so a failure on any occurrence rolls back
    all previously-materialized events along with the cursor update. The
    notification dispatch is intentionally *outside* the block: a
    notification glitch must not be able to roll back successfully
    materialized events.

    Org visibility (#1882): an auto-publishing series locks the org first
    (Organization -> EventSeries -> Event). When the published occurrences need a
    more visible org, the org is raised to ``org_visibility_target``. Without an
    allowed target, ``on_low_org="raise"`` raises ``OrgVisibilityTooLowError``
    (API callers) and ``"draft"`` creates the occurrences as DRAFT and logs a
    warning (the beat task has nobody to ask).

    Args:
        series: The EventSeries with a recurrence_rule and template_event.
        until_override: Optional override for the generation horizon.
        org_visibility_target: The ``org_visibility`` of the request, if any.
        on_low_org: What to do when the org is too low and no allowed target was given.
        can_change_org: Whether the requester may edit the org settings, so the target applies.

    Returns:
        List of newly created Event instances.
    """
    # Cheap pre-check outside the lock to avoid opening a transaction and
    # grabbing a row lock for no-op cases. State may have changed by the
    # time we re-fetch inside the lock; those re-checks are the source of
    # truth.
    if not series.is_active:
        return []
    if not series.recurrence_rule_id or not series.template_event_id:
        logger.warning(
            "series_missing_rule_or_template",
            series_id=str(series.id),
            has_rule=bool(series.recurrence_rule_id),
            has_template=bool(series.template_event_id),
        )
        return []

    created: list[Event] = []

    with transaction.atomic(), suppress_event_notifications():
        # Decided from the unlocked row: if auto_publish flips on meanwhile, this run creates DRAFTs (safe side).
        locked_org = org_visibility.lock_organization(series.organization_id) if series.auto_publish else None
        # Lock the series row and re-fetch the state we care about. Two
        # concurrent callers serialize here: the second one blocks until the
        # first commits, then sees the updated ``last_generated_until`` and
        # the freshly-materialized occurrences via ``existing_starts``.
        # ``of=("self",)`` locks only the ``event_series`` row itself — the
        # joined ``recurrence_rule`` and ``template_event`` are nullable FKs,
        # so combining a plain ``SELECT FOR UPDATE`` with ``select_related``
        # produces a LEFT OUTER JOIN that PostgreSQL rejects ("FOR UPDATE
        # cannot be applied to the nullable side of an outer join"). We only
        # need to serialize on the series row; the related rows are read
        # under the same transaction but not locked.
        locked_series = get_object_or_404(
            # NO KEY: only non-key columns change here; a duplicate's deferred FK check (KEY SHARE) must not wait.
            EventSeries.objects.select_for_update(of=("self",), no_key=True).select_related(
                "recurrence_rule", "template_event"
            ),
            pk=series.pk,
        )

        if not locked_series.is_active:
            return []
        if not locked_series.recurrence_rule or not locked_series.template_event:
            # A legacy half-null row could still be in the DB. Log so
            # operators notice and clean up.
            logger.warning(
                "series_missing_rule_or_template",
                series_id=str(locked_series.id),
                has_rule=bool(locked_series.recurrence_rule),
                has_template=bool(locked_series.template_event),
            )
            return []

        publish = locked_series.auto_publish and locked_org is not None
        created, horizon = _materialize_due_occurrences(
            locked_series,
            until_override,
            publish=publish,
            org_check=_OrgCheck(locked_org, org_visibility_target, on_low_org, can_change_org),
        )

        locked_series.last_generated_until = horizon
        locked_series.save(update_fields=["last_generated_until"])
        # Keep the caller's in-memory ``series`` in sync with the committed
        # cursor so downstream code (e.g. tests) sees the updated value
        # without an extra refresh_from_db call.
        series.last_generated_until = horizon

        logger.info(
            "series_events_generated",
            series_id=str(locked_series.id),
            count=len(created),
            horizon=horizon.isoformat(),
        )

    # Send one digest notification instead of N individual ones. This runs
    # *after* the materialization commit so a notification failure cannot
    # roll back the freshly-materialized events.
    # Imported locally to avoid a circular import: notifications -> events -> notifications.
    if created:
        from notifications.service.notification_helpers import notify_series_events_generated

        notify_series_events_generated(series, created)

    return created


def _materialize_due_occurrences(
    locked_series: EventSeries,
    until_override: datetime | None,
    *,
    publish: bool = False,
    org_check: "_OrgCheck | None" = None,
) -> tuple[list[Event], datetime]:
    """Compute the rolling window and materialize any missing occurrences.

    Must be called inside ``generate_series_events``'s atomic block, with the
    series row already locked and ``recurrence_rule``/``template_event`` verified
    present by the caller's guard.

    Args:
        locked_series: The row-locked series being generated.
        until_override: Optional override for the generation horizon.
        publish: Create the occurrences OPEN (the series auto-publishes and the org is locked).
        org_check: What the org-visibility check needs; required when ``publish`` is True.

    Returns:
        A ``(created_events, horizon)`` tuple. ``horizon`` is the value the caller
        should persist as ``last_generated_until``.
    """
    rule_model = locked_series.recurrence_rule
    assert rule_model is not None  # guaranteed by caller's guard
    rule = rule_model.to_rrule()
    # Clamp any client-supplied override to the same ceiling that bounds
    # generation_window_weeks, so an override cannot materialize occurrences
    # past the 52-week cap in one locked transaction.
    cap = timezone.now() + timedelta(weeks=MAX_GENERATION_WINDOW_WEEKS)
    horizon = (
        min(until_override, cap)
        if until_override
        else (timezone.now() + timedelta(weeks=locked_series.generation_window_weeks))
    )
    # Offset start_from by 1 second so dtstart itself is included in between().
    start_from = locked_series.last_generated_until or (rule_model.dtstart - timedelta(seconds=1))
    # Never materialize further back than the lookback floor, regardless of dtstart or a reset cursor.
    start_from = max(start_from, timezone.now() - timedelta(days=MAX_DTSTART_LOOKBACK_DAYS))
    # Defense against horizon decreases (e.g. user lowers generation_window_weeks):
    # without this cap, start_from could exceed horizon and silently stall generation.
    if start_from > horizon:
        start_from = horizon

    # Compute which dates to skip (using timezone-aware datetime comparison).
    # Scope existing_starts to the window we're about to generate to avoid loading
    # the entire history of long-running series.
    exdates_set = _parse_exdates(locked_series.exdates)
    existing_starts = set(
        locked_series.events.filter(
            is_template=False,
            start__gte=start_from,
            start__lt=horizon,
        ).values_list("start", flat=True)
    )

    # Continue the occurrence_index sequence from where the last batch left off so
    # indices remain globally monotonic across rolling-window runs.
    max_index = locked_series.events.filter(is_template=False).aggregate(max_idx=db_models.Max("occurrence_index"))[
        "max_idx"
    ]
    next_index = (max_index if max_index is not None else -1) + 1

    due = [
        dt for dt in rule.between(start_from, horizon, inc=False) if dt not in exdates_set and dt not in existing_starts
    ]
    if publish and due:
        assert org_check is not None  # generate_series_events always passes it
        publish = _org_allows_publishing(locked_series, due, org_check)

    created: list[Event] = []
    for dt in due:
        created.append(materialize_occurrence(locked_series, dt, index=next_index, publish=publish))
        next_index += 1

    return created, horizon


@dataclass(frozen=True)
class _OrgCheck:
    locked_org: Organization | None
    requested: Organization.Visibility | None
    on_low_org: str
    can_change_org: bool


def _org_allows_publishing(locked_series: EventSeries, due: list[datetime], check: _OrgCheck) -> bool:
    """Check the org visibility once for every occurrence about to be published (#1882).

    Returns False (create DRAFTs) when the org is too low, nobody chose a visibility and
    ``on_low_org`` is ``"draft"``. Raises ``OrgVisibilityTooLowError`` for ``"raise"``.
    """
    template = locked_series.template_event
    assert template is not None  # guaranteed by caller's guard
    duration = template.end - template.start
    # The latest occurrence ends last: if it has ended, they all have, and none needs anything.
    after = org_visibility.required_org_visibility(Event.EventStatus.OPEN, template.visibility, end=due[-1] + duration)
    try:
        org_visibility.ensure_org_visibility(
            check.locked_org,
            before=None,
            after=after,
            requested=check.requested,
            can_change_org=check.can_change_org,
        )
    except OrgVisibilityTooLowError:
        if check.on_low_org == "raise":
            raise
        logger.warning(
            "series_auto_publish_blocked_by_org_visibility",
            series_id=str(locked_series.id),
            organization_id=str(locked_series.organization_id),
            count=len(due),
        )
        return False
    return True


@transaction.atomic
def create_recurring_event_series(
    organization: Organization,
    *,
    recurrence_data: dict[str, t.Any],
    series_name: str,
    series_description: str | None,
    auto_publish: bool,
    generation_window_weeks: int,
    event_data: dict[str, t.Any],
    org_visibility_target: Organization.Visibility | None = None,
    can_change_org: bool = False,
) -> EventSeries:
    """Create a recurring event series with template and initial generation.

    Creates: RecurrenceRule + EventSeries + template Event, then materializes
    events within the configured rolling window. With ``auto_publish``, the first
    occurrences go live, so the org visibility is checked (#1882): 409 unless the
    org is visible enough or ``org_visibility_target`` raises it.
    """
    if auto_publish:
        # Organization -> EventSeries -> Event: the org lock comes first.
        org_visibility.lock_organization(organization.pk)
    rule = RecurrenceRule.objects.create(**recurrence_data)

    series = EventSeries.objects.create(
        organization=organization,
        name=series_name,
        description=series_description,
        recurrence_rule=rule,
        auto_publish=auto_publish,
        generation_window_weeks=generation_window_weeks,
    )

    # Templates must stay in DRAFT (enforced by ``template_events_must_be_draft``
    # CheckConstraint). Whether an occurrence is auto-published at materialization
    # time is controlled by ``series.auto_publish``, not by the template's status.
    template_data = {**event_data, "status": Event.EventStatus.DRAFT}

    template_event = Event(
        organization=organization,
        event_series=series,
        is_template=True,
        **template_data,
    )
    template_event.save()  # TimeStampedModel.save() runs full_clean()

    series.template_event = template_event
    series.save(update_fields=["template_event"])

    generate_series_events(
        series, org_visibility_target=org_visibility_target, on_low_org="raise", can_change_org=can_change_org
    )
    # refresh_from_db clears series.events cache so callers see the new occurrences.
    series.refresh_from_db()
    return series


def _normalize_exdate(value: str | datetime) -> str:
    """Normalize an exdate (string or datetime) to a UTC ISO 8601 string.

    Equivalent instants sent with different tz offsets round-trip to the same
    UTC-normalized representation, so membership comparisons via
    ``_normalize_exdate_set`` never accumulate duplicates.
    """
    dt = isoparse(value) if isinstance(value, str) else value
    return dt.astimezone(dt_timezone.utc).isoformat()


def _normalize_exdate_set(exdates: list[str]) -> set[str]:
    """Return a set of UTC-normalized exdate strings, skipping empty entries.

    Tolerates legacy entries that were stored with the sender's tz offset
    instead of UTC by round-tripping every entry through ``_normalize_exdate``.
    """
    return {_normalize_exdate(s) for s in exdates if s}


@transaction.atomic
def cancel_occurrence(series: EventSeries, occurrence_date: datetime) -> None:
    """Cancel a single occurrence by adding it to exdates.

    The exdate is stored as a UTC-normalized ISO 8601 string so that equivalent
    instants sent in different timezone representations don't accumulate as
    duplicates. If the occurrence was already materialized, also cancels that event, revokes its
    pending waitlist offers and releases its unpaid reservations.

    Concurrency: takes a ``select_for_update`` lock on the series row so
    concurrent cancellations cannot lose an update. Without the lock, two
    operators cancelling two different occurrences simultaneously would
    read the same ``exdates`` list, append their own exdate to a copy, and
    the last writer would overwrite the first — silently dropping one
    exclusion. Then it locks the occurrence, before it reads the status.
    """
    normalized = _normalize_exdate(occurrence_date)

    # Re-fetch under a row lock so the append-and-save is atomic with any
    # concurrent cancellation against the same series.
    # NO KEY: ``exdates`` is not a key; a duplicate of an occurrence (KEY SHARE at commit) must not deadlock.
    # of=self: the series ordering joins the organization, and that row comes before the series (#1882).
    locked_series = get_object_or_404(EventSeries.objects.select_for_update(no_key=True, of=("self",)), pk=series.pk)
    existing_normalized = _normalize_exdate_set(locked_series.exdates)
    if normalized not in existing_normalized:
        locked_series.exdates = [*locked_series.exdates, normalized]
        locked_series.save(update_fields=["exdates"])
        # Keep the caller's in-memory ``series`` in sync so downstream code
        # (e.g. tests) sees the updated list without an extra refresh.
        series.exdates = list(locked_series.exdates)

    # Cancel materialized event if it exists. Match by instant, not wall-clock
    # representation, by using the original aware datetime (Django compares in UTC).
    # Locked before the status is read: a reopening waits, so ``end_open_claims`` ends no offer of an open event.
    materialized = (
        locked_series.events.select_for_update(no_key=True, of=("self",))
        .filter(is_template=False, start=occurrence_date)
        .first()
    )
    if materialized and materialized.status != Event.EventStatus.CANCELLED:
        materialized.status = Event.EventStatus.CANCELLED
        materialized.save(update_fields=["status"])
        logger.info(
            "occurrence_cancelled",
            series_id=str(locked_series.id),
            event_id=str(materialized.id),
            occurrence_date=normalized,
        )
    if materialized:
        # Also for an occurrence that is already cancelled: a repeated call releases what a lost run left.
        end_open_claims(materialized.id, refund_tickets=False)


# Fields on the RecurrenceRule whose change should invalidate the rolling-window
# cursor (``EventSeries.last_generated_until``). A change to any of these means
# future occurrences are no longer predictable from the previous horizon, so we
# must regenerate from scratch on the next task run.
_RULE_CURSOR_INVALIDATING_FIELDS = frozenset(
    {
        "frequency",
        "interval",
        "weekdays",
        "monthly_type",
        "day_of_month",
        "nth_weekday",
        "weekday",
        "dtstart",
        "until",
        "count",
        "timezone",
    }
)


@transaction.atomic
def update_series_recurrence(
    series: EventSeries,
    *,
    auto_publish: bool | None = None,
    generation_window_weeks: int | None = None,
    recurrence_data: dict[str, t.Any] | None = None,
) -> EventSeries:
    """Update recurrence rule and/or series settings.

    Caller is expected to pass only fields the user actually sent (use
    ``model_dump(exclude_unset=True)``). ``recurrence_data`` may contain a
    partial update for the underlying ``RecurrenceRule``.

    When the rule or ``generation_window_weeks`` change in a way that would
    shift the occurrence schedule, ``last_generated_until`` is reset so that
    the next ``generate_series_events`` call produces the new cadence
    immediately rather than waiting for real time to catch up.
    """
    cursor_should_reset = False

    series_fields: list[str] = []
    if auto_publish is not None:
        series.auto_publish = auto_publish
        series_fields.append("auto_publish")
    if generation_window_weeks is not None and generation_window_weeks != series.generation_window_weeks:
        series.generation_window_weeks = generation_window_weeks
        series_fields.append("generation_window_weeks")
        # Any window change invalidates the cursor: decreases can stall the series,
        # increases should backfill into the new horizon immediately.
        cursor_should_reset = True

    if recurrence_data and series.recurrence_rule:
        rule_changed_fields = set(recurrence_data.keys()) & _RULE_CURSOR_INVALIDATING_FIELDS
        for field, value in recurrence_data.items():
            setattr(series.recurrence_rule, field, value)
        series.recurrence_rule.save()  # TimeStampedModel.save() runs full_clean()
        if rule_changed_fields:
            cursor_should_reset = True

    if cursor_should_reset:
        series.last_generated_until = None
        series_fields.append("last_generated_until")

    if series_fields:
        series.save(update_fields=series_fields)

    series.refresh_from_db()
    return series


def pause_series(series: EventSeries) -> None:
    """Pause generation for a series without cancelling existing events."""
    series.is_active = False
    series.save(update_fields=["is_active"])


def resume_series(series: EventSeries) -> None:
    """Resume generation for a paused series."""
    series.is_active = True
    series.save(update_fields=["is_active"])


@transaction.atomic
def update_template(
    series: EventSeries,
    payload: BaseModel,
    scope: PropagateScope,
    *,
    can_change_org: bool = False,
) -> EventSeries:
    """Update a series' template event and optionally propagate changes to occurrences.

    Atomically:
    1. Update the template event from ``payload`` (``exclude_unset=True``).
    2. If ``scope`` is not ``NONE``, apply the same changes to future occurrences
       via ``propagate_template_changes``.

    Wrapping both steps in a single transaction prevents the half-applied state
    where the template is updated but propagation raises and the occurrences
    are left out of sync.

    Args:
        series: The series whose template should be updated. Must have a
            ``template_event`` set.
        payload: The ``TemplateEditSchema`` (or compatible) payload. Only fields
            the client explicitly sent are applied.
        scope: Propagation scope. ``PropagateScope.NONE`` updates the template
            only.
        can_change_org: Whether the requester may edit the org settings, so the
            payload's ``org_visibility`` applies (#1882).

    Returns:
        The refreshed ``EventSeries``.

    Raises:
        ValueError: If the series has no template_event (caller should guard).
    """
    template = series.template_event
    if template is None:
        raise ValueError("Series has no template event.")

    # Local import to break import cycle: events.service.__init__ imports this
    # module transitively via recurrence_service re-exports.
    from events.service import update_db_instance

    # A propagated visibility can make live occurrences need a more visible org (#1882).
    # Organization -> EventSeries -> Event: the org lock comes before the template lock.
    widens = scope != PropagateScope.NONE and "visibility" in payload.model_fields_set
    locked_org = org_visibility.lock_organization(series.organization_id) if widens else None
    changed_data = payload.model_dump(exclude_unset=True, exclude={"org_visibility"})
    # Merge partial visibility toggles onto the template's stored blob instead of
    # replacing it, so an edit that names one toggle can't silently re-enable the
    # others — and so occurrences receive the merged value, not the partial one.
    # Merge onto the locked row, not the loaded instance, or a concurrent toggle change is lost (#1783).
    locked = get_object_or_404(Event.objects.select_for_update(), pk=template.pk)
    visibility_update = build_visibility_settings_update(locked.visibility_settings, payload)
    changed_data.update(visibility_update)
    update_db_instance(template, payload, exclude={"org_visibility"}, **visibility_update)

    if scope != PropagateScope.NONE and changed_data:
        propagate_template_changes(
            series,
            changed_data,
            scope=scope,
            locked_org=locked_org,
            org_visibility_target=getattr(payload, "org_visibility", None),
            can_change_org=can_change_org,
        )

    series.refresh_from_db()
    return series


def _lock_and_check_occurrences(
    qs: "db_models.QuerySet[Event]",
    new_visibility: str | None,
    locked_org: Organization | None,
    requested: Organization.Visibility | None,
    can_change_org: bool,
) -> "db_models.QuerySet[Event]":
    """Lock the occurrences, then check the org for each when a visibility propagates (#1882).

    The lock uses the mode their UPDATE takes anyway, after the org lock. The returned queryset
    is evaluated, so the caller writes the locked instances.
    """
    qs = qs.order_by("pk").select_for_update(no_key=True)
    for event in qs:
        if new_visibility is None:
            continue
        # Raised at most once: after that, the org meets every requirement and the check is a no-op.
        org_visibility.ensure_org_visibility(
            locked_org,
            before=org_visibility.required_for_event(event),
            after=org_visibility.required_org_visibility(event.status, new_visibility, end=event.end),
            requested=requested,
            can_change_org=can_change_org,
        )
    return qs


def _end_waitlist_offers(event_ids: list[uuid.UUID]) -> None:
    """End the pending offers of occurrences whose waitlist just closed (#1803).

    Call it after the event rows are locked, as the waitlist settings route and the event edit do.
    """
    for event_id in event_ids:
        end_all_pending_offers(event_id)


@transaction.atomic
def propagate_template_changes(
    series: EventSeries,
    changed_fields: dict[str, t.Any],
    scope: PropagateScope,
    *,
    locked_org: Organization | None = None,
    org_visibility_target: Organization.Visibility | None = None,
    can_change_org: bool = False,
) -> int:
    """Apply template field changes to future occurrences.

    Only fields in PROPAGATABLE_FIELDS are propagated. Date/time, status, slug,
    and FK fields are per-occurrence state and must not be overwritten.

    Coupled field groups (e.g. ``address`` + ``location``) are propagated
    atomically: partial updates that would leave occurrences inconsistent are
    expanded to include the other coupled field(s) from the series template.

    Changes are written via per-instance ``save()`` so that ``full_clean()``
    runs and any coupled-field invariants enforced at the model layer are
    respected. Notifications are suppressed during the batch. The entire
    batch runs inside a single atomic block so a mid-loop failure rolls back
    all prior in-batch updates; this keeps ``update_template`` and any
    direct caller safely all-or-nothing.

    Args:
        series: The series whose template was updated.
        changed_fields: Dict of field_name -> new_value from the update payload.
        scope: ``PropagateScope.FUTURE_UNMODIFIED`` or ``PropagateScope.ALL_FUTURE``.
            ``PropagateScope.NONE`` is a no-op.
        locked_org: The org from ``org_visibility.lock_organization``, taken before the template
            lock. Needed when a propagated ``visibility`` makes a live occurrence need more (#1882).
        org_visibility_target: The ``org_visibility`` of the request, if any.
        can_change_org: Whether the requester may edit the org settings, so the target applies.

    Returns:
        Number of events updated.

    Raises:
        OrgVisibilityTooLowError: A live occurrence would need a more visible org and no allowed
            ``org_visibility_target`` was given.
    """
    if scope == PropagateScope.NONE:
        return 0

    safe_changes = {k: v for k, v in changed_fields.items() if k in PROPAGATABLE_FIELDS}
    if not safe_changes:
        return 0

    # Expand coupled-field groups: if any member of a group is being propagated,
    # pull the other members from the template so occurrences stay consistent.
    template = series.template_event
    for group in _COUPLED_FIELD_GROUPS:
        touched = group & set(safe_changes.keys())
        if touched and touched != group and template is not None:
            for field in group - touched:
                safe_changes[field] = getattr(template, field)

    qs = series.events.filter(
        is_template=False,
        start__gte=timezone.now(),
    )
    if scope == PropagateScope.FUTURE_UNMODIFIED:
        qs = qs.filter(is_modified=False)
    if _FIELDS_CHECKED_UNDER_LOCK & safe_changes.keys():
        qs = _lock_and_check_occurrences(
            qs, safe_changes.get("visibility"), locked_org, org_visibility_target, can_change_org
        )

    # updated_at too: an occurrence edit is a change, and the #1772 data fix uses updated_at as its cutoff.
    update_fields = [*sorted(safe_changes.keys()), "updated_at"]
    count = 0
    # Read before the loop writes the new value on the locked instances.
    closing = [event.pk for event in qs if event.waitlist_open] if safe_changes.get("waitlist_open") is False else []
    with suppress_event_notifications():
        for event in qs:
            for field, value in safe_changes.items():
                setattr(event, field, value)
            event.save(update_fields=update_fields)
            count += 1

    _end_waitlist_offers(closing)

    logger.info(
        "template_changes_propagated",
        series_id=str(series.id),
        scope=str(scope),
        fields=update_fields,
        count=count,
    )
    return count


def _parse_exdates(exdates: list[str]) -> set[datetime]:
    """Parse exdate ISO strings into a set of UTC-normalized datetimes.

    Exdates may have been stored with the sender's tz offset (legacy) or as
    UTC (current format); both normalize to the same UTC instant here so that
    membership comparisons against rrule-generated datetimes match by instant.
    """
    return {isoparse(d).astimezone(dt_timezone.utc) for d in exdates if d}


def detect_cadence_drift(series: EventSeries) -> list[uuid.UUID]:
    """Return IDs of future occurrences whose start doesn't match the current RRULE.

    An occurrence is "drifted" when the series' recurrence rule was changed
    after the occurrence was materialized, so its start datetime is no longer
    produced by the current rule. The admin UI uses this to highlight stale
    rows and offer a bulk-cancel action.

    Inclusion criteria (all required):
    - ``is_template=False`` — the template event is never an occurrence.
    - ``start >= now()`` — past occurrences can't be rescheduled and are
      out of scope for the cadence-change workflow.
    - ``status != CANCELLED`` — already-cancelled events don't need another
      bulk-cancel pass.
    - ``is_modified=False`` — manually-modified occurrences were deliberately
      shifted off the cadence by an organiser (via the standard event edit
      endpoint, which sets ``is_modified=True``). Reporting them as "stale
      due to cadence change" would be misleading and would sweep them into a
      "cancel all stale dates" bulk action the admin did not intend.

    Comparison is by UTC instant: RRULE-produced datetimes and event ``start``
    fields are both normalized to UTC before set membership is checked, so a
    DST shift in a stored timezone doesn't cause a spurious drift classification.

    Exdates are removed from the expected set so that an occurrence sitting on
    an exdate (e.g. mid-materialization race, or legacy data) is correctly
    reported as drift rather than masked as "expected".

    If the series has no recurrence rule, nothing can drift — returns an empty
    list. If there are no qualifying future events, also returns an empty list
    (we never call ``rule.between`` with a bogus range).
    """
    if not series.recurrence_rule:
        return []

    now = timezone.now()
    future_events = list(
        series.events.filter(
            is_template=False,
            is_modified=False,
            start__gte=now,
            # Generation never reaches past this ceiling, so don't enumerate the rule beyond it.
            start__lte=now + timedelta(weeks=MAX_GENERATION_WINDOW_WEEKS),
        )
        .exclude(status=Event.EventStatus.CANCELLED)
        .order_by("start")
        .values_list("id", "start")
    )
    if not future_events:
        return []

    earliest = future_events[0][1]
    latest = future_events[-1][1]

    rule = series.recurrence_rule.to_rrule()
    # ``inc=True`` includes both endpoints if they hit the rule, which is what
    # we want: the earliest and latest event datetimes are the natural bounds
    # and must be testable for a match.
    expected = {dt.astimezone(dt_timezone.utc) for dt in rule.between(earliest, latest, inc=True)}
    expected -= _parse_exdates(series.exdates)

    return [event_id for event_id, start in future_events if start.astimezone(dt_timezone.utc) not in expected]
