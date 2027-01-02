# src/events/admin/__init__.py
"""Events admin module - split for maintainability.

Django autodiscover will import this module, which triggers registration
of all admin classes via the @admin.register decorators in submodules.
"""

# Import all admin modules to trigger @admin.register decorators
from events.admin.announcement import AnnouncementAdmin
from events.admin.attendee_invoice import AttendeeInvoiceAdmin, AttendeeInvoiceCreditNoteAdmin
from events.admin.blacklist import BlacklistAdmin, WhitelistRequestAdmin
from events.admin.bookmark import EventBookmarkAdmin
from events.admin.checkbox import CheckboxAcceptanceAdmin
from events.admin.day_member import DayMemberNoticeConfirmationAdmin, TicketDayMemberAdmin
from events.admin.discount_code import DiscountCodeAdmin
from events.admin.dispute import DisputeAdmin
from events.admin.event import (
    EventAdmin,
    EventInvitationAdmin,
    EventInvitationRequestAdmin,
    EventResourceAdmin,
    EventRSVPAdmin,
    EventSeriesAdmin,
    EventTokenAdmin,
    EventWaitListAdmin,
    PendingEventInvitationAdmin,
    PotluckItemAdmin,
)
from events.admin.follow import (
    EventSeriesFollowAdmin,
    OrganizationFollowAdmin,
)
from events.admin.invoice import (
    PlatformFeeCreditNoteAdmin,
    PlatformFeeInvoiceAdmin,
    PlatformFeeRecordAdmin,
)
from events.admin.membership import (
    MembershipTierAdmin,
    OrganizationMemberAdmin,
    OrganizationMembershipRequestAdmin,
    OrganizationStaffAdmin,
)
from events.admin.membership_record import MembershipRecordAdmin
from events.admin.nudge import OrganizationNudgeAdmin
from events.admin.organization import (
    OrganizationAdmin,
    OrganizationContactMessageAdmin,
    OrganizationQuestionnaireAdmin,
    OrganizationTokenAdmin,
)
from events.admin.organization_domain import OrganizationDomainAdmin
from events.admin.ownership_transfer import OrganizationOwnershipTransferAdmin
from events.admin.preferences import (
    AttendeeVisibilityFlagAdmin,
    GeneralUserPreferencesAdmin,
)
from events.admin.questionnaire import EventQuestionnaireSubmissionAdmin
from events.admin.reserved_slug_token import ReservedSlugTokenAdmin
from events.admin.series_pass import (
    HeldSeriesPassAdmin,
    SeriesPassAdmin,
    SeriesPassTierLinkAdmin,
)
from events.admin.stripe_webhook_event import StripeWebhookEventAdmin
from events.admin.subscription import (
    MembershipPaymentAdmin,
    MembershipSubscriptionAdmin,
    MembershipSubscriptionPlanAdmin,
)
from events.admin.ticket import (
    PaymentAdmin,
    TicketAdmin,
    TicketTierAdmin,
)
from events.admin.user_note import OrganizationUserNoteAdmin
from events.admin.venue import (
    VenueAdmin,
    VenueSeatAdmin,
    VenueSectorAdmin,
)
from events.admin.waitlist_offer import WaitlistOfferAdmin

__all__ = [
    # Announcement
    "AnnouncementAdmin",
    # Checkboxes
    "CheckboxAcceptanceAdmin",
    # Day memberships for other people
    "DayMemberNoticeConfirmationAdmin",
    "TicketDayMemberAdmin",
    # Organization
    "OrganizationAdmin",
    "OrganizationQuestionnaireAdmin",
    "OrganizationContactMessageAdmin",
    "MembershipRecordAdmin",
    "MembershipTierAdmin",
    "OrganizationStaffAdmin",
    "OrganizationMemberAdmin",
    "OrganizationMembershipRequestAdmin",
    "OrganizationTokenAdmin",
    "OrganizationDomainAdmin",
    "OrganizationOwnershipTransferAdmin",
    # Follows
    "OrganizationFollowAdmin",
    "EventSeriesFollowAdmin",
    # Nudges
    "OrganizationNudgeAdmin",
    "OrganizationUserNoteAdmin",
    # Questionnaire join
    "EventQuestionnaireSubmissionAdmin",
    # Event
    "EventAdmin",
    "EventSeriesAdmin",
    "EventInvitationAdmin",
    "EventRSVPAdmin",
    "PendingEventInvitationAdmin",
    "EventTokenAdmin",
    "EventInvitationRequestAdmin",
    "EventWaitListAdmin",
    "EventBookmarkAdmin",
    "WaitlistOfferAdmin",
    "PotluckItemAdmin",
    "EventResourceAdmin",
    # Venue
    "VenueAdmin",
    "VenueSectorAdmin",
    "VenueSeatAdmin",
    # Ticket
    "TicketTierAdmin",
    "TicketAdmin",
    "PaymentAdmin",
    # Preferences
    "GeneralUserPreferencesAdmin",
    "AttendeeVisibilityFlagAdmin",
    # Invoice
    "AttendeeInvoiceAdmin",
    "AttendeeInvoiceCreditNoteAdmin",
    "PlatformFeeInvoiceAdmin",
    "PlatformFeeCreditNoteAdmin",
    "PlatformFeeRecordAdmin",
    # Blacklist
    "BlacklistAdmin",
    "WhitelistRequestAdmin",
    # Discount
    "DiscountCodeAdmin",
    "DisputeAdmin",
    # Reserved slugs
    "ReservedSlugTokenAdmin",
    # Series passes
    "SeriesPassAdmin",
    "SeriesPassTierLinkAdmin",
    "HeldSeriesPassAdmin",
    # Subscriptions
    "MembershipPaymentAdmin",
    "MembershipSubscriptionAdmin",
    "MembershipSubscriptionPlanAdmin",
    # Stripe webhooks
    "StripeWebhookEventAdmin",
]
