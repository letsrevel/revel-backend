"""Enums for the event eligibility system."""

from enum import StrEnum

from django.utils.translation import gettext_noop


class StoredAnswers(StrEnum):
    """What an eligibility check does with the questionnaire answers that are stored for the person."""

    READ = "read"
    """The questionnaire rules use them."""
    DEFER = "defer"
    """The questionnaire rules pass. A later check with READ applies them."""
    IGNORE = "ignore"
    """The person counts as one who has not answered."""


class ReasonCode(StrEnum):
    """Stable machine-readable identifiers for eligibility reasons.

    Mirrors :class:`Reasons` member-for-member but with snake_case values that
    are stable under prose changes and translations. Frontend should switch on
    this rather than matching the human-readable ``reason`` string.
    """

    MEMBERS_ONLY = "members_only"
    MEMBERSHIP_INACTIVE = "membership_inactive"
    MEMBERSHIP_APPLICATION_PENDING = "membership_application_pending"
    MEMBERSHIP_QUESTIONNAIRE_PENDING_REVIEW = "membership_questionnaire_pending_review"
    REQUIRES_FULL_PROFILE = "requires_full_profile"
    EVENT_IS_FULL = "event_is_full"
    SPOTS_RESERVED_FOR_WAITLIST = "spots_reserved_for_waitlist"
    ON_WAITLIST_WAITING_FOR_BATCH = "on_waitlist_waiting_for_batch"
    SOLD_OUT = "sold_out"
    QUESTIONNAIRE_MISSING = "questionnaire_missing"
    QUESTIONNAIRE_FAILED = "questionnaire_failed"
    QUESTIONNAIRE_PENDING_REVIEW = "questionnaire_pending_review"
    QUESTIONNAIRE_RETAKE_COOLDOWN = "questionnaire_retake_cooldown"
    REQUIRES_TICKET = "requires_ticket"
    MUST_RSVP = "must_rsvp"
    REQUIRES_INVITATION = "requires_invitation"
    INVITATION_REQUEST_PENDING = "invitation_request_pending"
    INVITATION_REQUEST_REJECTED = "invitation_request_rejected"
    REQUIRES_PURCHASE = "requires_purchase"
    NOTHING_TO_PURCHASE = "nothing_to_purchase"
    EVENT_IS_NOT_OPEN = "event_is_not_open"
    EVENT_HAS_FINISHED = "event_has_finished"
    RSVP_DEADLINE_PASSED = "rsvp_deadline_passed"
    APPLICATION_DEADLINE_PASSED = "application_deadline_passed"
    NO_TICKETS_ON_SALE = "no_tickets_on_sale"
    SALES_PAUSED = "sales_paused"
    MEMBERSHIP_TIER_REQUIRED = "membership_tier_required"
    MEMBERS_EXCLUDED = "members_excluded"
    BLACKLISTED = "blacklisted"
    VERIFICATION_REQUIRED = "verification_required"
    WHITELIST_PENDING = "whitelist_pending"
    WHITELIST_REJECTED = "whitelist_rejected"


class NextStep(StrEnum):
    """Possible next steps for a user to become eligible for an event."""

    REQUEST_INVITATION = "request_invitation"
    WAIT_FOR_INVITATION_APPROVAL = "wait_for_invitation_approval"
    BECOME_MEMBER = "become_member"
    WAIT_FOR_MEMBERSHIP_APPROVAL = "wait_for_membership_approval"
    WAIT_FOR_MEMBERSHIP_QUESTIONNAIRE_EVALUATION = "wait_for_membership_questionnaire_evaluation"
    COMPLETE_QUESTIONNAIRE = "complete_questionnaire"
    WAIT_FOR_QUESTIONNAIRE_EVALUATION = "wait_for_questionnaire_evaluation"
    WAIT_TO_RETAKE_QUESTIONNAIRE = "wait_to_retake_questionnaire"
    WAIT_FOR_EVENT_TO_OPEN = "wait_for_event_to_open"
    JOIN_WAITLIST = "join_waitlist"
    WAIT_FOR_OPEN_SPOT = "wait_for_open_spot"
    PURCHASE_TICKET = "purchase_ticket"
    RSVP = "rsvp"
    UPGRADE_MEMBERSHIP = "upgrade_membership"
    CHOOSE_ANOTHER_TIER = "choose_another_tier"
    REQUEST_WHITELIST = "request_whitelist"
    WAIT_FOR_WHITELIST_APPROVAL = "wait_for_whitelist_approval"
    COMPLETE_PROFILE = "complete_profile"


class Reasons(StrEnum):
    """Reasons why a user is not eligible for an event.

    Note: Strings are marked with _noop() for translation extraction.
    The actual translation happens in gates.py when using _(Reasons.XXX).
    """

    MEMBERS_ONLY = gettext_noop("Only members are allowed.")
    MEMBERSHIP_INACTIVE = gettext_noop("Your membership is not active.")
    MEMBERSHIP_APPLICATION_PENDING = gettext_noop("Your membership application is awaiting approval.")
    MEMBERSHIP_QUESTIONNAIRE_PENDING_REVIEW = gettext_noop("Your membership questionnaire is being reviewed.")
    REQUIRES_FULL_PROFILE = gettext_noop("Requires full profile.")
    EVENT_IS_FULL = gettext_noop("Event is full.")
    SPOTS_RESERVED_FOR_WAITLIST = gettext_noop("Spots are currently reserved for waitlist members.")
    ON_WAITLIST_WAITING_FOR_BATCH = gettext_noop("You are on the waitlist. Waiting for your turn.")
    SOLD_OUT = gettext_noop("Sold out")
    QUESTIONNAIRE_MISSING = gettext_noop("Questionnaire has not been filled.")
    QUESTIONNAIRE_FAILED = gettext_noop("Questionnaire evaluation was insufficient.")
    QUESTIONNAIRE_PENDING_REVIEW = gettext_noop("Waiting for questionnaire evaluation.")
    QUESTIONNAIRE_RETAKE_COOLDOWN = gettext_noop(
        "Questionnaire evaluation was insufficient. You can try again in {retry_on}."
    )
    REQUIRES_TICKET = gettext_noop("Requires a ticket.")
    MUST_RSVP = gettext_noop("Must RSVP")
    REQUIRES_INVITATION = gettext_noop("Requires invitation.")
    INVITATION_REQUEST_PENDING = gettext_noop("Your invitation request is pending approval.")
    INVITATION_REQUEST_REJECTED = gettext_noop("Your invitation request was rejected.")
    REQUIRES_PURCHASE = gettext_noop("Requires purchase.")
    NOTHING_TO_PURCHASE = gettext_noop("Nothing to purchase.")
    EVENT_IS_NOT_OPEN = gettext_noop("Event is not open.")
    EVENT_HAS_FINISHED = gettext_noop("Event has finished.")
    RSVP_DEADLINE_PASSED = gettext_noop("The RSVP deadline has passed.")
    APPLICATION_DEADLINE_PASSED = gettext_noop("The application deadline has passed.")
    NO_TICKETS_ON_SALE = gettext_noop("Tickets are not currently on sale.")
    SALES_PAUSED = gettext_noop("Ticket sales are paused.")
    MEMBERSHIP_TIER_REQUIRED = gettext_noop("This ticket tier requires a specific membership tier.")
    MEMBERS_EXCLUDED = gettext_noop("This ticket tier is not available to members.")
    BLACKLISTED = gettext_noop("You are not allowed to participate in this organization's events.")
    VERIFICATION_REQUIRED = gettext_noop("Additional verification required.")
    WHITELIST_PENDING = gettext_noop("Your verification request is pending approval.")
    WHITELIST_REJECTED = gettext_noop("Your verification request was rejected.")

    @property
    def code(self) -> ReasonCode:
        """The stable machine-readable code for this reason.

        Pairs with the translated ``reason`` string so API consumers can switch
        on a stable identifier instead of matching localized prose.
        """
        return ReasonCode[self.name]
