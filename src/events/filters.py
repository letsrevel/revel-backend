# src/events/filters.py

import datetime
import typing as t
from functools import reduce
from uuid import UUID

from django.db import models
from django.db.models import Q
from django.utils import timezone
from ninja import Field, FilterLookup, FilterSchema, Schema
from pydantic import model_validator

from common.models import Tag
from common.schema import OffsetBoundedDatetime
from events.models import (
    AdditionalResource,
    Announcement,
    DiscountCode,
    Event,
    EventInvitationRequest,
    EventRSVP,
    EventSeries,
    MembershipRecordKind,
    MembershipRequestStatus,
    Organization,
    OrganizationMember,
    Ticket,
    TicketTier,
    WhitelistRequest,
)
from events.models.membership_record import MembershipRecordQuerySet
from events.models.skipped_fiscal_document import SkippedFiscalDocumentKind, SkippedFiscalDocumentReason
from events.utils.membership_access import visible_member_org_ids
from questionnaires.models import QuestionnaireEvaluation


class CalendarParamsSchema(Schema):
    """Schema for calendar view query parameters with validation."""

    week: int | None = Field(
        None,
        description="ISO week number (1-53). A week after the last ISO week of the year (52 or 53) answers 422.",
        ge=1,
        le=53,
    )
    month: int | None = Field(None, description="Month number (1-12)", ge=1, le=12)
    year: int | None = Field(None, description="Year (e.g., 2025)", ge=2025, le=2100)

    @model_validator(mode="after")
    def validate_iso_week(self) -> t.Self:
        """Validate the ISO week against the target year."""
        if self.week is not None:
            target_year = self.year or timezone.now().year
            max_week = datetime.date(target_year, 12, 28).isocalendar().week
            if self.week > max_week:
                raise ValueError(f"Year {target_year} has only {max_week} ISO weeks.")
            self.year = target_year
        return self


class CityFilterMixin(FilterSchema):
    country: t.Annotated[str | None, FilterLookup(q="city__country")] = None
    city_id: int | None = None


class OrganizationFilterSchema(CityFilterMixin):
    tags: list[str] | None = None

    def filter_tags(self, tags: list[str] | None) -> Q:
        """Helper to find tags only."""
        if not tags:
            return Q()
        matching = Tag.matching(tags)
        return Q(tags__tag__in=matching)


class EventFilterSchema(CityFilterMixin):
    organization: t.Annotated[UUID | None, FilterLookup(q="organization_id")] = None
    organization_slug: t.Annotated[str | None, FilterLookup(q="organization__slug")] = None
    event_type: Event.EventType | None = None
    visibility: Event.Visibility | None = None
    event_series: UUID | None = None
    requires_ticket: bool | None = None
    next_events: bool | None = True
    past_events: bool | None = None
    status: Event.EventStatus | None = None
    tags: list[str] | None = None
    date: OffsetBoundedDatetime | None = None
    start_after: OffsetBoundedDatetime | None = None
    start_before: OffsetBoundedDatetime | None = None

    def filter_event_series(self, event_series: UUID | None) -> Q:
        """Filter by event series id, with a defence-in-depth template exclusion.

        All current call sites chain this filter onto querysets that already
        apply ``is_template=False`` (via ``EventQuerySet.for_user()`` or
        ``exclude_templates()``). Adding ``is_template=False`` here as well
        means that a future controller which forgets to apply
        ``exclude_templates()`` before using this filter still cannot leak
        recurring-series template events via the ``event_series`` query
        parameter.
        """
        if event_series is None:
            return Q()
        return Q(event_series_id=event_series, is_template=False)

    def filter_next_events(self, next_events: bool) -> Q:
        """Helper to find next events only."""
        if next_events:
            return Q(start__gte=timezone.now())
        return Q()

    def filter_past_events(self, past_events: bool) -> Q:
        """Helper to find past events only."""
        if past_events:
            return Q(start__lt=timezone.now())
        return Q()

    def filter_date(self, date: OffsetBoundedDatetime | None) -> Q:
        """Filter for events on a specific date (time component is ignored)."""
        if not date:
            return Q()
        return Q(start__date=date.date())

    def filter_start_after(self, start_after: OffsetBoundedDatetime | None) -> Q:
        """Filter for events starting on or after the given datetime."""
        if not start_after:
            return Q()
        return Q(start__gte=start_after)

    def filter_start_before(self, start_before: OffsetBoundedDatetime | None) -> Q:
        """Filter for events starting before the given datetime."""
        if not start_before:
            return Q()
        return Q(start__lt=start_before)

    def filter_tags(self, tags: list[str] | None) -> Q:
        """Helper to find tags only."""
        if not tags:
            return Q()
        matching = Tag.matching(tags)
        return (
            Q(tags__tag__in=matching)
            | Q(organization__tags__tag__in=matching)
            | Q(event_series__tags__tag__in=matching)
        )


class EventSeriesFilterSchema(FilterSchema):
    organization: t.Annotated[UUID | None, FilterLookup(q="organization_id")] = None
    tags: list[str] | None = None

    def filter_tags(self, tags: list[str] | None) -> Q:
        """Helper to find tags only."""
        if not tags:
            return Q()
        matching = Tag.matching(tags)
        return Q(tags__tag__in=matching) | Q(organization__tags__tag__in=matching)


class ResourceFilterSchema(FilterSchema):
    resource_type: AdditionalResource.ResourceTypes | None = None


class EventTokenFilterSchema(FilterSchema):
    is_active: bool | None = None
    event_id: UUID | None = None
    has_invitation: bool | None = None

    def filter_is_active(self, is_active: bool) -> Q:
        """Helper to find active tokens only."""
        if is_active:
            return Q(expires_at__gte=timezone.now())
        return Q()

    def filter_has_invitation(self, has_invitation: bool) -> Q:
        """Helper to find invitation tokens only."""
        if has_invitation:
            return Q(invitation_payload__isnull=False)
        return Q()


class OrganizationTokenFilterSchema(FilterSchema):
    is_active: bool | None = None
    organization_id: UUID | None = None
    grants_membership: bool | None = None
    grants_staff_status: bool | None = None

    def filter_is_active(self, is_active: bool) -> Q:
        """Helper to find active tokens only."""
        if is_active:
            return Q(expires_at__gte=timezone.now())
        return Q()


class RSVPFilterSchema(FilterSchema):
    """Filter schema for event RSVPs."""

    status: t.Annotated[list[EventRSVP.RsvpStatus] | None, FilterLookup(q="status__in")] = None
    user_id: UUID | None = None
    include_past: bool = False

    def filter_include_past(self, include_past: bool) -> Q:
        """Filter for upcoming events only by default.

        When include_past=False (default), only shows RSVPs for events
        whose end date is in the future. When True, shows all RSVPs.
        """
        if not include_past:
            today = timezone.now()
            return Q(event__end__gt=today)
        return Q()


class TicketFilterSchema(FilterSchema):
    """Filter schema for tickets."""

    status: Ticket.TicketStatus | None = None
    tier__payment_method: t.Annotated[TicketTier.PaymentMethod | None, FilterLookup(q="tier__payment_method")] = None
    utm_source: t.Annotated[str | None, FilterLookup(q="attribution__utm_source")] = None
    utm_campaign: t.Annotated[str | None, FilterLookup(q="attribution__utm_campaign")] = None
    include_past: bool = False

    def filter_include_past(self, include_past: bool) -> Q:
        """Filter for upcoming events only by default.

        When include_past=False (default), only shows tickets for events
        that haven't ended yet (event.end > now).
        """
        if not include_past:
            return Q(event__end__gt=timezone.now())
        return Q()


class DashboardTicketFilterSchema(TicketFilterSchema):
    """Attendee dashboard ticket filters, with the optional white-label organization scope (#1154)."""

    organization: t.Annotated[UUID | None, FilterLookup(q="event__organization_id")] = None


class AdminTicketFilterSchema(TicketFilterSchema):
    """Ticket filters for the event admin list, which annotates organizer-only fields."""

    # Needs the ``invoice_skipped`` annotation (``skipped_fiscal_document_service.invoice_skipped_annotation``).
    invoice_skipped: bool | None = None


class DashboardRSVPFilterSchema(RSVPFilterSchema):
    """Attendee dashboard RSVP filters, with the optional white-label organization scope (#1154)."""

    organization: t.Annotated[UUID | None, FilterLookup(q="event__organization_id")] = None


class DashboardOrganizationsFiltersSchema(Schema):
    owner: bool = True
    staff: bool = True
    member: bool = True
    organization: UUID | None = None

    def get_organizations_queryset(self, user_id: UUID) -> models.QuerySet[Organization]:
        """This is the high-performance query builder for the organization dashboard.

        It gathers IDs from different sources using UNION to avoid expensive JOINs.
        """
        scope = Q(id=self.organization) if self.organization is not None else Q()
        org_id_querysets = []

        if self.owner:
            owner_orgs = Organization.objects.filter(scope, owner_id=user_id).values("id")
            org_id_querysets.append(owner_orgs)
        if self.staff:
            staff_orgs = Organization.objects.filter(scope, staff_members__id=user_id).values("id")
            org_id_querysets.append(staff_orgs)
        if self.member:
            member_orgs = Organization.objects.filter(scope, id__in=visible_member_org_ids(user_id)).values("id")
            org_id_querysets.append(member_orgs)

        if not org_id_querysets:
            return Organization.objects.none()

        # Combine all querysets using UNION. This is highly efficient.
        combined_ids_qs = reduce(lambda a, b: a.union(b), org_id_querysets)

        # Now, return the final, filtered queryset of full Organization objects.
        return Organization.objects.filter(id__in=combined_ids_qs)


class DashboardEventsFiltersSchema(Schema):
    owner: bool = True
    staff: bool = True
    member: bool = True
    rsvp_yes: bool = True
    rsvp_no: bool = False
    rsvp_maybe: bool = True
    got_ticket: bool = True
    got_invitation: bool = True
    bookmarked: bool = True
    requires_ticket: bool | None = None
    organization: UUID | None = None

    def get_events_queryset(self, user_id: UUID) -> models.QuerySet[Event]:
        """This is the high-performance query builder for the dashboard.

        It gathers IDs from different sources using UNION and then filters.
        This will avoid expensive JOIN queries.
        """
        # Each enabled relationship generates a simple, fast query that only fetches
        # event IDs. All branches exclude recurring-series templates: templates belong
        # to an organization but are internal blueprints, not real events that users
        # should see on a dashboard. Templates are forced to DRAFT status by a
        # CheckConstraint and are never user-visible, so in practice they never
        # accumulate any of these relationships; exclude_templates() is defense-in-depth
        # that keeps a stray template out of the dashboard regardless.
        relationship_filters: list[tuple[bool, Q]] = [
            (self.owner, Q(organization__owner_id=user_id)),
            (self.staff, Q(organization__staff_members__id=user_id)),
            (self.member, Q(organization_id__in=visible_member_org_ids(user_id))),
            (self.rsvp_yes, Q(rsvps__user_id=user_id, rsvps__status="yes")),
            (self.rsvp_no, Q(rsvps__user_id=user_id, rsvps__status="no")),
            (self.rsvp_maybe, Q(rsvps__user_id=user_id, rsvps__status="maybe")),
            (self.got_ticket, Q(tickets__user_id=user_id)),
            (self.got_invitation, Q(invitations__user_id=user_id)),
            (self.bookmarked, Q(bookmarks__user_id=user_id)),
        ]
        scope = Q(organization_id=self.organization) if self.organization is not None else Q()
        event_id_querysets = [
            Event.objects.exclude_templates().filter(scope, condition).values("id")
            for enabled, condition in relationship_filters
            if enabled
        ]

        if not event_id_querysets:
            return Event.objects.none()

        # Combine all querysets using UNION. This is highly efficient and removes duplicates.
        combined_ids_qs = reduce(lambda a, b: a.union(b), event_id_querysets)

        # Now, return the final, filtered queryset of full Event objects.
        return Event.objects.filter(id__in=combined_ids_qs)


class DashboardEventSeriesFiltersSchema(Schema):
    owner: bool = True
    staff: bool = True
    member: bool = True
    organization: UUID | None = None

    def get_event_series_queryset(self, user_id: UUID) -> models.QuerySet["EventSeries"]:
        """High-performance query builder for event series dashboard using UNION strategy.

        This gathers IDs from different sources using UNION to avoid expensive JOINs,
        consistent with the pattern used for organizations and events.
        """
        from events.models import EventSeries

        scope = Q(organization_id=self.organization) if self.organization is not None else Q()
        series_id_querysets = []

        if self.owner:
            owner_series = EventSeries.objects.filter(scope, organization__owner_id=user_id).values("id")
            series_id_querysets.append(owner_series)
        if self.staff:
            staff_series = EventSeries.objects.filter(scope, organization__staff_members__id=user_id).values("id")
            series_id_querysets.append(staff_series)
        if self.member:
            member_series = EventSeries.objects.filter(
                scope, organization_id__in=visible_member_org_ids(user_id)
            ).values("id")
            series_id_querysets.append(member_series)

        if not series_id_querysets:
            return EventSeries.objects.none()

        # Combine all querysets using UNION. This is highly efficient and removes duplicates.
        combined_ids_qs = reduce(lambda a, b: a.union(b), series_id_querysets)

        # Return the final, filtered queryset of full EventSeries objects.
        return EventSeries.objects.filter(id__in=combined_ids_qs)


class QuestionnaireFilterSchema(FilterSchema):
    organization_id: t.Annotated[UUID | None, FilterLookup(q="organization__id")] = None
    event_id: t.Annotated[UUID | None, FilterLookup(q="events__id")] = None
    event_series_id: t.Annotated[UUID | None, FilterLookup(q="event_series__id")] = None


class MembershipRequestFilterSchema(FilterSchema):
    """Filter schema for organization membership requests."""

    status: MembershipRequestStatus | None = None


class MembershipRecordFilterSchema(FilterSchema):
    """Filters for the membership register."""

    kind: MembershipRecordKind | None = Field(None, description="Standard or temporary membership.")
    tier_id: UUID | None = Field(None, description="Only entries of this tier.")
    user_id: UUID | None = Field(
        None,
        description="Only this account's entries (all periods, standard and temporary). "
        "With `include_merged=true`, also the entries merged into this account's entries.",
    )
    include_merged: bool = Field(
        False,
        description="False (default): hide entries absorbed by a merge, so rows are distinct people. "
        "True: include them.",
    )
    merged_into: UUID | None = Field(
        None,
        description="Only the entries merged into this register entry (the survivor's id). Implies "
        "`include_merged`; use it for account-less survivors, which `user_id` cannot reach. "
        "An unknown id, or another organization's entry, gives an empty page.",
    )
    is_open: bool | None = Field(None, description="True: no end date. False: has an end date.")
    has_account: bool | None = Field(None, description="True: linked to an account. False: account-less.")
    ended: bool | None = Field(
        None,
        description="True: ended (end date reached, or revoked). False: not ended (open, or ends later). "
        "Either value excludes merged entries.",
    )
    active_on: datetime.date | None = Field(
        None,
        lt=datetime.date.max,  # the next day must exist
        description="Only non-revoked entries whose period overlaps this calendar day in the organization's timezone.",
    )

    active_at: OffsetBoundedDatetime | None = Field(
        None,
        description="Only non-revoked, unmerged entries covering this exact instant "
        "(`valid_from <= active_at < valid_until`, or open). Unlike `active_on` it is not rounded to a calendar day. "
        "Cannot be combined with `active_on`.",
    )

    def filter_is_open(self, is_open: bool | None) -> Q:
        """Open entries have no end date."""
        return Q() if is_open is None else Q(valid_until__isnull=is_open)

    def filter_has_account(self, has_account: bool | None) -> Q:
        """Account-less entries have no user."""
        return Q() if has_account is None else Q(user__isnull=not has_account)

    def filter_active_on(self, active_on: datetime.date | None) -> Q:
        """No-op: the controller applies ``active_on`` (it needs the organization's timezone)."""
        return Q()

    def filter_active_at(self, active_at: OffsetBoundedDatetime | None) -> Q:
        """No-op: the controller applies ``active_at`` (it is mutually exclusive with ``active_on``)."""
        return Q()

    def filter_ended(self, ended: bool | None) -> Q:
        """No-op: the controller applies ``ended`` (it needs one ``now`` per request)."""
        return Q()

    def filter_user_id(self, user_id: UUID | None) -> Q:
        """No-op: applied together with ``include_merged`` by :meth:`filter_scope`."""
        return Q()

    def filter_include_merged(self, include_merged: bool) -> Q:
        """No-op: applied together with ``user_id`` by :meth:`filter_scope`."""
        return Q()

    def filter_merged_into(self, merged_into: UUID | None) -> Q:
        """No-op: applied by :meth:`filter_scope`."""
        return Q()

    def filter_scope(self, qs: MembershipRecordQuerySet) -> MembershipRecordQuerySet:
        """Apply ``user_id``, ``include_merged`` and ``merged_into``.

        Absorbed OPEN entries have no user; only ``merged_into`` points at the survivor, so with
        ``include_merged`` a user's scope is their own entries plus those merged into them (merges
        never chain: a survivor cannot itself be absorbed).
        """
        if self.merged_into is not None:
            qs = qs.filter(merged_into_id=self.merged_into)
        if self.include_merged or self.merged_into is not None:
            if self.user_id is None:
                return qs
            return qs.filter(Q(user_id=self.user_id) | Q(merged_into__user_id=self.user_id))
        qs = qs.unmerged()
        return qs if self.user_id is None else qs.filter(user_id=self.user_id)


class InvitationRequestFilterSchema(FilterSchema):
    """Filter schema for event invitation requests."""

    status: EventInvitationRequest.InvitationRequestStatus | None = None


class DashboardInvitationRequestFilterSchema(InvitationRequestFilterSchema):
    """Attendee dashboard invitation-request filters, with the optional white-label organization scope (#1154)."""

    organization: t.Annotated[UUID | None, FilterLookup(q="event__organization_id")] = None


class SubmissionFilterSchema(FilterSchema):
    """Filter schema for questionnaire submissions."""

    evaluation_status: str | None = None

    def filter_evaluation_status(self, evaluation_status: str | None) -> Q:
        """Filter submissions by evaluation status.

        Supported values:
        - "approved", "rejected", "pending review": Filter by specific evaluation status
        - "no_evaluation": Filter submissions without any evaluation
        """
        if evaluation_status is None:
            return Q()

        # Handle special case for no evaluation
        if evaluation_status == "no_evaluation":
            return Q(evaluation__isnull=True)

        # Validate the status value
        valid_statuses = [choice.value for choice in QuestionnaireEvaluation.QuestionnaireEvaluationStatus]
        if evaluation_status not in valid_statuses:
            return Q()

        return Q(evaluation__status=evaluation_status)


class MembershipFilterSchema(FilterSchema):
    """Filter schema for Memberships."""

    status: OrganizationMember.MembershipStatus | None = None
    tier_id: UUID | None = None


class BlacklistFilterSchema(FilterSchema):
    """Filter schema for blacklist entries."""

    has_user: bool | None = Field(None, description="Filter by whether entry is linked to a user")
    has_email: bool | None = Field(None, description="Filter by whether entry has an email")
    has_telegram: bool | None = Field(None, description="Filter by whether entry has telegram username")

    def filter_has_user(self, has_user: bool | None) -> Q:
        """Filter by whether entry is linked to a user."""
        if has_user is None:
            return Q()
        return Q(user__isnull=not has_user)

    def filter_has_email(self, has_email: bool | None) -> Q:
        """Filter by whether entry has an email address."""
        if has_email is None:
            return Q()
        return Q(email__isnull=not has_email)

    def filter_has_telegram(self, has_telegram: bool | None) -> Q:
        """Filter by whether entry has a telegram username."""
        if has_telegram is None:
            return Q()
        return Q(telegram_username__isnull=not has_telegram)


class WhitelistRequestFilterSchema(FilterSchema):
    """Filter schema for whitelist requests."""

    status: WhitelistRequest.Status | None = None


class AnnouncementFilterSchema(FilterSchema):
    """Filter schema for announcements."""

    status: Announcement.AnnouncementStatus | None = None
    event_id: UUID | None = Field(None, description="Filter by event")
    has_event: bool | None = Field(None, description="Filter by whether announcement targets an event")

    def filter_has_event(self, has_event: bool | None) -> Q:
        """Filter by whether announcement targets an event."""
        if has_event is None:
            return Q()
        return Q(event__isnull=not has_event)


class DiscountCodeFilterSchema(FilterSchema):
    """Filter schema for discount codes."""

    is_active: bool | None = None
    discount_type: DiscountCode.DiscountType | None = None


class SkippedFiscalDocumentFilterSchema(FilterSchema):
    """Filters for the organization's skipped fiscal documents (#1091)."""

    kind: SkippedFiscalDocumentKind | None = None
    reason_code: SkippedFiscalDocumentReason | None = None
    event_id: UUID | None = None
    resolved: bool | None = None

    def filter_resolved(self, resolved: bool | None) -> Q:
        """Resolved (issued by the organizer) or still open."""
        return Q() if resolved is None else Q(resolved_at__isnull=not resolved)
