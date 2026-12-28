import typing as t
from uuid import UUID

from django.db.models import QuerySet
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja import Query
from ninja.errors import HttpError
from ninja_extra import route
from ninja_extra.pagination import PageNumberPaginationExtra, PaginatedResponseSchema, paginate

from common.api_controller import api_controller
from common.authentication import ScopedJWTAuth
from common.schema import ErrorDetail
from common.throttling import UserDefaultThrottle, WriteThrottle
from events import filters, models, schema
from events.controllers.permissions import OrganizationPermission, controller_uses_app_token
from events.models import OrganizationMembershipRequest
from events.service import name_check, organization_service
from oauth.permissions import RequireScope

from .base import OrganizationAdminBaseController


@api_controller(
    "/organization-admin/{slug}",
    auth=ScopedJWTAuth(),
    tags=["Organization Admin"],
    throttle=WriteThrottle(),
    permissions=[RequireScope("org:read"), OrganizationPermission("manage_members")],
)
class OrganizationAdminMembershipRequestsController(OrganizationAdminBaseController):
    """Organization membership request management endpoints."""

    @route.get(
        "/membership-requests",
        url_name="list_membership_requests",
        response=PaginatedResponseSchema[schema.OrganizationMembershipRequestAdminSchema],
        throttle=UserDefaultThrottle(),
    )
    @paginate(PageNumberPaginationExtra, page_size=20)
    def list_membership_requests(
        self,
        slug: str,
        params: t.Annotated[filters.MembershipRequestFilterSchema, Query(...)],
    ) -> QuerySet[OrganizationMembershipRequest]:
        """List all membership requests for an organization.

        By default shows all requests. Use ?status=pending to filter by status.
        ``similar_blacklist_entries`` names the blacklist entries that a pending applicant resembles.
        """
        organization = self.get_one(slug)
        qs = OrganizationMembershipRequest.objects.filter(organization=organization).select_related(
            "user",
            "tier",
            "plan",
            "questionnaire_submission__evaluation",
            "questionnaire_submission__questionnaire__org_questionnaires",
        )
        # One organization instance for the page, so the entries and approvals load once.
        qs = qs.prefetch_related(name_check.entries_prefetch(), name_check.approved_whitelist_prefetch())
        return params.filter(qs).distinct()

    @route.post(
        "/membership-requests/{request_id}/approve",
        url_name="approve_membership_request",
        response={204: None, 400: schema.MembershipApprovalRefusedSchema | ErrorDetail, 403: ErrorDetail},
    )
    def approve_membership_request(
        self, slug: str, request_id: UUID, payload: schema.ApproveMembershipRequestSchema
    ) -> tuple[int, None]:
        """Approve a membership application.

        ``tier_id`` may be omitted if the application already carries a tier; when
        given it overrides the tier the applicant selected.

        A refusal with a ``code`` carries ``forceable``: ``true`` means retrying with
        ``force=true`` gets past it (``subscription_active``, ``membership_paused``);
        ``false`` means it is refused regardless (``link_paid_application``,
        ``link_future_dated``, ``link_unavailable``, ``applicant_has_entry``,
        ``applicant_already_member``).

        Linking a register entry that owns a live subscription moves it to the applicant: that also needs
        ``manage_subscriptions`` (403 otherwise).
        """
        organization = self.get_one(slug)
        membership_request = get_object_or_404(
            OrganizationMembershipRequest.objects.select_related("tier"),
            pk=request_id,
            organization=organization,
        )

        tier = None
        if payload.tier_id:
            tier = get_object_or_404(
                models.MembershipTier.objects.standard(), pk=payload.tier_id, organization=organization
            )

        link_record = None
        if payload.link_record_id:
            if controller_uses_app_token(self):
                raise HttpError(403, str(_("Linking a register entry needs a signed-in staff session.")))
            link_record = get_object_or_404(
                models.MembershipRecord, pk=payload.link_record_id, organization=organization
            )

        organization_service.approve_membership_request(
            membership_request,
            self.user(),
            tier,
            force=payload.force,
            link_record=link_record,
            can_manage_subscriptions=link_record is not None
            and self.has_org_permission(organization, "manage_subscriptions"),
        )
        return 204, None

    @route.post(
        "/membership-requests/{request_id}/reject",
        url_name="reject_membership_request",
        response={204: None},
    )
    def reject_membership_request(self, slug: str, request_id: UUID) -> tuple[int, None]:
        """Reject a membership request. Only pending applications can be rejected."""
        organization = self.get_one(slug)
        membership_request = get_object_or_404(OrganizationMembershipRequest, pk=request_id, organization=organization)
        organization_service.reject_membership_request(membership_request, self.user())
        return 204, None
