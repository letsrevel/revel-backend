"""Dietary summary aggregation for events."""

import typing as t
from collections import defaultdict

from django.db.models import OuterRef, Q

from accounts.models import DietaryRestriction, RevelUser, UserDietaryPreference
from events.models import Event, EventRSVP, Ticket
from events.schema import (
    AggregatedDietaryPreferenceSchema,
    AggregatedDietaryRestrictionSchema,
    EventDietarySummarySchema,
)
from events.service.holder_visibility import known_holder_q


def _is_attending(event: Event, user: RevelUser) -> bool:
    """Whether ``user`` holds an attending ticket or a YES RSVP for ``event``."""
    return (
        Ticket.objects.attending().filter(event=event, user=user).exists()
        or EventRSVP.objects.filter(event=event, user=user, status=EventRSVP.RsvpStatus.YES).exists()
    )


def get_event_dietary_summary(event: Event, user: RevelUser) -> EventDietarySummarySchema:
    """Get aggregated dietary restrictions and preferences for event attendees.

    Returns de-identified, aggregated dietary information to help with meal planning.
    Event organizers/staff see all dietary data (public + private). People who attend
    (an ACTIVE or CHECKED_IN ticket, or a YES RSVP) see the data marked as public.
    Everybody else gets an empty summary.

    When the event hides attendee counts (``visibility_settings.show_attendee_count``)
    and ``user`` is not privileged, every ``attendee_count`` is nulled — the entries
    and their notes still describe what to cook for, without disclosing how many
    people that is.

    Args:
        event: The event to get dietary summary for
        user: The user requesting the summary (determines visibility filtering)

    Returns:
        EventDietarySummarySchema with aggregated restrictions and preferences
    """
    is_organizer = user.is_superuser or user.is_staff or event.organization.is_owner_or_staff(user)
    if not is_organizer and not _is_attending(event, user):
        return EventDietarySummarySchema(restrictions=[], preferences=[])

    show_counts = event.can_user_see_attendee_count(user)
    # The same attendees for every viewer who gets here; the is_public flag controls the visibility. Accounts whose
    # only link to the organization is staff-originated are left out: their data is not theirs to show.
    attendees = (
        RevelUser.objects.filter(
            Q(tickets__event=event, tickets__status__in=Ticket.ATTENDING_STATUSES)
            | Q(rsvps__event=event, rsvps__status=EventRSVP.RsvpStatus.YES)
        )
        .filter(known_holder_q(event.organization_id, OuterRef("pk")))
        .distinct()
    )

    # Build filter for visibility
    visibility_filter = Q(is_public=True)
    if is_organizer:
        visibility_filter = Q()  # See everything

    # Fetch dietary restrictions with related data
    restrictions = (
        DietaryRestriction.objects.filter(user__in=attendees)
        .filter(visibility_filter)
        .select_related("food_item")
        .values_list("food_item__name", "restriction_type", "notes")
    )

    # Aggregate restrictions by (food_item, severity)
    restrictions_map: dict[tuple[str, str], dict[str, t.Any]] = defaultdict(lambda: {"count": 0, "notes": []})
    for food_item_name, restriction_type, notes in restrictions:
        key = (food_item_name, restriction_type)
        restrictions_map[key]["count"] += 1
        if notes:  # Only include non-empty notes
            restrictions_map[key]["notes"].append(notes)

    # Build aggregated restrictions response
    aggregated_restrictions = [
        AggregatedDietaryRestrictionSchema(
            food_item=food_item,
            severity=severity,  # type: ignore[arg-type]
            attendee_count=data["count"] if show_counts else None,
            notes=data["notes"],
        )
        for (food_item, severity), data in restrictions_map.items()
    ]

    # Fetch dietary preferences with related data
    preferences = (
        UserDietaryPreference.objects.filter(user__in=attendees)
        .filter(visibility_filter)
        .select_related("preference")
        .values_list("preference__name", "comment")
    )

    # Aggregate preferences by name
    preferences_map: dict[str, dict[str, t.Any]] = defaultdict(lambda: {"count": 0, "comments": []})
    for preference_name, comment in preferences:
        preferences_map[preference_name]["count"] += 1
        if comment:  # Only include non-empty comments
            preferences_map[preference_name]["comments"].append(comment)

    # Build aggregated preferences response
    aggregated_preferences = [
        AggregatedDietaryPreferenceSchema(
            name=name,
            attendee_count=data["count"] if show_counts else None,
            comments=data["comments"],
        )
        for name, data in preferences_map.items()
    ]

    return EventDietarySummarySchema(
        restrictions=aggregated_restrictions,
        preferences=aggregated_preferences,
    )
