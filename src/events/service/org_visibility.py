"""An organization is never less visible than its live events need (#1882).

| Event visibility                   | Minimum org visibility |
|------------------------------------|------------------------|
| public, unlisted, private (invite) | unlisted               |
| members-only                       | members-only           |
| staff-only                         | none                   |

"Live" means visible to non-staff: status OPEN or CLOSED, not a template. Order:
public > unlisted > members-only > staff-only. A legacy ``private`` org ranks as members-only.

Every path that can make an event need more org visibility takes :func:`lock_organization`
first, then calls :func:`ensure_org_visibility` under its Event lock. The org edit calls
:func:`check_org_lowering`. Both lock the org row, so a publish and a concurrent lowering
serialize. Lock order: Organization -> EventSeries -> Event -> venue rows
(``docs/engineering-notes.md``, Lock order).
"""

import datetime
import uuid

import structlog
from django.db.models import Count, Q
from django.utils import timezone

from events.exceptions import (
    OrgVisibilityBelowLiveEventsError,
    OrgVisibilityChangeNotPermittedError,
    OrgVisibilityTooLowError,
)
from events.models import Event, Organization

logger = structlog.get_logger(__name__)

Visibility = Organization.Visibility

LIVE_STATUSES = (Event.EventStatus.OPEN, Event.EventStatus.CLOSED)
_NEEDS_UNLISTED = (Visibility.PUBLIC, Visibility.UNLISTED, Visibility.PRIVATE)

_RANK: dict[str, int] = {
    Visibility.STAFF_ONLY: 0,
    Visibility.MEMBERS_ONLY: 1,
    Visibility.PRIVATE: 1,  # legacy org value, same meaning as members-only for orgs
    Visibility.UNLISTED: 2,
    Visibility.PUBLIC: 3,
}


def _rank(visibility: str | None) -> int:
    return 0 if visibility is None else _RANK[visibility]


def required_org_visibility(
    status: str,
    visibility: str,
    *,
    end: datetime.datetime | None = None,
    is_template: bool = False,
) -> Organization.Visibility | None:
    """The minimum org visibility an event in this state needs, or None when it needs none.

    An event that has ended needs nothing, like the lowering check: so rescheduling a past live
    event into the future counts as an increase. ``end=None`` (not known yet) counts as not ended.
    """
    if is_template or status not in LIVE_STATUSES:
        return None
    if end is not None and end <= timezone.now():
        return None
    if visibility in _NEEDS_UNLISTED:
        return Visibility.UNLISTED
    if visibility == Visibility.MEMBERS_ONLY:
        return Visibility.MEMBERS_ONLY
    return None


def required_for_event(event: Event) -> Organization.Visibility | None:
    """:func:`required_org_visibility` for an event instance (stored or about to be)."""
    return required_org_visibility(event.status, event.visibility, end=event.end, is_template=event.is_template)


def allowed_org_visibilities(required: Organization.Visibility) -> list[Organization.Visibility]:
    """The org visibilities a client may send to meet ``required``."""
    allowed = [Visibility.PUBLIC, Visibility.UNLISTED]
    if required == Visibility.MEMBERS_ONLY:
        allowed.append(Visibility.MEMBERS_ONLY)
    return allowed


def lock_organization(organization_id: uuid.UUID) -> Organization:
    """Lock the org row ``FOR NO KEY UPDATE`` and read its visibility under the lock.

    Take it before the path's EventSeries and Event locks (order: Organization -> EventSeries -> Event),
    and only when the request can make an event need more (a live status, a visibility, start or end
    in the payload, an auto-publishing series). Decide that from the request alone.
    """
    return (
        Organization.objects.select_for_update(of=("self",), no_key=True)
        .only("id", "visibility")
        .get(pk=organization_id)
    )


def ensure_org_visibility(
    locked_org: Organization | None,
    *,
    before: Organization.Visibility | None,
    after: Organization.Visibility | None,
    requested: Organization.Visibility | None,
    can_change_org: bool = False,
) -> None:
    """Raise the org to ``requested`` when a change makes an event need more than the org has.

    A no-op unless the requirement increases (``after`` above ``before``): edits that do not
    widen anything never fail, even in an org that breaks the rule today.

    Args:
        locked_org: The org from :func:`lock_organization`, or None when the path decided that the
            request cannot widen anything.
        before: The requirement of the event before the change (None for a new event).
        after: The requirement of the event after the change.
        requested: The ``org_visibility`` the request carries, or None.
        can_change_org: Whether the requester may edit the org settings (``edit_organization`` and,
            for an app token, its scope). Only then is ``requested`` applied.

    Raises:
        OrgVisibilityTooLowError: The org is below ``after`` and ``requested`` is not one of the allowed values.
        OrgVisibilityChangeNotPermittedError: ``requested`` is allowed, but ``can_change_org`` is False.
        RuntimeError: The requirement increases but the caller did not lock the org (a bug in the caller).
    """
    if after is None or _rank(after) <= _rank(before):
        return
    if locked_org is None:
        raise RuntimeError("ensure_org_visibility: the requirement increases, but the organization is not locked.")
    if _rank(locked_org.visibility) >= _rank(after):
        return
    allowed = allowed_org_visibilities(after)
    if requested not in allowed:
        raise OrgVisibilityTooLowError(after, Visibility(locked_org.visibility), allowed, can_change_org)
    if not can_change_org:
        raise OrgVisibilityChangeNotPermittedError
    old = locked_org.visibility
    locked_org.visibility = requested
    locked_org.save(update_fields=["visibility", "updated_at"])
    logger.info(
        "org_visibility_raised_for_event",
        organization_id=str(locked_org.id),
        old=str(old),
        new=str(requested),
    )


def check_org_lowering(organization: Organization, new_visibility: str) -> None:
    """Refuse lowering an org below what its live, not-yet-ended events need.

    Only a real lowering is checked: the same or a higher visibility always passes, also in an
    org that breaks the rule today (the org edit PUT always sends ``visibility``). Locks the org
    row first and compares with the visibility read under the lock, so a concurrent publish either
    commits before the count or waits and sees the new visibility. ``FOR NO KEY UPDATE``: an event
    copy that holds a questionnaire needs ``KEY SHARE`` on the org at its commit, and the org edit
    can lock that questionnaire next (#1867).

    Raises:
        OrgVisibilityBelowLiveEventsError: With the minimum and the number of blocking events.
    """
    rank = _rank(new_visibility)
    if rank >= _RANK[Organization.Visibility.UNLISTED]:
        return
    current = (
        Organization.objects.select_for_update(of=("self",), no_key=True)
        .values_list("visibility", flat=True)
        .get(pk=organization.pk)
    )
    if rank >= _rank(current):
        return
    counts = Event.objects.filter(
        organization_id=organization.pk, is_template=False, status__in=LIVE_STATUSES, end__gt=timezone.now()
    ).aggregate(
        unlisted=Count("pk", filter=Q(visibility__in=_NEEDS_UNLISTED)),
        members=Count("pk", filter=Q(visibility=Visibility.MEMBERS_ONLY)),
    )
    blocking_members = counts["members"] if rank < _RANK[Organization.Visibility.MEMBERS_ONLY] else 0
    blocking = counts["unlisted"] + blocking_members
    if blocking:
        required = Visibility.UNLISTED if counts["unlisted"] else Visibility.MEMBERS_ONLY
        raise OrgVisibilityBelowLiveEventsError(required, blocking)
