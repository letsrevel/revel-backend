"""Who on a waitlist can still attend (the set-based part of the event eligibility gates), and whose turn is next.

Side-effect free; models are imported lazily (``controllers → services → models/utils``).
"""

import typing as t

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery

from events.utils.membership_access import eligible_member_user_ids
from events.utils.visibility import shut_out_user_ids

if t.TYPE_CHECKING:
    from accounts.models import RevelUser
    from events.models import Event, EventWaitList, WaitlistOffer

Row = t.TypeVar("Row", "EventWaitList", "WaitlistOffer")


def able_to_attend(rows: QuerySet[Row], event: "Event") -> QuerySet[Row]:
    """Keep the waitlist entries or offers of ``event`` whose user can still attend it.

    Drops people shut out of the organization (``is_shut_out``), and applies ``MembershipGate`` to a
    members-only event and ``InvitationGate`` to a private one, with the same exemptions (owner, staff, an
    invitation that waives the membership). The number of queries does not depend on the number of rows.

    ponytail: the gates that need per-person data (fuzzy name match, profile, questionnaires) are not
    applied, so a person they block can still get an offer, which then expires. Upgrade path: run
    ``EligibilityService`` for the selected people only.
    """
    from events.models import Event, EventInvitation, OrganizationStaff

    organization = event.organization
    rows = rows.exclude(user_id__in=shut_out_user_ids(organization, rows.order_by().values("user_id")))
    if event.event_type not in (Event.EventType.MEMBERS_ONLY, Event.EventType.PRIVATE):
        return rows

    invitations = EventInvitation.objects.filter(event=event, user_id=OuterRef("user_id"))
    exempt = Q(user_id=organization.owner_id) | Exists(
        OrganizationStaff.objects.filter(organization=organization, user_id=OuterRef("user_id"))
    )
    if event.event_type == Event.EventType.PRIVATE:
        return rows.filter(exempt | Exists(invitations))
    return rows.filter(
        exempt
        | Exists(invitations.filter(waives_membership_required=True))
        | Q(user_id__in=eligible_member_user_ids(organization.pk))
    )


def in_turn_order(entries: "QuerySet[EventWaitList]", event: "Event") -> "QuerySet[EventWaitList]":
    """Sort the waitlist entries of ``event`` by whose turn is next.

    People without an ended offer come first, by join date. The others follow, by the time their last offer
    ended (oldest first), so the turn rotates. ``last_offer_ended`` on each entry is that time, or None.

    The time is ``expires_at`` of the EXPIRED offers. An offer that ends early gets the time at which it ended
    (``waitlist_service.end_offers``).
    """
    from events.models import WaitlistOffer

    ended = WaitlistOffer.objects.filter(
        event=event, user_id=OuterRef("user_id"), status=WaitlistOffer.WaitlistOfferStatus.EXPIRED
    ).order_by("-expires_at")
    return entries.annotate(last_offer_ended=Subquery(ended.values("expires_at")[:1])).order_by(
        F("last_offer_ended").asc(nulls_first=True), "created_at", "pk"
    )


def next_in_turn(event: "Event") -> "QuerySet[EventWaitList]":
    """The entries that can get the next offer, in turn order.

    Leaves out people who cannot attend, people who hold a PENDING offer, and people whose offer the organizer
    revoked: only a reactivated or a manual offer brings those back. An EXPIRED offer keeps a person in.
    """
    from events.models import EventWaitList, WaitlistOffer

    statuses = WaitlistOffer.WaitlistOfferStatus
    # One subquery: two conditions across the relation could match two different offers.
    held = WaitlistOffer.objects.filter(
        event=event, user_id=OuterRef("user_id"), status__in=[statuses.PENDING, statuses.REVOKED]
    )
    return in_turn_order(able_to_attend(EventWaitList.objects.filter(event=event), event).exclude(Exists(held)), event)


def turn_position(event: "Event", user: "RevelUser") -> int | None:
    """The 1-based place of ``user`` among the people who can get the next offer, or None without an entry.

    A lottery has no order, so there it is the place by join date. The number of queries does not depend on the
    length of the waitlist.
    """
    from events.models import EventWaitList

    own = in_turn_order(EventWaitList.objects.filter(event=event, user=user), event).first()
    if own is None:
        return None
    joined_before = Q(created_at__lt=own.created_at) | Q(created_at=own.created_at, pk__lt=own.pk)
    ended = own.last_offer_ended  # type: ignore[attr-defined]
    if event.waitlist_lottery_mode and event.waitlist_batch_size:  # batch size 0 ignores the lottery
        ahead = joined_before
    elif ended is None:
        ahead = Q(last_offer_ended__isnull=True) & joined_before
    else:
        ahead = (
            Q(last_offer_ended__isnull=True) | Q(last_offer_ended__lt=ended) | Q(last_offer_ended=ended) & joined_before
        )
    return next_in_turn(event).filter(ahead).count() + 1
