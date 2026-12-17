import typing as t

from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja import File, Header, Query
from ninja.errors import HttpError
from ninja.files import UploadedFile
from ninja_extra import route

from accounts.schema import LinkTokenErrorSchema, VerifyEmailSchema
from common.api_controller import api_controller
from common.authentication import I18nJWTAuth, ScopedJWTAuth
from common.concurrency import etag_for
from common.permissions import NotImpersonated, NotTenantSession
from common.schema import EmailSchema, ErrorDetail, PreconditionFailedSchema, ValidationErrorResponse
from common.service.upload_service import safe_save_uploaded_file
from common.throttling import UserDefaultThrottle, WriteThrottle
from common.thumbnails.service import delete_image_with_derivatives
from events import models, schema
from events.controllers.permissions import (
    IsOrganizationOwner,
    IsOrganizationStaff,
    OrganizationPermission,
    can_change_org,
    require_series_pass_link_access,
)
from events.service import event_service, faq_service, organization_service, stripe_service
from events.utils.brand_theme import BrandTheme
from events.utils.branding import OrganizationBranding
from oauth.permissions import RequireScope

from .base import OrganizationAdminBaseController


@api_controller(
    "/organization-admin/{slug}",
    auth=ScopedJWTAuth(),
    tags=["Organization Admin"],
    throttle=WriteThrottle(),
    permissions=[RequireScope("org:read")],
)
class OrganizationAdminCoreController(OrganizationAdminBaseController):
    """Core organization admin operations.

    Handles organization details, contact email, Stripe integration, and media uploads.
    """

    @route.get(
        "",
        url_name="get_organization_admin",
        # ``OrganizationAdminDetailSchema`` carries the organization's financial identity —
        # ``vat_id``/``vat_country_code``/``vat_rate``, ``billing_name``/``address``/``email``,
        # ``invoicing_mode`` and ``stripe_account_id``/``stripe_account_email``. R-93 pulled the
        # VAT and revenue controllers for exactly that data; this read walks straight through
        # core, and ``IsOrganizationStaff`` binds ``is_staff`` (not a ``PermissionKey``), so
        # ``scope_allows`` never runs and ``org:read`` would be the sole gate (R-101).
        # Apps keep an org-details read via ``GET /api/dashboard/organizations``, whose
        # ``OrganizationRetrieveSchema`` has no VAT identity, no billing address and no
        # ``stripe_account_id`` — only ``is_stripe_connected`` and the fees #809 made public.
        auth=I18nJWTAuth(),
        response=schema.OrganizationAdminDetailSchema,
        permissions=[IsOrganizationStaff()],
        throttle=UserDefaultThrottle(),
    )
    def get_organization(self, slug: str) -> schema.OrganizationAdminDetailSchema:
        """Get comprehensive organization details including all platform fee and Stripe fields.

        The response carries an ``ETag``. Send it back as ``If-Match`` on ``PUT /{slug}/faq``.
        """
        organization = self.get_one(slug)
        self.context.response["ETag"] = etag_for(organization)  # type: ignore[union-attr,index]
        return organization_service.build_admin_detail(organization, self.user())

    @route.put(
        "",
        url_name="edit_organization",
        # Session-only, like ``get_organization`` above (R-101): the response is
        # ``OrganizationAdminDetailSchema`` (financial identity) and the body carries membership-policy
        # and report-cadence fields that the service gates on the user's role, not the token's scopes.
        # App tokens edit the profile through ``update_organization_profile`` below.
        auth=I18nJWTAuth(),
        response={200: schema.OrganizationAdminDetailSchema, 409: schema.OrgVisibilityBelowLiveEventsSchema},
        permissions=[OrganizationPermission("edit_organization")],
    )
    def update_organization(
        self, slug: str, payload: schema.OrganizationEditSchema
    ) -> schema.OrganizationAdminDetailSchema:
        """Update organization by slug.

        Echoes the full admin representation (same schema as ``GET``) so callers get
        every updated field back — including subscription policy and billing/VAT — and
        don't have to re-fetch after a write (issue #697).

        Note: contact_email cannot be updated through this endpoint.
        Use the update-contact-email endpoint instead for email changes.
        """
        organization = self.get_one(slug)
        updated = organization_service.update_organization(organization, payload, requester=self.user())
        return organization_service.build_admin_detail(updated, self.user())

    @route.patch(
        "/profile",
        url_name="update_organization_profile",
        response={200: schema.OrganizationRetrieveSchema, 409: schema.OrgVisibilityBelowLiveEventsSchema},
        permissions=[RequireScope("org:read"), OrganizationPermission("edit_organization")],
    )
    def update_organization_profile(
        self, slug: str, payload: schema.OrganizationProfileEditSchema
    ) -> models.Organization:
        """Edit the organization's public profile (partial update).

        This is the app-token-safe edit route. The response is ``OrganizationRetrieveSchema``, which
        carries no financial identity (no VAT, billing or Stripe account fields), and the body has no
        money or membership-policy fields. Use ``PUT /organization-admin/{slug}`` (session only) for those.
        """
        organization = self.get_one(slug)
        return organization_service.update_organization(organization, payload, requester=self.user())

    @route.put(
        "/branding",
        url_name="update_organization_branding",
        response=schema.OrganizationBrandingResponse,
        permissions=[RequireScope("org:read"), OrganizationPermission("edit_organization")],
    )
    def update_branding(self, slug: str, payload: OrganizationBranding) -> models.Organization:
        """Replace the organization's branding (full object, replace semantics).

        Keys left out or set to ``null`` are cleared, so ``{}`` removes all branding. Colors
        are ``#RRGGBB`` (either case, stored uppercase); unknown keys are rejected with 422.
        Echoes the saved branding and the derived per-mode ``brand_theme``.
        """
        organization = self.get_one(slug)
        return organization_service.update_branding(organization, payload)

    @route.put(
        "/faq",
        url_name="update_organization_faq",
        response={
            200: schema.OrganizationDetailSchema,
            400: ValidationErrorResponse,
            412: PreconditionFailedSchema,
        },
        permissions=[RequireScope("org:read"), OrganizationPermission("edit_organization")],
    )
    def update_organization_faq(
        self,
        slug: str,
        payload: schema.FaqUpdateSchema,
        if_match: t.Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> models.Organization:
        """Replace the organization's FAQ list with the provided entries.

        Full-array replace: the supplied ``entries`` list becomes the new FAQ, in the given order. An empty
        list clears it. At most 50 entries. The answer is markdown and is sanitized.

        An optional ``If-Match`` header holds the ``ETag`` of the last read. If the organization changed
        since, the route returns 412 with code ``precondition_failed`` and writes nothing. Without the
        header, there is no check. The response carries the new ``ETag``.

        App tokens reach this route, so the response is ``OrganizationDetailSchema``, never the session-only
        ``OrganizationAdminDetailSchema`` with the financial identity (R-101).
        """
        organization = faq_service.replace_faq(self.get_one(slug), payload.entries, if_match=if_match)
        self.context.response["ETag"] = etag_for(organization)  # type: ignore[union-attr,index]
        return organization

    @route.get(
        "/brand-theme-preview",
        url_name="brand_theme_preview",
        response={200: BrandTheme | None, 400: ErrorDetail},
        permissions=[RequireScope("org:read"), OrganizationPermission("edit_organization")],
        throttle=UserDefaultThrottle(),
    )
    def brand_theme_preview(
        self,
        slug: str,
        primary: t.Annotated[str | None, Query(description="Primary color as #RRGGBB.")] = None,
        accent: t.Annotated[str | None, Query(description="Accent color as #RRGGBB.")] = None,
    ) -> BrandTheme | None:
        """Preview the per-mode brand theme derived from candidate colors, without saving anything.

        Same derivation as the ``brand_theme`` field on organization payloads. Returns
        ``null`` when ``primary`` is absent. Nothing is persisted.
        """
        self.get_one(slug)  # permission check only
        return organization_service.preview_brand_theme(primary, accent)

    @route.post(
        "/update-contact-email",
        url_name="update_contact_email",
        response={200: schema.OrganizationRetrieveSchema},
        # Session-only: this redirects where the organization's contact mail goes and sends a
        # verification email. ``org:settings`` is an integration scope; this is not an app-token action.
        auth=I18nJWTAuth(),
        permissions=[OrganizationPermission("edit_organization")],
    )
    def update_contact_email(self, slug: str, payload: EmailSchema) -> models.Organization:
        """Update organization contact email with verification.

        Updates the contact email for the organization and triggers an email
        verification flow. The email will be marked as unverified until the
        verification link is clicked.

        **Special Case:**
        If the new email matches the requester's verified email address,
        it will be automatically verified without requiring a verification link.

        **Parameters:**
        - `contact_email`: The new contact email address

        **Returns:**
        - 200: The updated organization (contact_email_verified will be False unless auto-verified)

        **Verification Flow:**
        1. Email is updated but marked as unverified
        2. Verification email is sent to the new address
        3. User clicks verification link
        4. Email is marked as verified

        **Error Cases:**
        - 400: Email is the same as current contact email
        - 403: User lacks edit_organization permission
        """
        organization = self.get_one(slug)
        organization_service.update_contact_email(
            organization=organization,
            new_email=payload.email,
            requester=self.user(),
        )
        return organization

    @route.post(
        "/verify-contact-email",
        url_name="verify_contact_email",
        response={200: schema.OrganizationRetrieveSchema, 400: LinkTokenErrorSchema | ErrorDetail},
        # An unsafe method whose only scope gate would be ``org:read`` (it declares no route-level
        # permissions and resolves the organization from the emailed token, not from ``slug``, so
        # no object check runs either). Confirming an email link is a browser/session flow, not an
        # integration one, so it is session-only under the same rule as R-99. Found by the
        # read-scope sweep, not named in R-99's list.
        auth=I18nJWTAuth(),
    )
    def verify_contact_email(self, slug: str, payload: VerifyEmailSchema) -> models.Organization:
        """Verify organization contact email using token from email link.

        Completes the contact email verification process. This endpoint is
        typically called when a user clicks the verification link in their email.

        **Parameters:**
        - `token`: The verification token from the email (passed in request body)

        **Returns:**
        - 200: The organization with contact_email_verified = True
        - 400: Invalid token or verification failed

        **Error Cases:**
        - 400: Token is invalid, expired, or already used
        - 400: Organization not found
        - 400: Email address has changed since verification was sent
        - 400: Token does not match the organization in the URL
        """
        result = organization_service.verify_contact_email(payload.token)
        if result.slug != slug:
            raise HttpError(400, str(_("Token does not match this organization.")))
        return result

    @route.post(
        "/stripe/connect",
        url_name="stripe_connect",
        response=schema.StripeOnboardingLinkSchema,
        # Owner-gated: ``org:read``'s label ("See your organizations, events and settings")
        # does not promise this, and no scope in the registry honestly covers it, so the route
        # stays session-only rather than being gated by a scope that understates it (R-93).
        auth=I18nJWTAuth(),
        permissions=[IsOrganizationOwner(), NotImpersonated, NotTenantSession],
    )
    def stripe_connect(self, slug: str, payload: schema.StripeConnectSchema) -> schema.StripeOnboardingLinkSchema:
        """Get a link to onboard the organization to Stripe.

        **Parameters:**
        - `email`: The email address to associate with the Stripe Connect account (passed in request body)
        - `return_to`: Admin page Stripe sends the owner back to: `settings` (default), `welcome`,
          or `event` (that event's editor, ticketing tab)
        - `event_id`: Required with `return_to=event`, not allowed otherwise; must be this organization's event

        **Returns:**
        - 200: Onboarding URL for Stripe Connect
        - 404: `event_id` is not an event of this organization

        **Permissions:**
        - Requires organization owner permission

        Refused (403) in an impersonated session. Refused (403) in a session issued on a custom domain.
        """
        organization = self.get_one(slug)
        # Scoped to this organization, before any Stripe call: a foreign or unknown event is the same 404.
        event = (
            get_object_or_404(models.Event, pk=payload.event_id, organization=organization)
            if payload.event_id
            else None
        )
        account_id = organization.stripe_account_id or stripe_service.create_connect_account(
            organization, payload.email
        )
        onboarding_url = stripe_service.create_account_link(account_id, organization, payload.return_to, event)
        return schema.StripeOnboardingLinkSchema(onboarding_url=onboarding_url)

    @route.post(
        "/stripe/account/verify",
        url_name="stripe_account_verify",
        response=schema.StripeAccountStatusSchema,
        # Session-only for the same reason as ``stripe_connect`` above.
        auth=I18nJWTAuth(),
        permissions=[IsOrganizationOwner()],
    )
    def stripe_account_verify(self, slug: str) -> schema.StripeAccountStatusSchema:
        """Get the organization's Stripe account status."""
        organization = stripe_service.stripe_verify_account(self.get_one(slug))
        return schema.StripeAccountStatusSchema(
            is_connected=True,
            charges_enabled=organization.stripe_charges_enabled,
            details_submitted=organization.stripe_details_submitted,
        )

    @route.post(
        "/upload-logo",
        url_name="org_upload_logo",
        response=schema.OrganizationRetrieveSchema,
        permissions=[RequireScope("org:read"), OrganizationPermission("edit_organization")],
    )
    def upload_logo(self, slug: str, logo: File[UploadedFile]) -> models.Organization:
        """Upload logo to organization."""
        organization = self.get_one(slug)
        organization = safe_save_uploaded_file(instance=organization, field="logo", file=logo, uploader=self.user())
        return organization

    @route.post(
        "/upload-cover-art",
        url_name="org_upload_cover_art",
        response=schema.OrganizationRetrieveSchema,
        permissions=[RequireScope("org:read"), OrganizationPermission("edit_organization")],
    )
    def upload_cover_art(self, slug: str, cover_art: File[UploadedFile]) -> models.Organization:
        """Upload cover art to organization."""
        organization = self.get_one(slug)
        organization = safe_save_uploaded_file(
            instance=organization, field="cover_art", file=cover_art, uploader=self.user()
        )
        return organization

    @route.delete(
        "/delete-logo",
        url_name="org_delete_logo",
        response={204: None},
        permissions=[RequireScope("org:read"), OrganizationPermission("edit_organization")],
    )
    def delete_logo(self, slug: str) -> tuple[int, None]:
        """Delete logo and its derivatives from organization."""
        organization = self.get_one(slug)
        delete_image_with_derivatives(organization, "logo")
        return 204, None

    @route.delete(
        "/delete-cover-art",
        url_name="org_delete_cover_art",
        response={204: None},
        permissions=[RequireScope("org:read"), OrganizationPermission("edit_organization")],
    )
    def delete_cover_art(self, slug: str) -> tuple[int, None]:
        """Delete cover art and its derivatives from organization."""
        organization = self.get_one(slug)
        delete_image_with_derivatives(organization, "cover_art")
        return 204, None

    @route.post(
        "/create-event-series",
        url_name="create_event_series",
        response={200: schema.EventSeriesRetrieveSchema, 400: ValidationErrorResponse},
        permissions=[RequireScope("org:read"), OrganizationPermission("create_event_series")],
    )
    def create_event_series(self, slug: str, payload: schema.EventSeriesEditSchema) -> models.EventSeries:
        """Create a new event series."""
        organization = self.get_one(slug)
        return models.EventSeries.objects.create(organization=organization, **payload.model_dump())

    @route.post(
        "/create-event",
        url_name="create_event",
        response={
            200: schema.EventDetailSchema,
            400: ValidationErrorResponse | ErrorDetail,
            409: schema.OrgVisibilityTooLowSchema,
        },
        permissions=[RequireScope("org:read"), OrganizationPermission("create_event")],
    )
    def create_event(self, slug: str, payload: schema.EventCreateSchema) -> models.Event:
        """Create a new event."""
        organization = self.get_one(slug)
        if payload.series_pass_links:
            require_series_pass_link_access(t.cast(HttpRequest, self.context.request), organization)  # type: ignore[union-attr]
        event = event_service.create_event(
            organization,
            payload,
            created_by=self.user(),
            can_change_org=can_change_org(t.cast(HttpRequest, self.context.request), organization),  # type: ignore[union-attr]
        )
        created = models.Event.objects.full().get(pk=event.pk)
        self.context.response["ETag"] = etag_for(created)  # type: ignore[union-attr,index]  # #1777
        return created
