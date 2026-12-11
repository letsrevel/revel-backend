"""Enums for the membership eligibility system."""

import typing as t
from enum import StrEnum

from django.utils.translation import gettext_noop


class MembershipNextStep(StrEnum):
    """Possible next steps for a user to obtain membership at a target tier."""

    SUBMIT_QUESTIONNAIRE = "submit_questionnaire"
    WAIT_FOR_QUESTIONNAIRE_EVALUATION = "wait_for_questionnaire_evaluation"
    WAIT_TO_RETAKE_QUESTIONNAIRE = "wait_to_retake_questionnaire"
    WAIT_FOR_APPROVAL = "wait_for_approval"
    WAIT_FOR_WHITELIST_APPROVAL = "wait_for_whitelist_approval"
    REQUIRES_INVITATION = "requires_invitation"
    SUBMIT_APPLICATION = "submit_application"
    PROCEED_TO_PAYMENT = "proceed_to_payment"
    WAIT_FOR_OFFLINE_PAYMENT = "wait_for_offline_payment"
    ALREADY_MEMBER = "already_member"
    REAPPLY = "reapply"
    COMPLETE_PROFILE = "complete_profile"


class MembershipReasonCode(StrEnum):
    """Stable machine-readable identifiers for membership-eligibility reasons.

    Mirrors :class:`Reasons` member-for-member but with snake_case values that
    are stable under prose changes and translations. The frontend (and the
    ``advance_application`` state machine) switch on this rather than matching
    the human-readable, localized ``reason`` string.
    """

    ORG_NOT_VISIBLE = "org_not_visible"
    BLACKLISTED = "blacklisted"
    REQUIRES_VERIFICATION = "requires_verification"
    WHITELIST_PENDING = "whitelist_pending"
    WHITELIST_REJECTED = "whitelist_rejected"
    ALREADY_ACTIVE_MEMBER = "already_active_member"
    NOT_ACCEPTING_REQUESTS = "not_accepting_requests"
    TIER_UNAVAILABLE = "tier_unavailable"
    PLAN_UNAVAILABLE = "plan_unavailable"
    APPLICATION_REJECTED = "application_rejected"
    MEMBERSHIP_QUESTIONNAIRE_MISSING = "membership_questionnaire_missing"
    MEMBERSHIP_QUESTIONNAIRE_PENDING = "membership_questionnaire_pending"
    # No longer emitted by the questionnaire gate (NULL cooldown = retake now); kept for API compatibility.
    MEMBERSHIP_QUESTIONNAIRE_FAILED = "membership_questionnaire_failed"
    MEMBERSHIP_QUESTIONNAIRE_RETAKE_COOLDOWN = "membership_questionnaire_retake_cooldown"
    MEMBERSHIP_QUESTIONNAIRE_ATTEMPTS_EXHAUSTED = "membership_questionnaire_attempts_exhausted"
    REQUIRES_APPROVAL = "requires_approval"
    REQUIRES_FULL_PROFILE = "requires_full_profile"
    TIER_REQUIRES_SUBSCRIPTION = "tier_requires_subscription"
    # No longer emitted (OFFLINE plans are allowed); kept for API and client compatibility.
    PLAN_NOT_ONLINE = "plan_not_online"
    ORG_NOT_STRIPE_CONNECTED = "org_not_stripe_connected"
    DUPLICATE_ACTIVE_SUBSCRIPTION = "duplicate_active_subscription"
    MEMBERSHIP_PAUSED = "membership_paused"
    AWAITING_OFFLINE_PAYMENT = "awaiting_offline_payment"


#: Reasons that genuinely terminate an application — the user has no in-app
#: recourse on THIS row. Everything else leaves the row PENDING.
#: Two consumers, which is why this lives here rather than in ``service``:
#: ``advance_application`` auto-rejects a PENDING row carrying one of these
#: codes, and :class:`~.gates.ApplicationStatusGate` refuses to offer REAPPLY
#: when the cause of a past rejection is still one of them.
TERMINAL_REJECTION_CODES: t.Final[frozenset[MembershipReasonCode]] = frozenset(
    {
        # A user at the attempts cap can never satisfy the questionnaire gate again,
        # whatever the retake policy says — as terminal as an outright failure.
        MembershipReasonCode.MEMBERSHIP_QUESTIONNAIRE_ATTEMPTS_EXHAUSTED,
    }
)


class Reasons(StrEnum):
    """Reasons for membership-eligibility decisions.

    Strings are marked with gettext_noop for translation extraction.
    The actual translation happens at gate-call time via _(Reasons.XXX).
    """

    ORG_NOT_VISIBLE = gettext_noop("This organization is not available.")
    BLACKLISTED = gettext_noop("You are not allowed to join this organization.")
    REQUIRES_VERIFICATION = gettext_noop("Additional verification required.")
    WHITELIST_PENDING = gettext_noop("Your verification request is pending approval.")
    WHITELIST_REJECTED = gettext_noop("Your verification request was rejected.")
    ALREADY_ACTIVE_MEMBER = gettext_noop("You are already a member at this tier.")
    NOT_ACCEPTING_REQUESTS = gettext_noop("This organization is not accepting new members.")
    TIER_UNAVAILABLE = gettext_noop("The requested tier is not available.")
    PLAN_UNAVAILABLE = gettext_noop("The requested plan is not available.")
    APPLICATION_REJECTED = gettext_noop("Your application was rejected.")
    MEMBERSHIP_QUESTIONNAIRE_MISSING = gettext_noop("Membership questionnaire has not been filled.")
    MEMBERSHIP_QUESTIONNAIRE_PENDING = gettext_noop("Waiting for questionnaire evaluation.")
    MEMBERSHIP_QUESTIONNAIRE_FAILED = gettext_noop("Membership questionnaire evaluation was insufficient.")
    MEMBERSHIP_QUESTIONNAIRE_RETAKE_COOLDOWN = gettext_noop(
        "Membership questionnaire evaluation was insufficient. You can try again later."
    )
    # Deliberately the same msgid the submit endpoint's 400 uses: the verdict and
    # the refusal a user would hit by submitting anyway must read identically.
    MEMBERSHIP_QUESTIONNAIRE_ATTEMPTS_EXHAUSTED = gettext_noop("You have reached the maximum number of attempts.")
    REQUIRES_APPROVAL = gettext_noop("Your application is awaiting staff approval.")
    REQUIRES_FULL_PROFILE = gettext_noop("Requires full profile.")
    TIER_REQUIRES_SUBSCRIPTION = gettext_noop("This tier requires a paid subscription. Subscribe to a plan to join.")
    # No longer emitted (OFFLINE plans are allowed); kept for API and client compatibility.
    PLAN_NOT_ONLINE = gettext_noop("This plan is not configured for online checkout.")
    ORG_NOT_STRIPE_CONNECTED = gettext_noop("This organization cannot accept online payments yet.")
    DUPLICATE_ACTIVE_SUBSCRIPTION = gettext_noop("You already have an active subscription in this organization.")
    MEMBERSHIP_PAUSED = gettext_noop("Your membership at this tier is paused. Contact the organization to resume.")
    AWAITING_OFFLINE_PAYMENT = gettext_noop("Your membership starts once the organization confirms your payment.")

    @property
    def code(self) -> MembershipReasonCode:
        """The stable machine-readable code for this reason.

        Pairs with the translated ``reason`` string so API consumers (and the
        application state machine) can switch on a stable identifier instead
        of matching localized prose.
        """
        return MembershipReasonCode[self.name]
