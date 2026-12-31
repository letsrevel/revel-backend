import enum
import typing as t
from datetime import datetime
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

if t.TYPE_CHECKING:
    from django_stubs_ext import StrPromise

    from events.models import Organization
    from events.models.checkbox import CheckboxAnswer


class InvalidResourceStateError(DjangoValidationError):
    """Raised when an EventResource has an invalid combination of fields for its type."""


class GuestEmailConfirmationRequired(Exception):
    """Signal from ``BatchTicketService.create_batch``: this guest cart must be confirmed by email first (#1430).

    Raised inside the checkout's atomic block, so every write the attempt made rolls back. Internal: the guest
    checkout turns it into the ordinary "check your email" response; it never reaches a client.
    """

    def __init__(self, checkbox_answers: list["CheckboxAnswer"]) -> None:
        """Carry the checkbox entries (#2071), checked under the row locks, for the confirmation token."""
        self.checkbox_answers = checkbox_answers
        super().__init__()


class AlreadyMemberError(Exception):
    """Raised when a user is already a member of an organization."""


class InvitationRequiredError(Exception):
    """Raised when staff act on an account that has no connection to the organization yet."""


class PendingMembershipRequestExistsError(Exception):
    """Raised when a pending membership request already exists for a user and organization."""


class TooManyItemsError(Exception):
    """Raised when too many PotluckItems are created."""


class OrganizationTokenStaffGrantForbidden(Exception):
    """Raised when a non-owner attempts to manage a staff-granting organization token."""


class OrganizationTokenGrantInvariantError(Exception):
    """Raised when an organization-token update would leave both grants disabled."""


class OrganizationTokenMembershipTierRequiredError(Exception):
    """Raised when an organization-token update would leave ``grants_membership=True`` with no ``membership_tier``."""


class RevenueReportCadenceOwnerOnlyError(Exception):
    """Raised when a non-owner attempts to change an organization's ``revenue_report_cadence``."""


class MembershipPolicyManageSubscriptionsOnlyError(Exception):
    """Raised when a staffer lacking ``manage_subscriptions`` attempts to change membership subscription policy."""


class CustomDomainNotEnabledError(Exception):
    """Raised when a custom-domain operation hits an organization the platform has not enabled for it.

    The ``custom_domain_enabled`` kill switch gates requesting, viewing, refreshing and activating a
    domain (and resolving / advertising an already-active one).
    """


class CustomDomainConflictError(Exception):
    """Raised when a custom-domain request collides with an existing domain (org already has one, or hostname taken)."""


class CloudflareAPIError(Exception):
    """Raised when the Cloudflare Custom Hostnames API fails.

    Covers a transport error, a non-2xx status, ``success: false``, a body that is not JSON, and a
    result that is missing or has an unexpected shape.

    Attributes:
        status_code: The HTTP status of the response, or ``None`` when no response was received.
        error_codes: Cloudflare error codes from the response body (e.g. ``1406`` for a duplicate hostname).
        hostname_id: The id of a custom hostname that exists at Cloudflare even though the call failed
            (a create whose result could not be parsed), so the caller can clean it up; else ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_codes: tuple[int, ...] = (),
        hostname_id: str | None = None,
    ) -> None:
        """Store the response status, Cloudflare error codes and any orphaned hostname id with the message."""
        super().__init__(message)
        self.status_code = status_code
        self.error_codes = error_codes
        self.hostname_id = hostname_id


class TicketAlreadyCancelledError(Exception):
    """Raised when attempting to cancel/refund a ticket that is already in CANCELLED state."""


class StripeNotConnectedError(Exception):
    """Raised when an online-payment tier cannot be created/updated because the org has no Stripe Connect."""


class BillingInfoRequiredError(Exception):
    """Raised when an online-payment tier with platform fees lacks the organization's billing info."""


class InvalidStripeWebhookSignatureError(Exception):
    """Raised when no configured webhook secret verifies the Stripe-Signature header."""


class SessionTotalMismatchError(Exception):
    """Raised when a Stripe checkout session's total disagrees with ``sum(Payment.amount)``.

    A money invariant, not a warning: since a batch's Payment rows can carry
    different amounts (#739), "what Stripe charges" and "what our books record" are
    two independently-computed numbers. If they diverge, the books permanently
    disagree with the charge and the platform fee lands on the wrong total, so both
    the session-creation and the webhook-confirm path refuse to proceed.
    """


class DuplicateDiscountCodeError(Exception):
    """Raised when creating a discount code whose ``(organization, code)`` pair already exists."""


class InvalidPeriodError(Exception):
    """Raised when month and quarter period filters are combined."""


class SeriesPassCoverageError(Exception):
    """Raised when a series/event cannot carry a series pass (enable-time gate)."""


class SeriesPassNotPurchasableError(Exception):
    """Raised when a series pass cannot be purchased right now."""


class InvalidZoneSelectionError(Exception):
    """Raised when the requested best-available zone (price category) is not selectable on this tier.

    Carries a buyer-facing message naming the tier's sellable zones — see
    :func:`events.service.seating.pick.resolve_requested_zone`, the single
    authority for the rule.
    """


class SeriesPassHasHoldersError(Exception):
    """Raised when deleting a SeriesPass or removing tier-link coverage would strand non-cancelled holders."""


class TicketTierHasTicketsError(Exception):
    """Raised when deleting a TicketTier would remove tickets other than PENDING ones, and their payments (#1776)."""


class EventHasTicketsError(Exception):
    """Raised when deleting an event or a series would remove tickets other than PENDING ones (#1784)."""


class EventHasRSVPsError(Exception):
    """Raised when deleting an upcoming event would remove YES or MAYBE RSVPs (#1817)."""


class PotluckClaimNotEntitledError(Exception):
    """Raised when a claim's re-check under lock finds the user no longer entitled (#1829 review)."""


class PotluckItemAlreadyClaimedError(Exception):
    """Raised when a user claims a potluck item that another user holds (#1829)."""


class MembershipTierInUseError(Exception):
    """Raised when deleting a MembershipTier would drop protected membership applications or subscriptions."""


class SubscriptionActivationPendingError(Exception):
    """Raised when a subscribe attempt hits a PENDING row whose Checkout Session was already paid.

    Distinct from a plain duplicate-subscription refusal: the money is already
    taken and only the activation webhooks are outstanding, so the frontend
    must show a "confirming your subscription" state rather than an error. The
    handler renders a machine-readable ``code`` for exactly that reason — see
    :class:`events.schema.SubscriptionActivationPendingSchema`.
    """


class StripeRefundFailed(Exception):
    """Raised when a Stripe refund attempt fails after all internal retries.

    Attributes:
        detail: Human-readable description of the Stripe error.
    """

    def __init__(self, detail: str) -> None:
        """Initialize with the Stripe error detail string."""
        super().__init__(detail)
        self.detail = detail


class RefundInsufficientBalanceError(Exception):
    """Raised when Stripe declines a refund because the connected account balance is too low."""


class NothingToRefundError(Exception):
    """Raised when a refund is requested on a payment with no refundable amount remaining."""


class EventRefundsStartedError(Exception):
    """Raised on an un-cancel attempt after the bulk refund sweep already started."""


class CountryComplianceError(Exception):
    """Raised when an action is not available in the organizer's country (EU layer 1, #1057-#1067).

    Carries a translated, user-facing message — see :mod:`events.compliance`.
    """


class GuestActionErrorCode(str, enum.Enum):
    """Stable discriminators for guest RSVP/checkout refusals (#905).

    The frontend branches on these to render a CTA ("Log in", "split your
    purchase") instead of echoing the translated ``detail``. Renaming a value is a
    breaking change; rewording the message is always safe.
    """

    ACCOUNT_EXISTS = "guest_account_exists"
    CART_TOO_LARGE = "guest_cart_too_large"
    CART_EXPIRED = "guest_cart_expired"


class GuestActionError(Exception):
    """Base for guest RSVP/checkout refusals rendered with a machine-readable ``code`` (#905).

    Subclasses are bare-raised; the handler renders ``message`` (lazy, so it is
    translated in the request's language) alongside ``code``.
    """

    code: t.ClassVar[GuestActionErrorCode]
    message: t.ClassVar["StrPromise"]


class GuestAccountExistsError(GuestActionError):
    """Raised when a guest action names an email that belongs to a non-guest account."""

    code = GuestActionErrorCode.ACCOUNT_EXISTS
    message = _("An account with this email already exists. Please log in.")


class GuestCartTooLargeError(GuestActionError):
    """Raised when a cart's guest-confirmation JWT would blow past the emailed-link URL budget."""

    code = GuestActionErrorCode.CART_TOO_LARGE
    message = _("Your cart is too large for guest checkout. Please log in or split your purchase.")


class GuestCartExpiredError(GuestActionError):
    """Raised when the emailed link of a stored cart (#2118) cannot give a ticket any more, also on a retry."""

    code = GuestActionErrorCode.CART_EXPIRED
    message = _("This link can no longer be used. Please order again.")


class GuestQuestionnaireErrorCode(str, enum.Enum):
    """Stable codes for a refusal. The frontend uses the code, not the translated ``detail``."""

    CLOSED = "guest_questionnaires_closed"
    DEADLINE = "guest_questionnaires_deadline_passed"
    EXPIRED = "guest_questionnaires_expired"
    REFUSED = "guest_questionnaire_refused"


class GuestQuestionnaireError(Exception):
    """Base for a refusal of the questionnaire answers of a guest (#2118)."""

    code: t.ClassVar[GuestQuestionnaireErrorCode]
    message: t.ClassVar["StrPromise"]

    def __init__(
        self,
        detail: str | None = None,
        *,
        questionnaire_id: UUID | None = None,
        questionnaire_name: str | None = None,
    ) -> None:
        """Carry an own translated text and the questionnaire that the refusal is about."""
        self.detail = detail
        self.questionnaire_id = questionnaire_id
        self.questionnaire_name = questionnaire_name
        # The confirm route sets these, so the page can link back to the event.
        self.event_name: str | None = None
        self.event_slug: str | None = None
        self.organization_slug: str | None = None
        # The invitation link of the request, so the page can open a private event. Never log it.
        self.event_token: str | None = None
        super().__init__()


class GuestQuestionnairesClosedError(GuestQuestionnaireError):
    """The event does not take the answers of guests now."""

    code = GuestQuestionnaireErrorCode.CLOSED
    message = _("Guests cannot answer the questionnaires of this event at this time.")


class GuestQuestionnaireDeadlineError(GuestQuestionnaireError):
    """The application deadline of the event has passed."""

    code = GuestQuestionnaireErrorCode.DEADLINE
    message = _("The application deadline has passed.")


class GuestQuestionnaireExpiredError(GuestQuestionnaireError):
    """The answers behind a confirmation link are gone."""

    code = GuestQuestionnaireErrorCode.EXPIRED
    message = _("This link has expired. Please send your answers again.")


class GuestQuestionnaireRefusedError(GuestQuestionnaireError):
    """One questionnaire does not take these answers. ``detail`` says why."""

    code = GuestQuestionnaireErrorCode.REFUSED
    message = _("Questionnaire not found for this event.")


class CheckboxErrorCode(str, enum.Enum):
    """Stable discriminators for refused checkbox answers (#2071). Renaming a value is a breaking change."""

    REQUIRED = "checkbox_required"
    DUPLICATE = "checkbox_duplicate"
    CHANGED = "checkbox_changed"


class CheckboxError(Exception):
    """Base for a purchase or RSVP refused because of its checkbox answers.

    The handler renders ``message`` (lazy, so it is in the request's language), ``code`` and the ids.
    """

    code: t.ClassVar[CheckboxErrorCode]
    message: t.ClassVar["StrPromise"]
    status_code: t.ClassVar[int] = 400

    def __init__(self, checkbox_ids: t.Iterable[UUID]) -> None:
        """Store the ids of the boxes concerned."""
        self.checkbox_ids = list(checkbox_ids)
        super().__init__(self.code.value)


class CheckboxRequiredError(CheckboxError):
    """A required box is missing or not accepted."""

    code = CheckboxErrorCode.REQUIRED
    message = _("Please accept all required checkboxes.")


class CheckboxDuplicateError(CheckboxError):
    """The same id was sent twice in one list."""

    code = CheckboxErrorCode.DUPLICATE
    message = _("A checkbox was sent more than once.")


class CheckboxChangedError(CheckboxError):
    """An id is not current: the box was edited or removed."""

    code = CheckboxErrorCode.CHANGED
    message = _("The checkboxes have changed. Please load the page again and check them.")
    status_code = 409


class MembershipApprovalRefusalCode(str, enum.Enum):
    """Stable discriminators for staff approval refusals on a membership application.

    The frontend branches on these (the translated ``detail`` is unmatchable) to
    decide whether to offer a "force approval" retry. Renaming a value is a
    breaking change; rewording the message is always safe.
    """

    SUBSCRIPTION_ACTIVE = "subscription_active"
    MEMBERSHIP_PAUSED = "membership_paused"
    LINK_PAID_APPLICATION = "link_paid_application"
    LINK_FUTURE_DATED = "link_future_dated"
    LINK_UNAVAILABLE = "link_unavailable"
    APPLICANT_HAS_ENTRY = "applicant_has_entry"
    APPLICANT_ALREADY_MEMBER = "applicant_already_member"


#: Refusals a ``force=true`` retry gets past; every other code is refused regardless of ``force``.
FORCEABLE_APPROVAL_REFUSALS: frozenset[MembershipApprovalRefusalCode] = frozenset(
    {MembershipApprovalRefusalCode.SUBSCRIPTION_ACTIVE, MembershipApprovalRefusalCode.MEMBERSHIP_PAUSED}
)


class MembershipApprovalRefusedError(Exception):
    """Raised when approving an application is refused with a machine-readable ``code`` (400).

    Rendered as :class:`events.schema.MembershipApprovalRefusedSchema`.
    """

    def __init__(self, code: MembershipApprovalRefusalCode, message: str) -> None:
        """Store the refusal ``code`` and its translated ``message``; ``forceable`` is derived from the code."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.forceable = code in FORCEABLE_APPROVAL_REFUSALS


class MembershipPaymentEditRefusalCode(str, enum.Enum):
    """Stable discriminators for refused edits/voids of a manual membership payment (409).

    The frontend branches on these (the translated ``detail`` is unmatchable) to
    explain why the action is unavailable. Renaming a value is a breaking change;
    rewording the message is always safe.
    """

    PAYMENT_ONLINE = "payment_online"
    PAYMENT_REFUNDED = "payment_refunded"
    PAYMENT_VOIDED = "payment_voided"
    PAYMENT_NOT_LATEST = "payment_not_latest"
    SUBSCRIPTION_TERMINAL = "subscription_terminal"


class MembershipPaymentEditRefusedError(Exception):
    """Raised when editing or voiding a membership payment is refused (409) with a ``code``.

    Rendered as :class:`events.schema.MembershipPaymentEditRefusedSchema`.
    """

    def __init__(self, code: MembershipPaymentEditRefusalCode, message: str) -> None:
        """Store the refusal ``code`` and its translated ``message``."""
        super().__init__(message)
        self.code = code
        self.message = message


class SubscriptionPlanChangeRefusalCode(str, enum.Enum):
    """Stable discriminators for refused staff plan changes / tier edits on a subscribed member (409).

    The frontend branches on these (the translated ``detail`` is unmatchable).
    Renaming a value is a breaking change; rewording the message is always safe.
    """

    TIER_FOLLOWS_SUBSCRIPTION = "tier_follows_subscription"
    PLAN_CHANGE_ONLINE = "plan_change_online"
    SUBSCRIPTION_TERMINAL = "subscription_terminal"
    SUBSCRIPTION_PAUSED = "subscription_paused"
    PLAN_UNCHANGED = "plan_unchanged"
    PLAN_ARCHIVED = "plan_archived"
    PLAN_PAYMENT_METHOD_MISMATCH = "plan_payment_method_mismatch"
    PLAN_CURRENCY_MISMATCH = "plan_currency_mismatch"


class SubscriptionPlanChangeRefusedError(Exception):
    """Raised when a staff plan change or a manual tier edit is refused (409) with a ``code``.

    Rendered as :class:`events.schema.SubscriptionPlanChangeRefusedSchema`.
    """

    def __init__(self, code: SubscriptionPlanChangeRefusalCode, message: str) -> None:
        """Store the refusal ``code`` and its translated ``message``."""
        super().__init__(message)
        self.code = code
        self.message = message


class OwnershipTransferErrorCode(enum.StrEnum):
    """Stable ``code`` of a refused ownership transfer step (#1668). The frontend switches on it.

    ``recipient_gone``, ``owner_changed`` and ``email_changed`` end a transfer at completion (beat task);
    ``reason_required`` and ``owner_changed`` also refuse the admin action. They do not reach the API.
    """

    INVALID_TOKEN = "invalid_token"
    ACKNOWLEDGEMENT_REQUIRED = "acknowledgement_required"
    EMAIL_MISMATCH = "email_mismatch"
    ALREADY_OWNER = "already_owner"
    PASSWORD_REQUIRED = "password_required"
    INVALID_PASSWORD = "invalid_password"
    INVALID_OTP = "invalid_otp"
    RECENTLY_CHANGED = "recently_changed"
    ALREADY_OPEN = "already_open"
    CANNOT_OWN = "cannot_own"
    BANNED = "banned"
    FORBIDDEN = "forbidden"
    REASON_REQUIRED = "reason_required"
    OWNER_CHANGED = "owner_changed"
    RECIPIENT_GONE = "recipient_gone"
    EMAIL_CHANGED = "email_changed"


class OrgVisibilityErrorCode(enum.StrEnum):
    """Stable ``code`` of a refused change that conflicts with the org-visibility rule (#1882).

    The frontend branches on it; the translated ``detail`` must never be matched on.
    """

    TOO_LOW = "org_visibility_too_low"
    BELOW_LIVE_EVENTS = "org_visibility_below_live_events"
    CHANGE_NOT_PERMITTED = "org_visibility_change_not_permitted"


class OrgVisibilityTooLowError(Exception):
    """An event would go live in an org that is less visible than the event needs (409).

    The request may carry ``org_visibility`` (one of ``allowed``) to raise the org in the same transaction.
    Rendered as :class:`events.schema.OrgVisibilityTooLowSchema`.
    """

    def __init__(
        self,
        required_min: "Organization.Visibility",
        current: "Organization.Visibility",
        allowed: "list[Organization.Visibility]",
        can_change_org: bool,
    ) -> None:
        """Store the minimum, the org's current visibility, the values a retry may send and who may send them."""
        super().__init__(required_min)
        self.required_min = required_min
        self.current = current
        self.allowed = allowed
        self.can_change_org = can_change_org


class OrgVisibilityChangeNotPermittedError(Exception):
    """The request carries ``org_visibility``, but the requester may not edit the org settings (403)."""


class OrgVisibilityBelowLiveEventsError(Exception):
    """Lowering the org visibility would hide live events that have not ended (409).

    Rendered as :class:`events.schema.OrgVisibilityBelowLiveEventsSchema`.
    """

    def __init__(self, required_min: "Organization.Visibility", blocking_events: int) -> None:
        """Store the minimum the live events need and how many events block the change."""
        super().__init__(required_min)
        self.required_min = required_min
        self.blocking_events = blocking_events


class SubscriptionTransferCollisionError(Exception):
    """A register transfer would give the account a second live subscription (#1950). Mapped to HTTP 409."""


SUBSCRIPTION_AUTHORITY_REQUIRED_CODE = "subscription_authority_required"
"""Stable ``code`` of the 403 for :class:`SubscriptionAuthorityRequiredError`. Renaming it is a breaking change."""


class SubscriptionAuthorityRequiredError(Exception):
    """A live register subscription would be cancelled or moved and the right to do so is missing (#1950).

    Raised by the service on the locked rows. Mapped to HTTP 403 with the ``detail`` of a route-level denial
    plus ``code`` = :data:`SUBSCRIPTION_AUTHORITY_REQUIRED_CODE`, so the frontend can tell it from other 403s (#1970).
    """


class CheckInWindowCode(str, enum.Enum):
    """Stable discriminators for a check-in refused because ``now`` is outside the window (400).

    The frontend branches on these to offer "Check in anyway" (a retry with ``force=true``).
    Renaming a value is a breaking change; rewording the message is always safe.
    """

    NOT_OPEN = "check_in_not_open"
    CLOSED = "check_in_closed"


class CheckInWindowError(Exception):
    """Raised when a check-in is outside the tier's window and ``force`` is not set (400).

    Rendered as :class:`events.schema.CheckInWindowErrorSchema`.
    """

    def __init__(
        self,
        code: CheckInWindowCode,
        message: str,
        opens_at: datetime,
        closes_at: datetime,
        tier_name: str | None = None,
    ) -> None:
        """Store the ``code``, the translated ``message``, the window and the tier name (set for a tier window)."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.opens_at = opens_at
        self.closes_at = closes_at
        self.tier_name = tier_name


class EventCopyConflictError(HttpError):
    """A row that an event copy links was deleted at the same time (#1858, #1867). Raise it with status 409.

    A class of its own so that the series generation task can retry it: the next copy no longer has the link.
    """
