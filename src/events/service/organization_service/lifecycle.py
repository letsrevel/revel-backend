"""Organization lifecycle: creation and editing of the organization entity itself."""

import typing as t
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from pydantic import ValidationError as PydanticValidationError

from accounts.models import RevelUser
from events import schema
from events.exceptions import MembershipPolicyManageSubscriptionsOnlyError, RevenueReportCadenceOwnerOnlyError
from events.models import Event, EventSeries, Organization, SeriesPass, Ticket, TicketAttribution, TicketTier
from events.service import permission_snapshot
from events.service.organization_service.contact import (
    create_and_send_contact_email_verification,
    validate_contact_method,
)
from events.service.pending_checkout import lock_for_cascade_delete
from events.service.sold_ticket_guard import ORGANIZATION_HAS_TICKETS_MESSAGE, refuse_delete_with_sold_tickets
from events.utils.brand_theme import BrandTheme, derive_brand_theme
from events.utils.branding import OrganizationBranding
from events.utils.reserved_slug_tokens import find_reserved_token
from webhooks.service.destinations import lock_organization_destinations

# Canned message for the revenue-report-cadence owner-only guard. Co-located with
# the service that raises ``RevenueReportCadenceOwnerOnlyError`` so the per-app
# exception handlers render an identical, translatable ``{"detail": ...}`` body.
REVENUE_CADENCE_OWNER_ONLY_MESSAGE = _("Only the organization owner can change the revenue report cadence.")

# Same pattern for the membership subscription-policy guard: those fields belong to the
# subscription domain (gated by ``manage_subscriptions``), so staff with only
# ``edit_organization`` must not change them through the org-edit endpoint.
MEMBERSHIP_POLICY_MANAGE_SUBSCRIPTIONS_MESSAGE = _(
    "Only staff who can manage subscriptions can change the membership subscription policy."
)

# Subscription-policy fields on ``OrganizationEditSchema`` guarded by ``manage_subscriptions``.
_MEMBERSHIP_POLICY_FIELDS = (
    "membership_grace_period_days",
    "membership_subscription_revival_window_days",
    "membership_refund_policy",
    "membership_payment_instructions",
)


def locked_owner_id(organization_id: UUID) -> UUID:
    """The owner, read under the organization row lock (held until the caller's transaction ends).

    An ownership transfer locks the same row before it changes the owner and resets staff rows and staff links. So
    an owner-only change is either written before the transfer (which then cleans it up), or refused here (#1668).

    Raises:
        Http404: The organization was deleted.
    """
    owner_id: UUID | None = (
        Organization.objects.select_for_update(no_key=True)
        .filter(pk=organization_id)
        .values_list("owner_id", flat=True)
        .first()
    )
    if owner_id is None:  # the organization was deleted after the caller read it (#1701)
        raise Http404
    return owner_id


def lock_user_and_check_can_own(user: RevelUser) -> RevelUser:
    """Lock the user's row (``FOR NO KEY UPDATE``) and refuse when the user may not own one more organization.

    A user owns at most one organization; superusers are exempt (#1669). Organization creation uses it. The ownership
    transfer (#1668) takes the same user-row lock through ``lock_users`` and runs its own ``check_recipient``, so two
    paths that make the user an owner cannot both pass their check. Call it inside a transaction, before any
    ``Organization`` row lock: the lock order is the user row, then the organization.

    Args:
        user: The user who is to become an owner.

    Returns:
        The locked user row, read fresh from the database.

    Raises:
        HttpError: 403 if the account is erased, deleted (#1701) or waits for its deletion; 400 if the user is not a
            superuser and already owns an organization.
    """
    locked = RevelUser.objects.select_for_update(no_key=True).filter(pk=user.pk).first()
    if locked is None or locked.erased_at is not None or locked.deletion_requested_at is not None:
        # A deletion that committed while this call waited for the lock: an owner would block it (PROTECT).
        raise HttpError(403, str(_("This account is being deleted.")))
    if not locked.is_superuser and Organization.objects.filter(owner=locked).exists():
        raise HttpError(
            400, str(_("You already own an organization. Only one organization per user as owner is allowed."))
        )
    return locked


@transaction.atomic
def create_organization(
    owner: RevelUser,
    name: str,
    contact_email: str,
    description: str | None = None,
    city_id: int | None = None,
    address: str | None = None,
    location_maps_url: str | None = None,
    location_maps_embed: str | None = None,
    slug: str | None = None,
    attribution: TicketAttribution | None = None,
) -> Organization:
    """Create a new organization.

    Args:
        owner: The user who will own the organization
        name: The name of the organization
        contact_email: The contact email for the organization
        description: Optional description for the organization
        city_id: Optional city id for the organization
        address: Optional address for the organization
        location_maps_url: Optional shareable Google Maps URL
        location_maps_embed: Optional Google Maps embed URL for iframe
        slug: Optional explicit slug; when omitted the model derives one from the name.
        attribution: Sanitised campaign tags the owner arrived with (#1075).

    Returns:
        The created Organization instance

    Raises:
        HttpError: If the user already owns an organization and is not a superuser
    """
    if offending := find_reserved_token(name):
        raise HttpError(
            400,
            str(_('The name contains a reserved word: "%(token)s". Please choose a different name.'))
            % {"token": offending},
        )
    lock_user_and_check_can_own(owner)

    # Check if contact email matches user email and is verified
    contact_email_verified = False
    if contact_email.lower() == owner.email.lower() and owner.email_verified:
        contact_email_verified = True

    # Create the organization
    organization = Organization.objects.create(
        name=name,
        slug=slug or "",  # empty → the SluggedModel mixin derives it from the name
        owner=owner,
        description=description or "",
        contact_email=contact_email,
        contact_email_verified=contact_email_verified,
        visibility=Organization.Visibility.STAFF_ONLY,  # Default to staff only
        city_id=city_id,
        address=address,
        location_maps_url=location_maps_url,
        location_maps_embed=location_maps_embed,
        attribution=attribution,
    )

    # Send verification email if contact email is not auto-verified
    if not contact_email_verified:
        create_and_send_contact_email_verification(organization, contact_email, owner)

    # The FE navigates straight to the org admin layout, which 403s on a permission
    # map that lacks the new org — the cached map must not outlive this grant (#880).
    permission_snapshot.invalidate_my_permissions(owner.id)

    return organization


@transaction.atomic
def update_organization(
    organization: Organization,
    payload: schema.OrganizationEditSchema | schema.OrganizationProfileEditSchema,
    *,
    requester: RevelUser,
) -> Organization:
    """Update an organization's editable fields.

    Validates ``contact_method`` against the organization's verified-email state
    and ``revenue_report_cadence`` against the presence of ``billing_email``
    before persisting. Other fields are applied via ``update_db_instance``.

    ``revenue_report_cadence`` controls scheduled financial-report delivery and is
    owner-only, consistent with the owner-only org revenue endpoints. ``edit_organization``
    is staff-grantable, so a non-owner attempting to change the cadence is rejected here
    regardless of which permission got them to this endpoint.

    The membership subscription-policy fields (``membership_grace_period_days``,
    ``membership_refund_policy``) belong to the subscription domain, which is gated by
    ``manage_subscriptions`` everywhere else. A staffer with only ``edit_organization`` is
    rejected here if they try to change them, so the org-edit endpoint can't be used to
    bypass that permission. The owner implicitly holds every permission.

    A ``visibility`` below what the org's live, not-yet-ended events need raises
    ``OrgVisibilityBelowLiveEventsError`` (409, #1882).
    """
    from events.service import update_db_instance
    from events.service.org_visibility import check_org_lowering
    from events.service.organization_service.membership import validate_membership_questionnaire

    data = payload.model_dump(exclude_unset=True)
    if "visibility" in data:
        # Locks the org row first, so a concurrent publish is either counted or sees the new value (#1882).
        check_org_lowering(organization, data["visibility"])
    if "contact_method" in data:
        validate_contact_method(organization, Organization.ContactMethod(data["contact_method"]))

    # Validate the default membership questionnaire before save so a bad id yields a clean 400
    # (the model's clean() would otherwise 500 dereferencing a non-existent FK). NULL clears it.
    if data.get("default_membership_questionnaire_id"):
        locked_owner_id(organization.pk)  # only for its lock: the organization row before the questionnaire (#1867)
        validate_membership_questionnaire(organization, data["default_membership_questionnaire_id"])

    if (
        "revenue_report_cadence" in data
        and data["revenue_report_cadence"] != organization.revenue_report_cadence
        and organization.owner_id != requester.pk
    ):
        raise RevenueReportCadenceOwnerOnlyError

    changes_membership_policy = any(
        field in data and data[field] != getattr(organization, field) for field in _MEMBERSHIP_POLICY_FIELDS
    )
    if changes_membership_policy and not organization.has_org_permission(requester.pk, "manage_subscriptions"):
        raise MembershipPolicyManageSubscriptionsOnlyError

    # Apply cadence from payload (if present) before the billing_email check,
    # so the check reflects the intended post-save state.
    effective_cadence = data.get("revenue_report_cadence", organization.revenue_report_cadence)
    if effective_cadence != Organization.RevenueReportCadence.NONE and not organization.billing_email:
        raise ValidationError({"revenue_report_cadence": "A billing email is required to enable scheduled reports."})

    return update_db_instance(organization, payload)


# Fields only staff with ``view_organization_details`` see: the organization's financial identity.
_HIDDEN_NULL_FIELDS = ("stripe_account_id", "stripe_account_email")
_HIDDEN_BLANK_FIELDS = (
    "vat_id",
    "tax_registration_number",
    "billing_name",
    "billing_address",
    "billing_address_line1",
    "billing_address_line2",
    "billing_postal_code",
    "billing_city",
    "billing_subdivision",
    "billing_country_code",
    "billing_email",
)


def build_admin_detail(organization: Organization, requester: RevelUser) -> schema.OrganizationAdminDetailSchema:
    """Build the admin detail response for ``requester``.

    Requesters without ``view_organization_details`` get the financial identity fields blanked.
    The model is never changed. The owner and platform admins always see every field.
    """
    detail = schema.OrganizationAdminDetailSchema.from_orm(organization)
    if (
        requester.is_superuser
        or requester.is_staff
        or organization.has_org_permission(requester.pk, "view_organization_details")
    ):
        return detail
    hidden: dict[str, t.Any] = dict.fromkeys(_HIDDEN_NULL_FIELDS)
    hidden.update(dict.fromkeys(_HIDDEN_BLANK_FIELDS, ""))
    return detail.model_copy(update=hidden)


def update_branding(organization: Organization, branding: OrganizationBranding) -> Organization:
    """Replace an organization's branding with ``branding``.

    Replace semantics: keys the caller leaves unset fall back to their defaults, so ``{}``
    clears the branding. ``save()`` runs ``full_clean()``, which re-validates and normalizes
    the blob.

    Args:
        organization: The organization to update.
        branding: The full, already validated branding object.

    Returns:
        The updated organization.
    """
    organization.branding = branding.model_dump(mode="json")
    organization.save(update_fields=["branding", "updated_at"])
    return organization


def preview_brand_theme(primary: str | None, accent: str | None) -> BrandTheme | None:
    """Derive the per-mode theme for candidate colors without persisting anything.

    Colors go through the same validation as ``Organization.branding``; empty strings count
    as unset.

    Args:
        primary: Candidate ``#RRGGBB`` primary color.
        accent: Candidate ``#RRGGBB`` accent color.

    Returns:
        The derived theme, or ``None`` when no primary color is given.

    Raises:
        HttpError: 400 with the translated message if a color is not a valid hex value.
    """
    try:
        branding = OrganizationBranding(primary_color=primary or None, accent_color=accent or None)
    except PydanticValidationError as exc:
        raise HttpError(400, exc.errors()[0]["msg"]) from None
    return derive_brand_theme(branding.primary_color, branding.accent_color)


def delete_organization(organization: Organization) -> None:
    """Permanently delete an organization, refusing when one of its events has a sold ticket (#1797).

    The cascade also removes the PENDING tickets of its events, so their open Stripe Checkout sessions
    are expired after commit. The rows are locked in the global lock order first. The webhook destinations
    are locked last, so a concurrent disable cannot deadlock with the cascade (#1799).

    Args:
        organization: The organization to delete.

    Raises:
        EventHasTicketsError: An event has an ACTIVE, CHECKED_IN or CANCELLED ticket.
            Read under the locks; the organizer cancels those events instead.
    """
    with transaction.atomic():
        tickets = Ticket.objects.filter(event__organization=organization)
        orgs = Organization.objects.filter(pk=organization.pk)
        lock_for_cascade_delete(
            tickets,
            tiers=TicketTier.objects.filter(event__organization=organization),
            parents=[
                orgs,
                EventSeries.objects.filter(organization=organization),
                Event.objects.filter(organization=organization),
            ],
            passes=SeriesPass.objects.filter(event_series__organization=organization),
            lock_tickets=True,
        )
        refuse_delete_with_sold_tickets(tickets, ORGANIZATION_HAS_TICKETS_MESSAGE)
        lock_organization_destinations(orgs)
        organization.delete()
