"""Membership eligibility and application pipeline.

Parallels events.service.event_manager: composable gates that determine whether
a user can join an organization (free or paid) at a target tier, returning a
structured MembershipEligibility with reason/next_step/supporting IDs.
"""

from .gates import require_full_profile_to_join
from .enums import MembershipNextStep, MembershipReasonCode, Reasons
from .resolvers import resolve_membership_questionnaire, resolve_requires_membership_approval
from .service import (
    MembershipEligibilityService,
    advance_application,
    advance_pending_applications,
    apply_for_membership,
    cancel_application,
)
from .types import MembershipApplicationIneligibleError, MembershipEligibility

__all__ = [
    "MembershipApplicationIneligibleError",
    "MembershipEligibility",
    "MembershipEligibilityService",
    "MembershipNextStep",
    "MembershipReasonCode",
    "Reasons",
    "advance_application",
    "advance_pending_applications",
    "apply_for_membership",
    "cancel_application",
    "require_full_profile_to_join",
    "resolve_membership_questionnaire",
    "resolve_requires_membership_approval",
]
