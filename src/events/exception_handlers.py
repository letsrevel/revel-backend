"""Events exception handlers.

Registered on the global ``NinjaExtraAPI`` from :meth:`events.apps.EventsConfig.ready`.
Each entry maps an events-specific exception to its HTTP status code, keeping
controllers free of try/except boilerplate.

Ninja Extra dispatches exceptions by MRO — most specific handler wins — so these
app-specific handlers take precedence over the generic ``ValidationError → 400``
global defined in :mod:`api.api`. The reusable handler factories and the
registration loop live in :mod:`common.exception_handlers`.
"""

import typing as t

from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from ninja.responses import Response
from ninja_extra.exceptions import PermissionDenied as NinjaPermissionDenied

from common.exception_handlers import (
    ExceptionHandler,
    make_simple_handler,
    make_static_handler,
    register_handlers,
)
from events.day_member_errors import (
    DayMemberCheckInError,
    DayMemberConfirmedError,
    DayMemberConfirmPersonError,
    DayMemberError,
    DayMemberLimitError,
)
from events.exceptions import (
    SUBSCRIPTION_AUTHORITY_REQUIRED_CODE,
    AlreadyMemberError,
    BillingInfoRequiredError,
    CheckboxError,
    CheckInWindowError,
    CloudflareAPIError,
    CountryComplianceError,
    CustomDomainConflictError,
    CustomDomainNotEnabledError,
    DuplicateDiscountCodeError,
    EventHasRSVPsError,
    EventHasTicketsError,
    EventRefundsStartedError,
    GuestActionError,
    GuestQuestionnaireError,
    InvalidPeriodError,
    InvalidResourceStateError,
    InvalidStripeWebhookSignatureError,
    InvalidZoneSelectionError,
    InvitationRequiredError,
    MembershipApprovalRefusedError,
    MembershipPaymentEditRefusedError,
    MembershipPolicyManageSubscriptionsOnlyError,
    MembershipTierInUseError,
    NothingToRefundError,
    OrganizationTokenGrantInvariantError,
    OrganizationTokenMembershipTierRequiredError,
    OrganizationTokenStaffGrantForbidden,
    OrgVisibilityBelowLiveEventsError,
    OrgVisibilityChangeNotPermittedError,
    OrgVisibilityErrorCode,
    OrgVisibilityTooLowError,
    OwnershipTransferErrorCode,
    PendingMembershipRequestExistsError,
    PotluckClaimNotEntitledError,
    PotluckItemAlreadyClaimedError,
    RefundInsufficientBalanceError,
    RevenueReportCadenceOwnerOnlyError,
    SeriesPassCoverageError,
    SeriesPassHasHoldersError,
    SeriesPassNotPurchasableError,
    SessionTotalMismatchError,
    StripeNotConnectedError,
    StripeRefundFailed,
    SubscriptionActivationPendingError,
    SubscriptionAuthorityRequiredError,
    SubscriptionPlanChangeRefusedError,
    SubscriptionTransferCollisionError,
    TicketAlreadyCancelledError,
    TicketTierHasTicketsError,
    TooManyItemsError,
)
from events.schema import (
    AlreadyMemberErrorSchema,
    CheckboxErrorSchema,
    CheckInWindowErrorSchema,
    GuestActionErrorSchema,
    GuestQuestionnaireErrorSchema,
    InvitationRequiredErrorSchema,
    MembershipApprovalRefusedSchema,
    MembershipPaymentEditRefusedSchema,
    OrgVisibilityBelowLiveEventsSchema,
    OrgVisibilityTooLowSchema,
    SubscriptionActivationPendingSchema,
    SubscriptionPlanChangeRefusedSchema,
)
from events.schema.day_member import DayMemberCheckInErrorSchema, DayMemberErrorSchema
from events.service.custom_domain_service import CUSTOM_DOMAIN_NOT_ENABLED_MESSAGE
from events.service.event_manager import UserIsIneligibleError
from events.service.membership_manager import MembershipApplicationIneligibleError
from events.service.organization_service import (
    GRANT_INVARIANT_MESSAGE,
    MEMBERSHIP_POLICY_MANAGE_SUBSCRIPTIONS_MESSAGE,
    MEMBERSHIP_TIER_REQUIRED_MESSAGE,
    REVENUE_CADENCE_OWNER_ONLY_MESSAGE,
    STAFF_GRANT_FORBIDDEN_MESSAGE,
)
from events.service.organization_service.ownership_transfer import OwnershipTransferError
from events.service.ticket_service import (
    BILLING_INFO_REQUIRED_MESSAGE,
    STRIPE_NOT_CONNECTED_MESSAGE,
    TICKET_ALREADY_CANCELLED_MESSAGE,
)


def handle_user_is_ineligible_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Handle a user is-ineligible error by returning the eligibility payload.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``UserIsIneligibleError`` carrying the eligibility report.

    Returns:
        Response: A 400 response whose body is the serialized eligibility payload.
    """
    return Response(status=400, data=t.cast(UserIsIneligibleError, exc).eligibility.model_dump(mode="json"))


def handle_membership_application_ineligible_error(
    request: HttpRequest, exc: Exception | t.Type[Exception]
) -> Response:
    """Render a membership-application ineligibility as its eligibility payload.

    Mirrors :func:`handle_user_is_ineligible_error`: the exception carries the
    failing :class:`MembershipEligibility`, which the frontend consumes the same
    way as a blocking ``/join-eligibility`` verdict.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``MembershipApplicationIneligibleError``.

    Returns:
        Response: A 400 response whose body is the serialized eligibility payload.
    """
    return Response(
        status=400,
        data=t.cast(MembershipApplicationIneligibleError, exc).eligibility.model_dump(mode="json"),
    )


def handle_subscription_activation_pending_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a paid-but-not-yet-activated subscribe attempt with a machine-readable code.

    The member already completed Stripe Checkout; only the activation webhooks
    are outstanding. The frontend cannot key on the translated ``detail``, so
    the body carries a stable ``code`` discriminator instead.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``SubscriptionActivationPendingError`` (carries no message).

    Returns:
        Response: A 409 response shaped like ``SubscriptionActivationPendingSchema``.
    """
    return Response(
        status=409,
        data=SubscriptionActivationPendingSchema(
            detail=str(
                _("Your payment went through. We're still confirming your subscription — check back in a moment.")
            )
        ).model_dump(),
    )


def handle_guest_action_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a guest RSVP/checkout refusal with a machine-readable ``code`` (#905).

    The frontend cannot key on the translated ``detail`` (localization rule), so
    the body carries the exception's stable ``code`` for it to branch on.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``GuestActionError`` subclass (bare-raised; carries its own message).

    Returns:
        Response: A 400 response shaped like ``GuestActionErrorSchema``.
    """
    error = t.cast(GuestActionError, exc)
    return Response(
        status=400,
        data=GuestActionErrorSchema(detail=str(error.message), code=error.code).model_dump(mode="json"),
    )


def handle_guest_questionnaire_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a refusal of the questionnaire answers of a guest with its ``code`` (#2118).

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``GuestQuestionnaireError`` subclass.

    Returns:
        Response: A 400 response shaped like ``GuestQuestionnaireErrorSchema``.
    """
    error = t.cast(GuestQuestionnaireError, exc)
    body = GuestQuestionnaireErrorSchema(
        detail=error.detail if error.detail is not None else str(error.message),
        code=error.code,
        questionnaire_id=error.questionnaire_id,
        questionnaire_name=error.questionnaire_name,
        event_name=error.event_name,
        event_slug=error.event_slug,
        organization_slug=error.organization_slug,
        event_token=error.event_token,
    )
    return Response(status=400, data=body.model_dump(mode="json"))


def handle_checkbox_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render refused checkbox answers with a ``code`` and the ids of the boxes (#2071).

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``CheckboxError`` subclass.

    Returns:
        Response: 400 or 409 (``status_code`` of the error), shaped like ``CheckboxErrorSchema``.
    """
    error = t.cast(CheckboxError, exc)
    body = CheckboxErrorSchema(detail=str(error.message), code=error.code, checkbox_ids=error.checkbox_ids)
    return Response(status=error.status_code, data=body.model_dump(mode="json"))


def make_day_member_handler(status: int) -> ExceptionHandler:
    """Build the handler of the refusals about the person of a ticket with ``status`` (#2072)."""

    def handler(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
        error = t.cast(DayMemberError, exc)
        body = DayMemberErrorSchema(detail=str(error), code=error.code, tier_id=error.tier_id, index=error.index)
        return Response(status=status, data=body.model_dump(mode="json"))

    return handler


def handle_day_member_check_in_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a check-in refusal about the person of a ticket as 409 (#2072).

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``DayMemberCheckInError`` subclass.

    Returns:
        Response: A body shaped like ``DayMemberCheckInErrorSchema``.
    """
    error = t.cast(DayMemberCheckInError, exc)
    body = DayMemberCheckInErrorSchema(detail=str(error), code=error.code)
    if isinstance(error, DayMemberConfirmPersonError):
        body.full_name = error.full_name
        body.organization_name = error.organization_name
        body.texts = error.texts
        body.banned = error.banned
    return Response(status=409, data=body.model_dump(mode="json"))


def handle_check_in_window_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a check-in refused for the window with a ``code`` and the window times.

    The door app offers "Check in anyway" (a retry with ``force=true``) off the ``code``.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``CheckInWindowError``.

    Returns:
        Response: A 400 response shaped like ``CheckInWindowErrorSchema``.
    """
    error = t.cast(CheckInWindowError, exc)
    return Response(
        status=400,
        data=CheckInWindowErrorSchema(
            detail=error.message,
            code=error.code,
            opens_at=error.opens_at,
            closes_at=error.closes_at,
            tier_name=error.tier_name,
        ).model_dump(mode="json"),
    )


def handle_membership_approval_refused_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a refused application approval with a machine-readable ``code`` and ``forceable`` flag.

    The frontend cannot key on the translated ``detail``, and needs to know whether
    a ``force=true`` retry would get past the refusal.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``MembershipApprovalRefusedError``.

    Returns:
        Response: A 400 response shaped like ``MembershipApprovalRefusedSchema``.
    """
    error = t.cast(MembershipApprovalRefusedError, exc)
    return Response(
        status=400,
        data=MembershipApprovalRefusedSchema(
            detail=error.message, code=error.code, forceable=error.forceable
        ).model_dump(mode="json"),
    )


def handle_membership_payment_edit_refused_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a refused payment edit/void with a machine-readable ``code``.

    The frontend cannot key on the translated ``detail``, so it branches on ``code``
    to explain why the action is unavailable.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``MembershipPaymentEditRefusedError``.

    Returns:
        Response: A 409 response shaped like ``MembershipPaymentEditRefusedSchema``.
    """
    error = t.cast(MembershipPaymentEditRefusedError, exc)
    return Response(
        status=409,
        data=MembershipPaymentEditRefusedSchema(detail=error.message, code=error.code).model_dump(mode="json"),
    )


def handle_subscription_plan_change_refused_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a refused staff plan change / manual tier edit with a machine-readable ``code``.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``SubscriptionPlanChangeRefusedError``.

    Returns:
        Response: A 409 response shaped like ``SubscriptionPlanChangeRefusedSchema``.
    """
    error = t.cast(SubscriptionPlanChangeRefusedError, exc)
    return Response(
        status=409,
        data=SubscriptionPlanChangeRefusedSchema(detail=error.message, code=error.code).model_dump(mode="json"),
    )


def handle_subscription_authority_required_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render the 403 for a register transition that needs the manage-subscriptions right.

    The ``detail`` equals a route-level permission denial. The added ``code`` lets the frontend tell
    this 403 from others (for example a banned applicant). Routes keep documenting 403 as ``ErrorDetail``.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``SubscriptionAuthorityRequiredError`` (unused).

    Returns:
        Response: A 403 response with ``detail`` and ``code``.
    """
    return Response(
        status=403,
        data={"detail": str(NinjaPermissionDenied.default_detail), "code": SUBSCRIPTION_AUTHORITY_REQUIRED_CODE},
    )


def handle_already_member_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render an already-a-member refusal with a machine-readable ``code``.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``AlreadyMemberError``.

    Returns:
        Response: A 400 response shaped like ``AlreadyMemberErrorSchema``.
    """
    return Response(
        status=400,
        data=AlreadyMemberErrorSchema(
            detail=str(_("You are already a member of this organization.")), code="already_member"
        ).model_dump(mode="json"),
    )


def handle_invitation_required_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render an invitation-required refusal with a machine-readable ``code``.

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``InvitationRequiredError``.

    Returns:
        Response: A 400 response shaped like ``InvitationRequiredErrorSchema``.
    """
    return Response(
        status=400,
        data=InvitationRequiredErrorSchema(
            detail=str(_("This account has no connection to the organization yet. Invite them first.")),
            code="invitation_required",
        ).model_dump(mode="json"),
    )


def handle_ownership_transfer_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a refused ownership transfer step as ``{"detail", "code"}`` (#1668).

    ``forbidden`` is a 403; every other refusal is a 400. The frontend branches on ``code``.
    """
    error = t.cast(OwnershipTransferError, exc)
    return Response(
        status=403 if error.code == OwnershipTransferErrorCode.FORBIDDEN else 400,
        data={"detail": str(error), "code": error.code},
    )


def handle_org_visibility_too_low_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render "the event needs a more visible org" with the minimum and the values a retry may send (#1882).

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``OrgVisibilityTooLowError``.

    Returns:
        Response: A 409 response shaped like ``OrgVisibilityTooLowSchema``.
    """
    error = t.cast(OrgVisibilityTooLowError, exc)
    body = OrgVisibilityTooLowSchema(
        detail=str(
            _("This event needs the organization to be at least {required}. Choose a visibility for the organization.")
        ).format(required=error.required_min),
        code=OrgVisibilityErrorCode.TOO_LOW,
        required_min=error.required_min,
        current=error.current,
        allowed=error.allowed,
        can_change_org=error.can_change_org,
    )
    return Response(status=409, data=body.model_dump(mode="json"))


def handle_org_visibility_change_not_permitted_error(
    request: HttpRequest, exc: Exception | t.Type[Exception]
) -> Response:
    """Render a refused ``org_visibility``: only someone who may edit the org settings can change it (#1882).

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``OrgVisibilityChangeNotPermittedError``.

    Returns:
        Response: A 403 response ``{detail, code}`` (declared as the global ``ErrorDetail``).
    """
    return Response(
        status=403,
        data={
            "detail": str(_("Only someone who can edit the organization settings can change its visibility.")),
            "code": OrgVisibilityErrorCode.CHANGE_NOT_PERMITTED.value,
        },
    )


def handle_org_visibility_below_live_events_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a refused org-visibility lowering with the minimum and the number of blocking events (#1882).

    Args:
        request: The current HTTP request (unused; required by the handler signature).
        exc: The raised ``OrgVisibilityBelowLiveEventsError``.

    Returns:
        Response: A 409 response shaped like ``OrgVisibilityBelowLiveEventsSchema``.
    """
    error = t.cast(OrgVisibilityBelowLiveEventsError, exc)
    body = OrgVisibilityBelowLiveEventsSchema(
        detail=str(
            _(
                "Live events of this organization need it to be at least {required}. "
                "Unpublish them or wait until they end before you lower the visibility."
            )
        ).format(required=error.required_min),
        code=OrgVisibilityErrorCode.BELOW_LIVE_EVENTS,
        required_min=error.required_min,
        blocking_events=error.blocking_events,
    )
    return Response(status=409, data=body.model_dump(mode="json"))


# Single source of truth for the exception → status mapping.
HANDLERS: dict[type[Exception], ExceptionHandler] = {
    OwnershipTransferError: handle_ownership_transfer_error,
    # Guest refusals the FE renders as CTAs → 400 with a stable ``code`` (#905).
    # MRO covers GuestAccountExistsError and GuestCartTooLargeError.
    GuestActionError: handle_guest_action_error,
    # The answers of a guest to admission questionnaires (#2118). MRO covers the subclasses.
    GuestQuestionnaireError: handle_guest_questionnaire_error,
    # The person of a ticket (#2072). MRO: the specific classes win over the 400 of the base class.
    DayMemberError: make_day_member_handler(400),
    DayMemberLimitError: make_day_member_handler(429),
    DayMemberConfirmedError: make_day_member_handler(409),
    DayMemberCheckInError: handle_day_member_check_in_error,
    # Refused checkbox answers → 400, or 409 when the boxes changed, with a ``code`` and the ids (#2071).
    CheckboxError: handle_checkbox_error,
    UserIsIneligibleError: handle_user_is_ineligible_error,
    CheckInWindowError: handle_check_in_window_error,
    MembershipApprovalRefusedError: handle_membership_approval_refused_error,
    MembershipApplicationIneligibleError: handle_membership_application_ineligible_error,
    MembershipPaymentEditRefusedError: handle_membership_payment_edit_refused_error,
    SubscriptionPlanChangeRefusedError: handle_subscription_plan_change_refused_error,
    # The org-visibility rule (#1882): structured 409s the frontend branches on by ``code``.
    OrgVisibilityTooLowError: handle_org_visibility_too_low_error,
    OrgVisibilityBelowLiveEventsError: handle_org_visibility_below_live_events_error,
    OrgVisibilityChangeNotPermittedError: handle_org_visibility_change_not_permitted_error,
    # Checkout already paid, activation webhooks in flight → 409 with a stable
    # ``code`` the frontend keys on (the translated ``detail`` is unmatchable).
    SubscriptionActivationPendingError: handle_subscription_activation_pending_error,
    # Same ``detail`` as a route-level permission denial, plus a stable ``code`` (#1970).
    SubscriptionAuthorityRequiredError: handle_subscription_authority_required_error,
    SubscriptionTransferCollisionError: make_static_handler(
        409, _("This account got a live subscription in the meantime; reload and try again.")
    ),
    TooManyItemsError: make_static_handler(400, _("You have created too many items.")),
    # Typed ``already_member`` code for the frontend (same ``detail`` as before).
    AlreadyMemberError: handle_already_member_error,
    InvitationRequiredError: handle_invitation_required_error,
    PendingMembershipRequestExistsError: make_static_handler(
        400, _("You have a pending membership request for this organization.")
    ),
    # EventResource.clean() invariant. NOTE: raised inside the model ``clean()``,
    # so ``Model.full_clean()`` re-wraps it as a *generic* Django ``ValidationError``
    # (subclass identity lost) and the global ``ValidationError`` handler answers
    # 400 ``{errors}`` instead. Registered here for future-proofing — it only wins
    # if the error is ever raised directly outside ``full_clean``. It carries a
    # ``ValidationError`` ``message_dict``, so render that content.
    InvalidResourceStateError: make_simple_handler(422),
    # Organization-token guards (formerly mapped via try/except in the tokens controller).
    OrganizationTokenStaffGrantForbidden: make_static_handler(403, STAFF_GRANT_FORBIDDEN_MESSAGE),
    OrganizationTokenGrantInvariantError: make_static_handler(422, GRANT_INVARIANT_MESSAGE),
    OrganizationTokenMembershipTierRequiredError: make_static_handler(422, MEMBERSHIP_TIER_REQUIRED_MESSAGE),
    # revenue_report_cadence is owner-only (financially sensitive); staff-grantable
    # edit_organization must not reach it → 403.
    RevenueReportCadenceOwnerOnlyError: make_static_handler(403, REVENUE_CADENCE_OWNER_ONLY_MESSAGE),
    # Custom-domain requesting, viewing, refreshing and activating are gated by the platform kill switch
    # (custom_domain_enabled) → 403.
    CustomDomainNotEnabledError: make_static_handler(403, CUSTOM_DOMAIN_NOT_ENABLED_MESSAGE),
    # Custom-domain request collides with the org's live domain or a taken hostname → 409.
    CustomDomainConflictError: make_simple_handler(409),
    # Cloudflare for SaaS failed: a bad gateway, with the provider's detail kept in the logs only → 502.
    CloudflareAPIError: make_static_handler(
        502, _("We could not reach the domain provisioning service. Please try again later.")
    ),
    # membership subscription-policy fields belong to the manage_subscriptions domain;
    # staff with only edit_organization must not change them via the org-edit endpoint → 403.
    MembershipPolicyManageSubscriptionsOnlyError: make_static_handler(
        403, MEMBERSHIP_POLICY_MANAGE_SUBSCRIPTIONS_MESSAGE
    ),
    # Ticket/tier guards (formerly mapped via try/except in the tickets controller).
    TicketAlreadyCancelledError: make_static_handler(409, TICKET_ALREADY_CANCELLED_MESSAGE),
    StripeNotConnectedError: make_static_handler(400, STRIPE_NOT_CONNECTED_MESSAGE),
    BillingInfoRequiredError: make_static_handler(422, BILLING_INFO_REQUIRED_MESSAGE),
    # Stripe webhook signature failures answer 403 — fail closed, no detail leak.
    InvalidStripeWebhookSignatureError: make_static_handler(403, _("Invalid Stripe signature")),
    # Duplicate discount code → 409 with a clear, translatable message instead of an opaque 500.
    DuplicateDiscountCodeError: make_static_handler(409, _("A discount code with this code already exists.")),
    # Best-available zone selection: a missing/unknown/foreign price category is bad
    # buyer input, and the message names the tier's sellable zones → 400.
    InvalidZoneSelectionError: make_simple_handler(400),
    # Mutually exclusive period selectors (month + quarter together) → 422.
    InvalidPeriodError: make_simple_handler(422),
    # Series pass enable-time coverage gate — bad input, so 400.
    SeriesPassCoverageError: make_simple_handler(400),
    # Series pass exists but can't be purchased right now (sold out, sales window, etc.) → 409.
    SeriesPassNotPurchasableError: make_simple_handler(409),
    # Deleting a pass / removing tier-link coverage would strand a non-cancelled holder → 409.
    SeriesPassHasHoldersError: make_simple_handler(409),
    # Deleting a membership tier would drop a protected application or subscription → 409.
    MembershipTierInUseError: make_simple_handler(409),
    # Deleting a ticket tier would remove sold tickets and their payments → 409 (#1776).
    TicketTierHasTicketsError: make_simple_handler(409),
    # Deleting an event or a series would remove sold tickets and their payments → 409 (#1784).
    EventHasTicketsError: make_simple_handler(409),
    # Deleting an upcoming event would remove YES or MAYBE RSVPs → 409 (#1817).
    EventHasRSVPsError: make_simple_handler(409),
    # Another user holds the potluck item → 400. Static, so the holder is never named (#1829).
    PotluckItemAlreadyClaimedError: make_static_handler(400, _("This item is already claimed.")),
    # The claim's re-check under lock found no attending ticket, YES RSVP or organizer role → 403.
    PotluckClaimNotEntitledError: make_static_handler(
        403, _("You need an attending ticket or a YES RSVP for this event to claim potluck items.")
    ),
    # Books-vs-charge invariant breach (#739): a bug on our side, and one we must never
    # paper over — 500, with a generic message so the amounts stay in the logs only.
    SessionTotalMismatchError: make_static_handler(500, _("Payment processing failed. Please try again later.")),
    # Organizer refunds (#865): Stripe declined for lack of connected-account funds → 402.
    RefundInsufficientBalanceError: make_static_handler(
        402, _("Refund declined: the Stripe account balance is insufficient. Top it up and retry.")
    ),
    # Nothing refundable on this payment (already fully refunded / not an online payment) → 409.
    NothingToRefundError: make_simple_handler(409),
    # Bulk refunds already ran — the event can no longer be un-cancelled → 409.
    EventRefundsStartedError: make_static_handler(
        409, _("Ticket refunds have started for this event; it can no longer be un-cancelled.")
    ),
    # Stripe refund API failure → 502 (mirrors the public cancel endpoint's mapping).
    StripeRefundFailed: make_simple_handler(502),
    # Action unavailable in the organizer's country (EU layer 1, #1057-#1067) → 422,
    # carrying the translated, country-specific explanation.
    CountryComplianceError: make_simple_handler(422),
}


def register() -> None:
    """Install events exception handlers on the global Ninja API.

    Called from :meth:`events.apps.EventsConfig.ready`. Imports the global
    ``api`` lazily to avoid AppConfig import-cycle issues.
    """
    from api.api import api

    register_handlers(api, HANDLERS)
