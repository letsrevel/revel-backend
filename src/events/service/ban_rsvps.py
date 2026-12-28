"""A ban ends the "yes" of the banned person on the upcoming RSVP events of the organization.

The work runs after the ban commits, in its own transactions: the ban holds Organization, member and register
locks, and ``Event`` rows come before them in the lock order (docs/engineering-notes.md).
"""

import functools
import itertools
from uuid import UUID

import structlog
from django.db import transaction
from django.utils import timezone

from common.utils import on_commit_independent
from events.models import Blacklist, Event, EventRSVP, Organization
from events.service.waitlist_service import enqueue_waitlist_processing
from events.utils.blacklist import users_matching_entries
from events.utils.visibility import shut_out_user_ids
from webhooks.service import org_events

logger = structlog.get_logger(__name__)

EVENT_CHUNK_SIZE = 50


def end_yes_rsvps_on_commit(
    organization_id: UUID, *, user_id: UUID | None = None, entry_id: UUID | None = None
) -> None:
    """After commit, queue :func:`end_yes_rsvps` for the people of a new ban.

    Args:
        organization_id: The organization that bans.
        user_id: The banned account.
        entry_id: A blacklist entry: everybody that it hard-matches is banned. Give this or ``user_id``.
    """
    from events.tasks.ban_rsvps import end_yes_rsvps_of_banned_task  # noqa: PLC0415 (cycle)

    on_commit_independent(
        functools.partial(
            end_yes_rsvps_of_banned_task.delay,
            str(organization_id),
            user_id=str(user_id) if user_id else None,
            entry_id=str(entry_id) if entry_id else None,
        ),
        "ban_rsvp_dispatch_failed",
        organization_id=str(organization_id),
        user_id=str(user_id),
        entry_id=str(entry_id),
    )


def end_yes_rsvps(organization_id: UUID, *, user_id: UUID | None = None, entry_id: UUID | None = None) -> int:
    """Change the "yes" of banned people to "no" on the upcoming RSVP events of the organization.

    Upcoming means not started. Each freed place goes to the waitlist. Tickets stay. It is safe to run again.

    Every upcoming RSVP event is locked, not only those with a "yes": a "yes" that is being saved is not
    visible yet, and ``EventManager.rsvp`` holds the event lock while it saves it.

    Args:
        organization_id: The organization that bans.
        user_id: The banned account.
        entry_id: A blacklist entry: everybody that it hard-matches is banned. Give this or ``user_id``.

    Returns:
        The number of RSVPs changed.
    """
    organization = Organization.objects.filter(pk=organization_id).first()
    if organization is None:
        return 0
    if user_id:
        targets = [user_id]
    else:
        entries = Blacklist.objects.filter(pk__in=[entry_id] if entry_id else [], organization=organization)
        targets = list(users_matching_entries(entries).values_list("pk", flat=True))
    if not shut_out_user_ids(organization, targets):
        return 0
    event_ids = list(
        Event.objects.filter(
            organization=organization, start__gt=timezone.now(), requires_ticket=False, is_template=False
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    changed = 0
    for chunk in itertools.batched(event_ids, EVENT_CHUNK_SIZE):
        changed += _end_yes_rsvps_in(organization, targets, chunk)
    logger.info("ban_rsvps_ended", organization_id=str(organization.pk), count=changed)
    return changed


@transaction.atomic
def _end_yes_rsvps_in(organization: Organization, targets: list[UUID], event_ids: tuple[UUID, ...]) -> int:
    """Lock the events, then end the "yes" of the targets who are still banned, on those that have not started."""
    list(
        Event.objects.select_for_update(of=("self",), no_key=True)
        .filter(pk__in=event_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    # Read under the locks, in new statements: an event can start and the ban can be lifted meanwhile.
    upcoming = Event.objects.filter(pk__in=event_ids, start__gt=timezone.now())
    banned = shut_out_user_ids(organization, targets)
    rsvps = list(
        EventRSVP.objects.filter(event__in=upcoming, user_id__in=banned, status=EventRSVP.RsvpStatus.YES)
        .select_related("event__organization", "user")
        .order_by("event_id", "pk")
    )
    for rsvp in rsvps:
        rsvp.status = EventRSVP.RsvpStatus.NO
        # A save for each row, so the receivers run: attendee list, potluck claims, staff notice.
        rsvp.save(update_fields=["status", "updated_at"])
        org_events.emit_rsvp_updated(rsvp, EventRSVP.RsvpStatus.YES)
    for event_id in sorted({rsvp.event_id for rsvp in rsvps}):
        enqueue_waitlist_processing(event_id)
    return len(rsvps)
