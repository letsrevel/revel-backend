"""Polls in a membership tier delete (#1838).

A poll can limit voting and result visibility to some membership tiers; an empty set means any member. When the
only tier of such a set is deleted, its link goes too, and the poll would open to every member. The delete makes
that side of the poll staff-only instead (fail closed), as it pauses ticket tiers (#1823).

``events`` never imports ``polls``: :class:`polls.apps.PollsConfig` registers these functions as a participant of
``events.service.organization_service.membership_tier_delete``. Lock order: Poll rows come after the ticket tiers
and before the members, records and the membership tier row (see that module).
"""

import typing as t
from uuid import UUID

from django.db.models import Count, Q, QuerySet
from django.utils import timezone

from events.exceptions import MembershipTierInUseError
from events.models import MembershipTier
from events.models.mixins import ResourceVisibility
from events.service.organization_service.membership_tier_delete import (
    TIER_CHANGED_DURING_DELETE_MESSAGE,
    NarrowedRow,
)
from polls.models import Poll


def lock_polls_for_tier_delete(tier_pks: QuerySet[MembershipTier, t.Any], *, nowait: bool) -> set[UUID]:
    """Lock the polls linked to any of ``tier_pks`` (vote or result set), ``FOR NO KEY UPDATE``, pk order.

    Args:
        tier_pks: A ``values("pk")`` queryset of the membership tiers about to be deleted.
        nowait: Fail at once instead of waiting, once the caller holds a membership tier row.

    Returns:
        The pks of the locked polls.
    """
    linked = Q(vote_membership_tiers__in=tier_pks) | Q(result_membership_tiers__in=tier_pks)
    # The lock query has no join: a row lock does not work with the DISTINCT that the M2M filter needs.
    pks = list(Poll.objects.filter(linked).values_list("pk", flat=True).distinct())
    return set(
        Poll.objects.select_for_update(no_key=True, nowait=nowait, of=("self",))
        .filter(pk__in=pks)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def narrow_polls_for_tier_delete(tier: MembershipTier, locked_pks: set[UUID]) -> list[NarrowedRow]:
    """Make each side of a poll that only ``tier`` limits staff-only. Call it under the tier row lock.

    A side counts when its visibility is MEMBERS_ONLY and its tier set is exactly ``{tier}``. With another
    visibility the tier set has no effect, so it is left as it is. Any poll status counts: a closed poll can
    still show its results.

    Args:
        tier: The membership tier about to be deleted, locked ``FOR UPDATE``.
        locked_pks: The polls that :func:`lock_polls_for_tier_delete` locked before the tier row.

    Returns:
        The narrowed polls, ordered by name.

    Raises:
        MembershipTierInUseError: A poll was linked to the tier after the poll lock; the delete must be retried.
    """
    vote_linked = tier.voteable_polls.values("pk")
    result_linked = tier.results_visible_polls.values("pk")
    current = set(Poll.objects.filter(Q(pk__in=vote_linked) | Q(pk__in=result_linked)).values_list("pk", flat=True))
    if not current <= locked_pks:
        raise MembershipTierInUseError(str(TIER_CHANGED_DURING_DELETE_MESSAGE))

    vote_pks = set(
        Poll.objects.filter(pk__in=vote_linked, vote_visibility=ResourceVisibility.MEMBERS_ONLY)
        .annotate(tier_count=Count("vote_membership_tiers"))
        .filter(tier_count=1)
        .values_list("pk", flat=True)
    )
    result_pks = set(
        Poll.objects.filter(pk__in=result_linked, result_visibility=ResourceVisibility.MEMBERS_ONLY)
        .annotate(tier_count=Count("result_membership_tiers"))
        .filter(tier_count=1)
        .values_list("pk", flat=True)
    )
    now = timezone.now()
    # QuerySet.update on purpose, as for the ticket tiers: no save() validation can block the delete.
    Poll.objects.filter(pk__in=vote_pks).update(vote_visibility=ResourceVisibility.STAFF_ONLY, updated_at=now)
    Poll.objects.filter(pk__in=result_pks).update(result_visibility=ResourceVisibility.STAFF_ONLY, updated_at=now)

    polls = Poll.objects.filter(pk__in=vote_pks | result_pks).select_related("questionnaire")
    rows = [
        NarrowedRow(
            kind="poll",
            id=poll.pk,
            name=poll.questionnaire.name,
            detail=", ".join(side for side, pks in (("voting", vote_pks), ("results", result_pks)) if poll.pk in pks),
        )
        for poll in polls
    ]
    return sorted(rows, key=lambda row: row.name)
