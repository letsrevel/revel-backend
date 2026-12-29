"""Whether a ticket tier takes day members for other people: the organizer notice and the rules of the tier (#2072).

A ``DayMemberNoticeConfirmation`` is evidence, so rows are only added. Any confirmation of a tier counts: a new
notice version is asked at the next change that needs a confirmation, and never stops a tier that is on sale.
"""

import typing as t
from uuid import UUID

from django.utils import timezone

from accounts.models import RevelUser
from events.day_member_errors import DayMemberContactRequiredError, DayMemberNoticeRequiredError
from events.models import DayMemberNoticeConfirmation, TicketTier
from events.service import day_member_copy
from events.utils.day_member_notice import current_confirmation as current_confirmation  # part of this module


def confirm_for_tier(tier: TicketTier, user: RevelUser, version: str) -> DayMemberNoticeConfirmation:
    """Record that ``user`` confirmed the notice ``version`` for ``tier``."""
    return DayMemberNoticeConfirmation.objects.create(
        organization_id=tier.event.organization_id,
        tier=tier,
        tier_name=tier.name,
        user=user,
        user_email=user.email,
        version=version,
        confirmed_at=timezone.now(),
    )


def is_confirmed(tier: TicketTier) -> bool:
    """Whether the notice was ever confirmed for this tier, in any version."""
    return tier.day_member_notice_confirmations.exists()


def _is_for_several_people(tier: TicketTier) -> bool:
    return bool(tier.grants_membership_tier_id) and (tier.max_tickets_per_user or 0) > 1


def day_member_tier_ids(tiers: t.Iterable[TicketTier]) -> set[UUID]:
    """The tiers whose buyer may enter other people. At most one query for any number of tiers."""
    candidates = [tier.pk for tier in tiers if _is_for_several_people(tier)]
    if not candidates:
        return set()
    confirmed = DayMemberNoticeConfirmation.objects.filter(tier_id__in=candidates).values_list("tier_id", flat=True)
    return t.cast(set[UUID], set(confirmed))  # ``tier_id__in`` leaves no NULL


def day_members_allowed(tier: TicketTier) -> bool:
    """Whether the buyer of this tier may enter other people."""
    return tier.pk in day_member_tier_ids([tier])


def enforce_tier_rules(tier: TicketTier, *, old_limit: int | None, version: str | None, user: RevelUser | None) -> None:
    """Check a saved tier that takes several people, and record the confirmation that it needs.

    Call it inside the transaction of the save, so that a refusal saves nothing.

    Args:
        tier: The saved tier.
        old_limit: The limit before the change; None for a new tier.
        version: The notice version that the client showed.
        user: Who confirms; None when the request cannot confirm (an app token).

    Raises:
        DayMemberContactRequiredError: The organization has no verified contact email.
        DayMemberNoticeRequiredError: The current notice is not confirmed.
    """
    if not _is_for_several_people(tier):
        return
    if old_limit != 1 and is_confirmed(tier):
        return
    organization = tier.event.organization
    if not (organization.contact_email and organization.contact_email_verified):
        raise DayMemberContactRequiredError
    if user is None or version != day_member_copy.NOTICE_VERSION:
        raise DayMemberNoticeRequiredError
    confirm_for_tier(tier, user, version)


def carry_confirmations(copies: t.Sequence[tuple[TicketTier, TicketTier]]) -> None:
    """Give each copied tier the newest confirmation of its source, within the same organization.

    Args:
        copies: ``(source tier, new tier)`` pairs. Each new tier has its ``event`` loaded.
    """
    newest = {
        row.tier_id: row
        for row in DayMemberNoticeConfirmation.objects.filter(tier_id__in=[source.pk for source, _new in copies])
        .order_by("tier_id", "-confirmed_at")
        .distinct("tier_id")
    }
    DayMemberNoticeConfirmation.objects.bulk_create(
        [
            DayMemberNoticeConfirmation(
                organization_id=row.organization_id,
                tier=new,
                tier_name=new.name,
                user_id=row.user_id,
                user_email=row.user_email,
                version=row.version,
                confirmed_at=row.confirmed_at,
            )
            for source, new in copies
            if (row := newest.get(source.pk)) and row.organization_id == new.event.organization_id
        ]
    )
