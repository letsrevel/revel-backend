"""Whether a ticket tier takes day members for other people: the organizer notice and the rules of the tier (#2072).

A ``DayMemberNoticeConfirmation`` is evidence, so rows are only added. Any confirmation of a tier counts: a new
notice version is asked at the next change that needs a confirmation, and never stops a tier that is on sale.
"""

import typing as t
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import RevelUser
from events.day_member_errors import DayMemberContactRequiredError, DayMemberNoticeRequiredError
from events.models import DayMemberNoticeConfirmation, Event, OrganizationQuestionnaire, TicketTier
from events.service import day_member_copy
from events.utils.day_member_notice import current_confirmation as current_confirmation  # part of this module

# The limit and the granted membership tier of a tier before a change.
TierBefore = tuple[int | None, UUID | None]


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


def has_admission_questionnaire(event: Event) -> bool:
    """Whether the entry gate asks an admission questionnaire for this event or its series."""
    return (
        OrganizationQuestionnaire.objects.screening(event=event.pk, series=event.event_series_id)
        .filter(organization_id=event.organization_id)
        .exists()
    )


def _is_for_several_people(tier: TicketTier) -> bool:
    return bool(tier.grants_membership_tier_id) and (tier.max_tickets_per_user or 0) > 1


def day_member_tier_ids(event: Event, tiers: t.Iterable[TicketTier]) -> set[UUID]:
    """The tiers of one event whose buyer may enter other people. At most two queries for any number of tiers."""
    candidates = [tier.pk for tier in tiers if _is_for_several_people(tier)]
    if not candidates or has_admission_questionnaire(event):
        return set()
    confirmed = DayMemberNoticeConfirmation.objects.filter(tier_id__in=candidates).values_list("tier_id", flat=True)
    return t.cast(set[UUID], set(confirmed))  # ``tier_id__in`` leaves no NULL


def day_members_allowed(tier: TicketTier) -> bool:
    """Whether the buyer of this tier may enter other people."""
    return tier.pk in day_member_tier_ids(tier.event, [tier])


def enforce_tier_rules(
    tier: TicketTier, *, before: TierBefore | None, version: str | None, user: RevelUser | None
) -> None:
    """Check a saved tier that takes several people, and record the confirmation that it needs.

    Call it inside the transaction of the save, so that a refusal saves nothing.

    Args:
        tier: The saved tier.
        before: The limit and the granted tier before the change; None for a new tier.
        version: The notice version that the client showed.
        user: Who confirms; None when the request cannot confirm (an app token).

    Raises:
        django.core.exceptions.ValidationError: The change meets an admission questionnaire.
        DayMemberContactRequiredError: The organization has no verified contact email.
        DayMemberNoticeRequiredError: The current notice is not confirmed.
    """
    if not _is_for_several_people(tier):
        return
    old_limit, old_grant = before or (None, None)
    changed = old_limit != tier.max_tickets_per_user or str(old_grant) != str(tier.grants_membership_tier_id)
    if changed and has_admission_questionnaire(tier.event):
        message = _("With an admission questionnaire, a ticket tier that grants a membership is limited to one ticket.")
        raise DjangoValidationError({"max_tickets_per_user": str(message)})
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
