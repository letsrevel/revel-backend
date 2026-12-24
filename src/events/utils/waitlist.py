"""Who on a waitlist can still attend: the set-based part of the event eligibility gates.

Side-effect free; models are imported lazily (``controllers → services → models/utils``).
"""

import typing as t

from django.db.models import Exists, OuterRef, Q, QuerySet

from events.utils.membership_access import eligible_member_user_ids
from events.utils.visibility import shut_out_user_ids

if t.TYPE_CHECKING:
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
