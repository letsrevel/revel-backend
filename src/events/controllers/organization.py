import typing as t
from uuid import UUID

from django.conf import settings
from django.db.models import Prefetch, QuerySet
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja import Query
from ninja.errors import HttpError
from ninja_extra import route
from ninja_extra.exceptions import NotFound
from ninja_extra.pagination import PageNumberPaginationExtra, PaginatedResponseSchema, paginate
from ninja_extra.searching import Searching, searching

from common.api_controller import api_controller
from common.authentication import I18nJWTAuth, OptionalAuth
from common.controllers import DistinctSearching, UserAwareController
from common.schema import ErrorDetail, ResponseMessage
from common.throttling import (
    UserRequestThrottle,
    WriteThrottle,
)
from common.utils import serve_image_or_placeholder
from events import filters, models, schema
from events.service import (
    announcement_service,
    blacklist_fuzzy,
    follow_service,
    organization_service,
    tenant_service,
    whitelist_service,
)
from events.service.organization_service import OrgTokenRejection

from ..service.event_service import order_by_distance

_ORG_TOKEN_GONE_MESSAGES = {
    "expired": _("This invitation link has expired."),
    "used_up": _("This invitation link has reached its maximum number of uses."),
}


@api_controller("/organizations", auth=OptionalAuth(), tags=["Organization"])
class OrganizationController(UserAwareController):
    _token_rejection: OrgTokenRejection | None = None

    def get_queryset(self, full: bool = True) -> QuerySet[models.Organization]:
        """Get the queryset based on the user."""
        allowed_ids: list[UUID] = []
        if ot := self.get_organization_token():
            allowed_ids = [ot.organization_id]
        if not full:
            return models.Organization.objects.for_user(self.maybe_user(), allowed_ids=allowed_ids)
        return models.Organization.objects.full().for_user(self.maybe_user(), allowed_ids=allowed_ids)

    def get_discovery_queryset(self) -> QuerySet[models.Organization]:
        """Get the queryset for discovery listings (hides UNLISTED from non-owner/non-staff users)."""
        return models.Organization.objects.full().discoverable_for_user(self.maybe_user())

    def _raise_if_token_gone(self, organization_id: UUID | None = None) -> None:
        """Raise 410 if the request carried a token that was rejected.

        Args:
            organization_id: When provided, only raise 410 if the rejected token
                belongs to this organization (prevents info-leakage).
        """
        if self._token_rejection is None:
            return
        if organization_id is not None and organization_id != self._token_rejection.organization_id:
            return
        raise HttpError(410, str(_ORG_TOKEN_GONE_MESSAGES[self._token_rejection.reason]))

    def get_organization_token(self) -> models.OrganizationToken | None:
        """Get an organization token from X-Org-Token header or ot query param (legacy).

        Preferred: X-Org-Token header
        Legacy: ?ot= query parameter (for backwards compatibility)

        Side effect: if the token exists but is expired/used up, stores
        the rejection reason in ``self._token_rejection`` so that downstream
        helpers can raise 410 instead of 404.
        """
        token = (
            self.context.request.META.get("HTTP_X_ORG_TOKEN")  # type: ignore[union-attr]
            or self.context.request.GET.get("ot")  # type: ignore[union-attr]
        )
        if not token:
            return None
        org_token = organization_service.get_organization_token(token)
        if org_token is None:
            self._token_rejection = organization_service.get_org_token_rejection_reason(token)
        return org_token

    def get_one(self, slug: str) -> models.Organization:
        """Get one organization."""
        qs = self.get_queryset()
        try:
            return self.get_object_or_exception(qs, slug=slug)  # type: ignore[no-any-return]
        except NotFound:
            if self._token_rejection is not None:
                org_id = models.Organization.objects.filter(slug=slug).values_list("id", flat=True).first()
                if org_id is not None:
                    self._raise_if_token_gone(organization_id=org_id)
            raise

    def get_one_by_id(self, organization_id: UUID) -> models.Organization:
        """Get one organization by id, honoring the 410 dead-token upgrade like ``get_one``."""
        try:
            return self.get_object_or_exception(self.get_queryset(), id=organization_id)  # type: ignore[no-any-return]
        except NotFound:
            # _raise_if_token_gone only fires when the rejected token belongs to
            # this organization, so unknown ids and unrelated tokens stay 404.
            self._raise_if_token_gone(organization_id=organization_id)
            raise

    @route.get("/", url_name="list_organizations", response=PaginatedResponseSchema[schema.OrganizationInListSchema])
    @paginate(PageNumberPaginationExtra, page_size=20)
    @searching(DistinctSearching, search_fields=["name", "description", "tags__tag__name"])
    def list_organizations(
        self,
        params: t.Annotated[filters.OrganizationFilterSchema, Query(...)],
        order_by: t.Literal["name", "-name", "distance"] = "distance",
    ) -> QuerySet[models.Organization]:
        """Browse and search organizations visible to the current user.

        Results are filtered by visibility settings and user memberships. By default orders by
        'distance' (nearest first based on user location, then by name; by name only without a
        location). Can also sort alphabetically by 'name' or reverse with '-name'. Supports text
        search and filtering.
        """
        qs = params.filter(self.get_discovery_queryset()).distinct()
        if order_by == "distance":
            return order_by_distance(self.user_location(), qs, "name", "id")
        return qs.order_by(order_by, "id")

    @route.post(
        "/",
        url_name="create_organization",
        response={201: schema.OrganizationRetrieveSchema},
        auth=I18nJWTAuth(requires_verified_email=True),
        throttle=WriteThrottle(),
    )
    def create_organization(self, payload: schema.OrganizationCreateSchema) -> tuple[int, models.Organization]:
        """Create a new organization.

        Creates a new organization with the authenticated user as the owner. Each user
        can only own one organization.

        **Requirements:**
        - User must have a verified email address
        - User cannot already own an organization

        **Parameters:**
        - `name`: Organization name (max 150 characters, must be unique)
        - `description`: Optional description
        - `contact_email`: Contact email for the organization (will be verified if it matches user's verified email)

        **Returns:**
        - 201: The created organization

        **Error Cases:**
        - 400: User already owns an organization
        - 403: Email not verified
        - 403: Organization creation is disabled on this instance (non-staff only)
        """
        user = self.user()
        if not settings.FEATURE_ORGANIZATION_CREATION and not user.is_staff:
            raise HttpError(403, str(_("Organization creation is disabled on this instance.")))
        organization = organization_service.create_organization(owner=user, **payload.model_dump())
        return 201, organization

    # Declaration order is registration order: this must come before every /{slug}... route
    # ("by-domain" is otherwise a valid slug for /{slug}/membership-plans and friends).
    @route.get("/by-domain/{hostname}", url_name="get_organization_by_domain", response=schema.TenantOrganizationSchema)
    def get_organization_by_domain(self, hostname: str) -> models.Organization:
        """Resolve a custom domain to its organization (white-label).

        Public, for the tenant frontend's first load. Returns the organization whose *active*
        custom domain is ``hostname`` (lowercase, no port), whatever its visibility: the hostname
        is public DNS, and content endpoints still enforce visibility. 404 for unknown, pending,
        failed or removed domains, and when the platform kill switch ``custom_domain_enabled`` is off
        for the organization.
        """
        if (organization := tenant_service.get_tenant_organization(hostname)) is None:
            raise HttpError(404, str(_("Organization not found.")))
        return organization

    # Declaration order is registration order: this must come before the /{slug}
    # route, which would otherwise also match UUID-shaped strings.
    @route.get("/{uuid:organization_id}", url_name="get_organization_by_id", response=schema.OrganizationDetailSchema)
    def get_organization_by_id(self, organization_id: UUID) -> models.Organization:
        """Retrieve organization details by ID.

        Same visibility rules and payload as the slug route, including the 410 for
        expired/used-up org tokens. Used by the frontend to resolve the UUID-based
        Stripe checkout return URLs (#848) back to slug pages.
        """
        return self.get_one_by_id(organization_id)

    @route.get("/{uuid:organization_id}/logo", url_name="organization_logo", response={200: None, 404: None})
    def get_organization_logo(self, organization_id: UUID) -> HttpResponse:
        """Serve the organization's current logo, or a placeholder.

        Stable URL embedded in Google Wallet save links: it must resolve to an
        image for as long as the organization exists, even after the logo file
        is replaced or removed (old links live in ticket emails forever).
        Bypasses visibility filtering — Google's image fetcher is anonymous,
        and logo files are already served unauthenticated from /media.
        """
        organization = get_object_or_404(models.Organization, id=organization_id)
        return serve_image_or_placeholder(organization.logo_thumbnail, organization.logo)

    # Declared before the /{slug} routes; none of them ends in "custom-domain", so nothing shadows it.
    @route.get(
        "/{uuid:organization_id}/custom-domain",
        url_name="get_organization_custom_domain",
        response={200: schema.OrganizationCustomDomainSchema},
    )
    def get_organization_custom_domain(self, organization_id: UUID) -> models.Organization:
        """Return the hostname of an organization's active custom domain, by organization id.

        Public, whatever the organization's visibility: the platform host's Stripe return flow has
        no session, and the hostname is public DNS (the same rationale as ``by-domain``). The org id
        is an unguessable UUID, so it is not an enumeration vector. 404 unless the organization has an
        ACTIVE custom domain and the platform kill switch ``custom_domain_enabled`` is on.
        """
        organization = (
            models.Organization.objects.only("custom_domain", "custom_domain_enabled")
            .filter(id=organization_id, custom_domain_enabled=True, custom_domain__isnull=False)
            .first()
        )
        if organization is None:
            raise HttpError(404, str(_("Organization not found.")))
        return organization

    @route.get("/{slug}", url_name="get_organization", response=schema.OrganizationDetailSchema)
    def get_organization(self, slug: str) -> models.Organization:
        """Retrieve organization details using its unique slug.

        Returns full organization information including description, location, member count, and
        settings. Use this to display the organization profile page.
        """
        return self.get_one(slug)

    @route.get(
        "/{slug}/membership-plans",
        url_name="list_organization_membership_plans",
        response=list[schema.PublicPlanSchema],
    )
    def list_membership_plans(self, slug: str) -> QuerySet[models.MembershipSubscriptionPlan]:
        """List active subscription plans available on this organization.

        Public endpoint used by the member-facing checkout. Archived (``is_active=False``)
        plans are filtered out so they cannot be selected for new subscriptions.
        """
        organization = self.get_one(slug)
        return (
            models.MembershipSubscriptionPlan.objects.with_active_subscription_count()
            .filter(tier__organization=organization, tier__kind=models.MembershipTier.Kind.STANDARD, is_active=True)
            .select_related("tier")
            .order_by("tier__name", "price")
        )

    @route.get(
        "/{slug}/membership-tiers",
        url_name="list_organization_membership_tiers",
        response=list[schema.PublicMembershipTierSchema],
    )
    def list_membership_tiers(self, slug: str) -> QuerySet[models.MembershipTier]:
        """List the membership tiers this organization offers, in display order.

        Public counterpart of the admin tier listing: without it a tier that carries no
        subscription plan is invisible to prospective members, so gated (free, but
        questionnaire- or approval-backed) tiers are unreachable.

        Each tier carries its *resolved* join policy — ``requires_approval`` and
        ``questionnaire_id`` already fold in the organization defaults — plus its active
        plans. Archived (``is_active=False``) plans are filtered out, and a tier left with
        none is flagged ``is_free``.
        """
        organization = self.get_one(slug)
        return (
            models.MembershipTier.objects.standard()
            .filter(organization=organization)
            # Both FKs feed the policy resolution in PublicMembershipTierSchema.
            .select_related("membership_questionnaire", "organization__default_membership_questionnaire")
            .prefetch_related(
                Prefetch(
                    "subscription_plans",
                    queryset=models.MembershipSubscriptionPlan.objects.with_active_subscription_count()
                    .filter(is_active=True)
                    .select_related("tier"),
                    to_attr="active_plans",
                )
            )
        )

    @route.get(
        "/{slug}/resources",
        url_name="list_organization_resources",
        response=PaginatedResponseSchema[schema.AdditionalResourceSchema],
    )
    @paginate(PageNumberPaginationExtra, page_size=20)
    @searching(Searching, search_fields=["name", "description"])
    def list_resources(
        self,
        slug: str,
        params: t.Annotated[filters.ResourceFilterSchema, Query(...)],
    ) -> QuerySet[models.AdditionalResource]:
        """Get resources attached to this organization and marked for display on organization page.

        Returns documents, links, or media files provided by organization admins. Resources may
        be public or restricted to members only. Supports filtering by type and text search.
        """
        organization = self.get_one(slug)
        qs = (
            models.AdditionalResource.objects.for_user(self.maybe_user())
            .filter(organization=organization, display_on_organization_page=True)
            .with_related()
        )
        return params.filter(qs).distinct()

    @route.post(
        "/{slug}/membership-requests",
        url_name="create_membership_request",
        response={
            200: schema.OrganizationMembershipRequestRetrieve,
            400: schema.MembershipEligibilitySchema | ErrorDetail,
        },
        auth=I18nJWTAuth(),
        throttle=UserRequestThrottle(),
    )
    def create_membership_request(
        self, slug: str, payload: schema.OrganizationMembershipRequestCreateSchema
    ) -> models.OrganizationMembershipRequest:
        """Submit a request to become a member of this organization.

        Creates a membership request that organization admins can approve or reject. Being a
        member may be required to access certain members-only events. Returns the created
        request for tracking status.

        Returns 400 with an eligibility body when the organization requires a complete profile
        and yours is not complete.
        """
        organization = self.get_one(slug)
        return organization_service.create_membership_request(organization, self.user(), message=payload.message)

    @route.post(
        "/{slug}/contact",
        url_name="contact_organization",
        response={201: ResponseMessage},
        auth=I18nJWTAuth(requires_verified_email=True),
        throttle=UserRequestThrottle(),
    )
    def contact_organization(
        self, slug: str, payload: schema.OrganizationContactMessageCreateSchema
    ) -> tuple[int, ResponseMessage]:
        """Send a message to an organization through its in-platform contact form.

        Available only when the organization has set ``contact_method=FORM``. The
        sender's email is taken from the authenticated (verified) user account
        and never accepted from the request body. The message is persisted and
        delivered as a single transactional email to the organization's verified
        contact mailbox plus an in-platform notification to staff.
        """
        organization = self.get_one(slug)
        organization_service.create_contact_message(
            organization=organization,
            sender=self.user(),
            subject=payload.subject,
            message=payload.message,
        )
        return 201, ResponseMessage(message=str(_("Message sent.")))

    @route.get(
        "/tokens/{token_id}",
        url_name="get_organization_token",
        response={
            200: schema.OrganizationTokenPreviewSchema,
            410: schema.OrganizationTokenRejectionSchema,
            404: ResponseMessage,
        },
    )
    def get_organization_token_details(
        self, token_id: str
    ) -> tuple[int, models.OrganizationToken | schema.OrganizationTokenRejectionSchema | ResponseMessage]:
        """Preview an organization token to see what access it grants.

        This endpoint allows users to see token details before deciding whether to claim it.
        No authentication required - tokens are meant to be shareable.

        **Primary Use Case: Visibility via Token Header**
        The main purpose of organization tokens is to grant temporary visibility to organizations.
        Frontend extracts tokens from shareable URLs like `/organizations/{slug}?ot={token_id}`
        and passes them to the API via the `X-Org-Token` header.

        **Returns:**
        - `id`: The token code (for use in URLs as `?ot=` query param)
        - `organization`: The organization this token grants access to
        - `name`: Display name (e.g., "New Member Recruitment")
        - `expires_at`: When the token stops working (null = never expires)
        - `max_uses`: Maximum number of claims (0 = unlimited)
        - `uses`: Current number of claims
        - `grants_membership`: Whether users become members when claiming
        - `grants_staff_status`: Whether users become staff when claiming

        **Frontend Usage:**
        ```javascript
        // When user visits /organizations/my-org?ot=xyz789, extract and use the token:
        const urlParams = new URLSearchParams(window.location.search);
        const orgToken = urlParams.get('ot');

        // Preview the token first
        const token = await fetch(`/api/organizations/tokens/${orgToken}`).then(r => r.json());

        // Then access the organization with token in header
        const org = await fetch(`/api/organizations/${token.organization.slug}`, {
          headers: { 'X-Org-Token': orgToken }
        }).then(r => r.json());

        if (token.grants_membership || token.grants_staff_status) {
          // This token can be claimed for membership/staff access
          const access = token.grants_staff_status ? 'staff' : 'member';
          showClaimButton(`Join as ${access}: ${org.name}`);
        } else {
          // An old token that grants nothing: view only
          showMessage(`View access to: ${org.name}`);
        }
        ```

        **Token Types:**
        A token grants membership, staff status, or both. A token that grants neither is not
        supported. Old tokens of that kind keep working until they expire.

        1. **Membership Tokens** (`grants_membership=True`, `grants_staff_status=False`)
           - Users can both VIEW and JOIN as members
           - Creates OrganizationMember when claimed via POST `/organizations/claim-invitation/{token}`

        2. **Staff Tokens** (`grants_staff_status=True`)
           - Users can both VIEW and JOIN as staff with permissions
           - Creates OrganizationStaff when claimed
           - Should be shared privately (not publicly)

        **Error Cases:**
        - 410: Token exists but is no longer servable (expired or used up); the body carries a
          machine-readable `reason` plus display fields for the pre-claim page.
        - 404: Token doesn't exist or has been deleted
        """
        if token := organization_service.get_organization_token(token_id):
            return 200, token
        rejection = organization_service.get_org_token_rejection_reason(token_id)
        if rejection is None:
            return 404, ResponseMessage(message=str(_("Token not found.")))
        organization = get_object_or_404(models.Organization, pk=rejection.organization_id)
        return 410, schema.OrganizationTokenRejectionSchema(
            message=str(_ORG_TOKEN_GONE_MESSAGES[rejection.reason]),
            reason=rejection.reason,
            organization_name=organization.name,
            organization_slug=organization.slug,
        )

    @route.post(
        "/claim-invitation/{token}",
        url_name="organization_claim_invitation",
        response={200: schema.OrganizationRetrieveSchema, 400: ResponseMessage | schema.MembershipEligibilitySchema},
        auth=I18nJWTAuth(),
    )
    def claim_invitation(self, token: str) -> tuple[int, models.Organization | ResponseMessage]:
        """Accept an organization membership invitation using a token from invitation link.

        Creates an OrganizationMember record, granting you member status. Members may have
        access to members-only events and resources. Returns the organization on success,
        or 400 if the token is invalid/expired. A 400 with the eligibility body means you
        cannot join yet: your name needs verification by the organization, or it requires a complete profile
        and yours is not complete. `next_step` says what to do.
        """
        if organization := organization_service.claim_invitation(self.user(), token):
            return 200, organization
        return 400, ResponseMessage(message="The token is invalid or expired.")

    @route.post(
        "/{slug}/whitelist-request",
        url_name="create_whitelist_request",
        response={201: schema.WhitelistRequestSchema},
        auth=I18nJWTAuth(),
        throttle=UserRequestThrottle(),
    )
    def create_whitelist_request(
        self, slug: str, payload: schema.WhitelistRequestCreateSchema
    ) -> tuple[int, models.WhitelistRequest]:
        """Request whitelisting for an organization.

        If your name fuzzy-matches a blacklist entry, you may need to request
        verification (whitelisting) to access the organization. This endpoint
        creates a whitelist request that organization admins will review.

        **When to use:**
        This endpoint should be called when attempting to access an organization
        returns a "verification required" status in the eligibility check.

        **Parameters:**
        - `message`: Optional explanation for why you should be whitelisted

        **Returns:**
        - 201: The created whitelist request

        **Error Cases:**
        - 400: Already whitelisted, request already exists, or no matching blacklist entries
        - 404: Organization not found
        """
        # Get organization (even if user is soft-blocked, they need to create a request)
        organization = self.get_object_or_exception(models.Organization.objects.all(), slug=slug)

        # Get fuzzy matches for this user
        fuzzy_matches = blacklist_fuzzy.get_fuzzy_blacklist_matches(self.user(), organization)

        if not fuzzy_matches:
            from ninja.errors import HttpError

            raise HttpError(400, str(_("No matching blacklist entries found.")))

        # Extract blacklist entries from matches
        matched_entries = [entry for entry, _ in fuzzy_matches]

        request = whitelist_service.create_whitelist_request(
            user=self.user(),
            organization=organization,
            matched_entries=matched_entries,
            message=payload.message,
        )

        return 201, models.WhitelistRequest.objects.select_related("user").get(pk=request.pk)

    @route.get(
        "/{slug}/follow",
        url_name="get_organization_follow_status",
        response=schema.OrganizationFollowStatusSchema,
        auth=I18nJWTAuth(),
    )
    def get_follow_status(self, slug: str) -> schema.OrganizationFollowStatusSchema:
        """Check if the current user is following this organization.

        Returns whether the user is following and the follow details if applicable.
        """
        organization = self.get_one(slug)
        is_following = follow_service.is_following_organization(self.user(), organization)

        if is_following:
            follow = follow_service.get_organization_follow(self.user(), organization)
            # Validate from the annotated model so the notify_announcements resolver sees it.
            return schema.OrganizationFollowStatusSchema.model_validate({"is_following": True, "follow": follow})

        return schema.OrganizationFollowStatusSchema(is_following=False, follow=None)

    @route.post(
        "/{slug}/follow",
        url_name="follow_organization",
        response={201: schema.OrganizationFollowSchema},
        auth=I18nJWTAuth(),
        throttle=WriteThrottle(),
    )
    def follow_organization(
        self, slug: str, payload: schema.OrganizationFollowCreateSchema
    ) -> tuple[int, schema.OrganizationFollowSchema]:
        """Follow an organization to receive notifications about new events and announcements.

        Creates a follow relationship with the organization. You'll receive notifications
        based on your preference settings (notify_new_events, notify_announcements).

        **Parameters:**
        - `notify_new_events`: Whether to receive notifications when the organization creates new events
        - `notify_announcements`: False mutes this organization's announcements; True never removes an
          existing mute (the mute lives on notification preferences)

        **Returns:**
        - 201: The created follow relationship

        **Error Cases:**
        - 400: Already following this organization
        - 404: Organization not found or not visible
        """
        organization = self.get_one(slug)
        follow = follow_service.follow_organization(
            self.user(),
            organization,
            notify_new_events=payload.notify_new_events,
            notify_announcements=payload.notify_announcements,
        )
        return 201, schema.OrganizationFollowSchema.from_model(follow)

    @route.patch(
        "/{slug}/follow",
        url_name="update_organization_follow",
        response=schema.OrganizationFollowSchema,
        auth=I18nJWTAuth(),
        throttle=WriteThrottle(),
    )
    def update_organization_follow(
        self, slug: str, payload: schema.OrganizationFollowUpdateSchema
    ) -> schema.OrganizationFollowSchema:
        """Update notification preferences for an organization you're following.

        Allows you to toggle notification preferences without unfollowing.

        **Parameters:**
        - `notify_new_events`: Whether to receive new event notifications
        - `notify_announcements`: False mutes this organization's announcements; True unmutes them
          (the mute lives on notification preferences)

        **Returns:**
        - The updated follow relationship

        **Error Cases:**
        - 400: Not following this organization
        """
        organization = self.get_one(slug)
        follow = follow_service.update_organization_follow_preferences(
            self.user(),
            organization,
            notify_new_events=payload.notify_new_events,
            notify_announcements=payload.notify_announcements,
        )
        return schema.OrganizationFollowSchema.from_model(follow)

    @route.delete(
        "/{slug}/follow",
        url_name="unfollow_organization",
        response={204: None},
        auth=I18nJWTAuth(),
        throttle=WriteThrottle(),
    )
    def unfollow_organization(self, slug: str) -> tuple[int, None]:
        """Unfollow an organization to stop receiving notifications.

        Removes the follow relationship. Your follow history is preserved internally
        but you'll no longer receive notifications from this organization.

        **Returns:**
        - 204: Successfully unfollowed

        **Error Cases:**
        - 400: Not following this organization
        """
        organization = self.get_one(slug)
        follow_service.unfollow_organization(self.user(), organization)
        return 204, None

    @route.get(
        "/{slug}/member-announcements",
        url_name="list_member_announcements",
        response=list[schema.AnnouncementPublicSchema],
        auth=I18nJWTAuth(),
    )
    def list_member_announcements(self, slug: str) -> list[models.Announcement]:
        """List member/staff announcements for an organization.

        Returns sent announcements visible to the current user based on their
        organization relationship. Visibility is determined by:
        - User is organization owner or staff (sees all announcements)
        - User received the notification when it was sent, OR
        - User is currently eligible and announcement has past_visibility enabled

        This endpoint returns organization-level announcements (not event-specific).
        For event announcements, use the event announcements endpoint.

        Announcements are ordered by sent date (newest first).

        **Returns:**
        - List of visible announcements

        **Requirements:**
        - User must be a member, staff, or owner of the organization
        """
        organization = self.get_one(slug)
        user = self.user()

        # Get all sent, non-event announcements for this org with prefetched data
        announcements = list(
            models.Announcement.objects.filter(
                organization=organization,
                event__isnull=True,
                status=models.Announcement.AnnouncementStatus.SENT,
            )
            .select_related("organization")
            .prefetch_related("target_tiers")
            .order_by("-sent_at")
        )

        # Owner and staff see all announcements
        if organization.is_owner_or_staff(user):
            return announcements

        # Filter to only those the user can see
        visible_announcements = [
            a for a in announcements if announcement_service.is_user_eligible_for_announcement(a, user)
        ]

        return visible_announcements
