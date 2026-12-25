"""Pure id-gathering helpers shared by the ``for_user()`` visibility querysets.

Every ``for_user()`` in ``events.models`` and ``polls.models`` composes the same
primitives: which organizations shut the user out entirely, which ones they are a
valid member of, which rows they own or staff, and which events they hold a
ticket, RSVP or invitation for. Keeping the primitives here means the security
boundary is edited in one place.

Like ``events/utils/blacklist.py`` this module is side-effect free and imports
models lazily, so it is safe to import from model managers (which must not
depend on the service layer). See ``events/CLAUDE.md``:
``controllers → services → models/utils``.
"""

import typing as t

from django.db.models import Q

from events.utils.blacklist import get_hard_blacklisted_org_ids, get_hard_blacklisted_user_ids
from events.utils.membership_access import banned_memberships, banned_org_ids, visible_member_org_ids

if t.TYPE_CHECKING:
    from uuid import UUID

    from django.db.models import QuerySet

    from accounts.models import RevelUser
    from events.models import EventInvitation, EventRSVP, Organization, OrganizationMember, Ticket


def get_excluded_org_ids(user: "RevelUser") -> set["UUID"]:
    """Organizations the user is BANNED from or hard-blacklisted in.

    Such users see nothing from those organizations, not even PUBLIC content, whichever
    branch of ``for_user()`` would otherwise match (see :func:`not_excluded_q`). The only
    exceptions are an organization the user owns and, in ``EventQuerySet.for_user``, an
    event they hold a ticket for (even cancelled), so the event their ticket and any
    refund refer to stays reachable.
    Materialised as a set because callers feed it to ``~Q(...__in=...)`` /
    ``.exclude(id__in=...)``, where a small literal list beats a correlated subquery.
    """
    return set(banned_org_ids(user)) | set(get_hard_blacklisted_org_ids(user))


def is_shut_out(user: "RevelUser", organization: "Organization") -> bool:
    """Whether the user is BANNED from the organization or hard-blacklisted in it.

    The one-organization twin of :func:`get_excluded_org_ids`, for code that decides whether a person may
    take part. The owner is never shut out (see :func:`not_excluded_q`). Staff are not exempt here: a caller
    whose flow exempts staff checks that first. Lock-free, and it does not cover the fuzzy name match.
    """
    if organization.owner_id == user.pk:
        return False
    return (
        banned_org_ids(user).filter(organization_id=organization.pk).exists()
        or get_hard_blacklisted_org_ids(user).filter(organization_id=organization.pk).exists()
    )


def shut_out_user_ids(
    organization: "Organization", candidate_ids: "t.Collection[UUID] | QuerySet[t.Any, t.Any]"
) -> set["UUID"]:
    """The accounts among ``candidate_ids`` that are shut out of the organization (bulk twin of :func:`is_shut_out`).

    Args:
        organization: The organization.
        candidate_ids: Account ids, or a one-column subquery of them.
    """
    banned = banned_memberships().filter(organization_id=organization.pk, user_id__in=candidate_ids)
    shut_out = set(banned.values_list("user_id", flat=True))
    shut_out.update(get_hard_blacklisted_user_ids(organization.pk, candidate_ids))
    return shut_out - {organization.owner_id}


def not_excluded_q(user: "RevelUser", excluded_org_ids: set["UUID"], org_lookup: str = "organization") -> Q:
    """``Q`` dropping rows from organizations in ``excluded_org_ids``, except ones the user owns.

    A ban or hard blacklist overrides every *other* visibility branch (membership,
    staff, invitation, RSVP, token), so ``for_user()`` ANDs this onto its final
    filter instead of applying it to the public branch only. The owner carve-out
    exists because ``add_to_blacklist`` accepts identifiers that match the owner:
    it skips the consequences but still stores the row, and a staff member must
    not be able to hide an organization from its own owner.

    Args:
        user: The viewer.
        excluded_org_ids: Result of :func:`get_excluded_org_ids`.
        org_lookup: Lookup path from the queried model to its organization.
    """
    return ~Q(**{f"{org_lookup}__in": excluded_org_ids}) | Q(**{f"{org_lookup}__owner": user})


def get_valid_member_org_ids(user: "RevelUser") -> "QuerySet[OrganizationMember, UUID]":
    """Organizations where the user holds a membership that grants visibility.

    Delegates to ``membership_access.visible_member_org_ids`` so CANCELLED and
    BANNED rows never match. Always filter the *parent* through
    ``organization_id__in=<this>`` rather than ``.filter(memberships__user=user)
    .exclude(memberships__status__in=...)``: an exclude on a multi-valued relation
    drops every organization that has *any* cancelled/banned member, not just this one.
    """
    return visible_member_org_ids(user)


def owner_or_staff_q(user: "RevelUser", org_lookup: str = "organization") -> Q:
    """``Q`` matching rows whose organization the user owns or staffs.

    Args:
        user: The viewer.
        org_lookup: Lookup path from the queried model to its organization
            (``"organization"`` for events/series/resources, ``"event__organization"``
            for ticket tiers).
    """
    return Q(**{f"{org_lookup}__owner": user}) | Q(**{f"{org_lookup}__staff_members": user})


def get_ticketed_event_ids(user: "RevelUser", *, attending_only: bool) -> "QuerySet[Ticket, UUID]":
    """Events the user holds a ticket for (any ticket, or only attending ones).

    ``attending_only`` makes the rule explicit per call site: event *listing*
    visibility (``EventQuerySet.for_user``) passes ``False`` to keep every ticket
    (cancelled and PENDING included) so a holder can still open the event their
    ticket referred to, whereas attendee-only checks (private resources, ...)
    pass ``True`` to require attendance (ACTIVE or CHECKED_IN, see
    ``TicketQuerySet.attending``).
    """
    from events.models import Ticket

    qs = Ticket.objects.attending() if attending_only else Ticket.objects.all()
    return qs.filter(user=user).values_list("event_id", flat=True)


def get_rsvp_event_ids(user: "RevelUser", *, confirmed_only: bool) -> "QuerySet[EventRSVP, UUID]":
    """Events the user has RSVP'd to.

    Event listing visibility counts any RSVP row (a "no" still means the user was
    asked); fine-grained checks require ``status=YES`` and pass ``confirmed_only=True``.
    """
    from events.models import EventRSVP

    qs = EventRSVP.objects.filter(user=user)
    if confirmed_only:
        qs = qs.filter(status=EventRSVP.RsvpStatus.YES)
    return qs.values_list("event_id", flat=True)


def get_invited_event_ids(user: "RevelUser") -> "QuerySet[EventInvitation, UUID]":
    """Events the user holds a direct invitation to."""
    from events.models import EventInvitation

    return EventInvitation.objects.filter(user=user).values_list("event_id", flat=True)
