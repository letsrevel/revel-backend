"""Event duplication service."""

import typing as t
from datetime import datetime
from decimal import Decimal

from django.contrib.postgres.aggregates import ArrayAgg
from django.db import models, transaction
from django.http import Http404
from django.utils.translation import gettext_lazy as _

from events.exceptions import EventCopyConflictError
from events.models import (
    AdditionalResource,
    Event,
    MembershipTier,
    OrganizationQuestionnaire,
    PotluckItem,
    TicketTier,
)
from events.models.mixins import IMAGE_PATH_FIELDS
from events.service import day_member_notice, venue_service
from events.suppression import suppress_check_in_window_rules, suppress_default_tier_creation
from events.utils.coverage_lock import lock_rows_key_share
from events.utils.tier_pricing import is_below_online_minimum

# Fields that are NOT copied from the template. These fall into three groups:
# 1. Primary key / timestamps — auto-managed by Django.
# 2. Slug — regenerated via SlugFromNameMixin based on the new name.
# 3. Per-occurrence state that must never leak from template to occurrence
#    (is_template, is_modified, attendee_count).
# 4. Fields explicitly overridden or shifted by this function
#    (name, status, start, end, occurrence_index, date windows).
# The logo, the cover art and their derived images are shared by path with the template: the files are
# deleted only when no row names them (common.thumbnails.files).
_EXCLUDED_FROM_COPY: frozenset[str] = frozenset(
    {
        # primary key / timestamps
        "id",
        "created_at",
        "updated_at",
        # auto-generated
        "slug",
        # per-occurrence state
        "attendee_count",
        "is_template",
        "is_modified",
        # a duplicated event must start life un-refunded — never inherit the
        # template/source event's un-cancel block (#870)
        "tickets_refund_started_at",
        # explicit overrides
        "name",
        "status",
        "occurrence_index",
        # date fields handled separately (shifted)
        "start",
        "end",
        "rsvp_before",
        "apply_before",
        "check_in_starts_at",
        "check_in_ends_at",
        "waitlist_cutoff_date",
    }
)

_SHIFTED_DATE_FIELDS: tuple[str, ...] = (
    "rsvp_before",
    "apply_before",
    "check_in_starts_at",
    "check_in_ends_at",
    "waitlist_cutoff_date",
)

# Tier fields that are NOT copied from the template tier:
# 1. Auto-managed: id, timestamps.
# 2. Per-occurrence state: quantity_sold (must reset to 0).
# 3. Overridden / shifted: event (new), sales_start_at / sales_end_at (date-shifted).
# 4. M2M: restricted_to_membership_tiers, excluded_membership_tiers (set after create).
#
# ``venue``/``sector`` used to be cleared here "because the new event may have a
# different venue" — but the duplicate always inherits the template's venue (``venue``
# is not in ``_EXCLUDED_FROM_COPY``), and clearing them made a USER_CHOICE tier
# unsaveable: ``TicketTier.clean`` requires a sector for that mode, so duplicating (or
# generating any recurring occurrence of) a reserved-seating event raised
# ``ValidationError``. Venue, sectors, seats and price categories are venue-scoped rows
# shared **by reference**, so carrying the FKs is both correct and free.
_TIER_EXCLUDED_FROM_COPY: frozenset[str] = frozenset(
    {
        "id",
        "created_at",
        "updated_at",
        "event",
        "event_id",
        "quantity_sold",
        "sales_start_at",
        "sales_end_at",
    }
)


def _collect_copyable_field_values(template_event: Event) -> dict[str, t.Any]:
    """Collect every copyable concrete field value from the template event.

    Iterating ``_meta.concrete_fields`` with an explicit exclusion list ensures
    that new fields added to Event are copied by default. Fields that must
    never be copied (per-occurrence state, overrides) live in
    ``_EXCLUDED_FROM_COPY``. Concrete fields are exactly the columns backed by
    the database, so reverse relations, M2M, and GenericRelations are excluded
    automatically.

    Returns:
        Mapping of ``attname`` to value, ready to splat into ``Event.objects.create``.
    """
    values: dict[str, t.Any] = {}
    for field in template_event._meta.concrete_fields:
        if field.name in _EXCLUDED_FROM_COPY:
            continue
        # Use attname for FKs (e.g. organization_id) to avoid loading related obj.
        values[field.attname] = getattr(template_event, field.attname)
    return values


@transaction.atomic
def duplicate_event(
    template_event: Event,
    new_name: str,
    new_start: datetime,
    *,
    occurrence_index: int | None = None,
    status_override: Event.EventStatus | None = None,
) -> Event:
    """Create a deep copy of an event with shifted dates.

    All date fields are shifted by the delta between template_event.start and new_start.
    The new event is created in DRAFT status unless ``status_override`` is provided.

    Copies:
    - All scalar and FK event fields (iterated from ``Event._meta`` with an
      explicit exclusion list — new Event fields are copied automatically).
    - Ticket tiers (with date shifts, reset quantity_sold)
    - Potluck items (without assignments; all become host suggestions)
    - Tags
    - Logo, cover art and their derived images, shared by path (read under the template's row lock)

    Links to same:
    - Organization questionnaires (M2M)
    - Additional resources (M2M)

    Does NOT copy:
    - Tickets, RSVPs, invitations, tokens, waitlist
    - Potluck item assignees/creators
    - Per-occurrence state (is_template, is_modified, attendee_count)

    Args:
        template_event: Event to copy from
        new_name: Name for new event
        new_start: Start datetime (anchor for all date shifts)
        occurrence_index: If provided, set on the new event (used by recurring series
            materialization to stamp a monotonic index).
        status_override: If provided, use this status instead of the default DRAFT
            (used by recurring series with auto_publish=True).

    Returns:
        New Event. Status is DRAFT unless ``status_override`` is provided.

    Raises:
        Http404: The template event was deleted meanwhile.
        EventCopyConflictError: 409 when a venue, sector, membership tier, questionnaire or resource that the copy
            links was deleted meanwhile. Nothing is written.
    """
    delta = new_start - template_event.start

    def shift_date(dt: datetime | None) -> datetime | None:
        return dt + delta if dt else None

    # Collect all copyable fields from the template via model introspection.
    copy_kwargs = _collect_copyable_field_values(template_event)
    # The image paths come from the locked row: an upload or a thumbnail write on the template takes this lock
    # too, so the copy never names a file that a replace deletes in the meantime.
    # NO KEY: the copy's deferred foreign-key checks (KEY SHARE at commit) must not wait for it. A template that
    # was deleted meanwhile answers 404 (#1644): the copy fails rather than name files that may already be gone.
    try:
        stored = Event.objects.select_for_update(no_key=True).values_list(*IMAGE_PATH_FIELDS).get(pk=template_event.pk)
    except Event.DoesNotExist:
        raise Http404 from None
    copy_kwargs.update(zip(IMAGE_PATH_FIELDS, stored, strict=True))

    # One statement for the tier rows and their membership tier sets, so both come from one snapshot: a membership
    # tier delete that commits during the copy cannot pair a pre-delete pause state with a post-delete empty
    # restriction set (#1837). A membership tier deleted after this read answers 409 below.
    tiers = (
        list(
            template_event.ticket_tiers.annotate(
                restricted_ids=ArrayAgg("restricted_to_membership_tiers", distinct=True, default=[]),
                excluded_ids=ArrayAgg("excluded_membership_tiers", distinct=True, default=[]),
            )
        )
        if template_event.requires_ticket
        else []
    )
    questionnaires = list(template_event.org_questionnaires.all())
    resources = list(template_event.additional_resources.all())
    _lock_linked_rows(template_event, tiers, questionnaires, resources)

    # Apply shifted date fields.
    for field_name in _SHIFTED_DATE_FIELDS:
        copy_kwargs[field_name] = shift_date(getattr(template_event, field_name))

    # Apply explicit overrides.
    status = status_override if status_override is not None else Event.EventStatus.DRAFT
    copy_kwargs["name"] = new_name
    copy_kwargs["status"] = status
    copy_kwargs["occurrence_index"] = occurrence_index
    copy_kwargs["start"] = new_start
    copy_kwargs["end"] = template_event.end + delta
    # New events are never templates; is_modified resets for each occurrence.
    copy_kwargs["is_template"] = False
    copy_kwargs["is_modified"] = False

    # Suppress auto-creation of default ticket tier (we copy tiers from template)
    # The copy keeps the source's check-in window, also an old empty one (#1996)
    with suppress_check_in_window_rules():
        with suppress_default_tier_creation():
            new_event = Event.objects.create(**copy_kwargs)

        _duplicate_ticket_tiers(tiers, new_event, shift_date)
    _duplicate_potluck_items(template_event, new_event)
    _link_m2m_relations(template_event, new_event, questionnaires, resources)

    return new_event


def _lock_linked_rows(
    template_event: Event,
    tiers: t.Sequence[TicketTier],
    questionnaires: t.Sequence[OrganizationQuestionnaire],
    resources: t.Sequence[AdditionalResource],
) -> None:
    """Lock every row that the copy links, after the Event lock and before the first write.

    A delete of one of them at the same moment would fail the copy at commit (500). Lock order: Event -> VenueSector
    -> Venue (#1858) -> OrganizationQuestionnaire -> MembershipTier -> AdditionalResource (#1867). The questionnaire
    comes before the membership tier because ``update_membership_tier`` locks them in that order.

    Raises:
        EventCopyConflictError: 409 when one of the rows is gone.
    """
    membership_tier_ids = {
        pk
        for tier in tiers
        for pk in (tier.grants_membership_tier_id, *getattr(tier, "restricted_ids"), *getattr(tier, "excluded_ids"))
        if pk is not None
    }
    key_share: tuple[tuple[type[models.Model], set[t.Any]], ...] = (
        (OrganizationQuestionnaire, {questionnaire.pk for questionnaire in questionnaires}),
        (MembershipTier, membership_tier_ids),
        (AdditionalResource, {resource.pk for resource in resources}),
    )
    if not venue_service.lock_venue_links(
        template_event.organization_id,
        venue_ids=[template_event.venue_id, *(tier.venue_id for tier in tiers)],
        sector_ids=[tier.sector_id for tier in tiers],
    ) or any(lock_rows_key_share(model, wanted) != wanted for model, wanted in key_share):
        raise EventCopyConflictError(
            409, str(_("Another change to the same item happened at the same time. Please try again."))
        )


def _duplicate_ticket_tiers(
    tiers: t.Sequence[TicketTier],
    new_event: Event,
    shift_date: t.Callable[[datetime | None], datetime | None],
) -> None:
    """Duplicate the template ticket tiers, resetting quantity_sold and shifting sales dates.

    An RSVP-only destination (``requires_ticket`` false) gets no tiers.

    Iterates ``TicketTier._meta.concrete_fields`` with an explicit exclusion list so that
    new tier fields are propagated by default. The previous field-by-field enumeration
    silently dropped any field added after it was written.
    """
    if not new_event.requires_ticket:
        return
    copies: list[tuple[TicketTier, TicketTier]] = []
    for tier in tiers:
        copy_kwargs: dict[str, t.Any] = {}
        for field in tier._meta.concrete_fields:
            if field.name in _TIER_EXCLUDED_FROM_COPY or field.attname in _TIER_EXCLUDED_FROM_COPY:
                continue
            copy_kwargs[field.attname] = getattr(tier, field.attname)

        copy_kwargs["event"] = new_event
        copy_kwargs["quantity_sold"] = 0
        copy_kwargs["sales_start_at"] = shift_date(tier.sales_start_at)
        copy_kwargs["sales_end_at"] = shift_date(tier.sales_end_at)
        # An organizer pause answers the source event's sales situation; the copy starts fresh, like quantity_sold.
        # A pause from a membership tier delete stays on the copy: its restriction is gone, so it would sell to
        # every member until the organizer fixes it (#1837). An ONLINE price below the minimum also stays paused
        # until it is raised (#1649).
        keep = tier.sales_paused and tier.paused_by_tier_delete
        copy_kwargs["sales_paused"] = keep or is_below_online_minimum(tier.price, tier.payment_method)
        copy_kwargs["paused_by_tier_delete"] = keep
        # A FREE tier never charges, so the copy gets price 0 even when the source kept a legacy price (#1602).
        if tier.payment_method == TicketTier.PaymentMethod.FREE:
            copy_kwargs["price"] = Decimal("0.00")

        new_tier = TicketTier.objects.create(**copy_kwargs)
        # The ids come from the same snapshot as the tier row (see duplicate_event).
        new_tier.restricted_to_membership_tiers.set([pk for pk in getattr(tier, "restricted_ids") if pk is not None])
        new_tier.excluded_membership_tiers.set([pk for pk in getattr(tier, "excluded_ids") if pk is not None])
        copies.append((tier, new_tier))
    # Nobody is there to confirm for a generated occurrence: the copy keeps the confirmation (#2072).
    day_member_notice.carry_confirmations(copies)


def _duplicate_potluck_items(template_event: Event, new_event: Event) -> None:
    """Duplicate all potluck items as host suggestions, without assignments."""
    items = [
        PotluckItem(
            event=new_event,
            name=item.name,
            quantity=item.quantity,
            item_type=item.item_type,
            note=item.note,
            is_suggested=True,
            created_by=None,
            assignee=None,
        )
        for item in template_event.potluck_items.all()
    ]
    if items:
        PotluckItem.objects.bulk_create(items)


def _link_m2m_relations(
    template_event: Event,
    new_event: Event,
    questionnaires: t.Sequence[OrganizationQuestionnaire],
    resources: t.Sequence[AdditionalResource],
) -> None:
    """Copy the template's tags, and link its questionnaires and additional resources (locked by the caller)."""
    tag_names = [tag.name for tag in template_event.tags_manager.all()]
    if tag_names:
        new_event.tags_manager.add(*tag_names)

    for oq in questionnaires:
        oq.events.add(new_event)

    for resource in resources:
        resource.events.add(new_event)
