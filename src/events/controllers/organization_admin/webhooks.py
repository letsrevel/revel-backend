"""Org-admin webhook destination endpoints (#1682).

Gated by the ``manage_webhooks`` staff permission. Session-only: the controller is deliberately absent from
the app-token allow-list. The credentials are write-only and no response carries them.
"""

import typing as t
from uuid import UUID

from django.db.models import QuerySet
from django.shortcuts import get_object_or_404
from ninja import Query
from ninja_extra import route
from ninja_extra.pagination import PageNumberPaginationExtra, PaginatedResponseSchema, paginate

from common.api_controller import api_controller
from common.authentication import I18nJWTAuth
from common.permissions import NotImpersonated
from common.throttling import UserDefaultThrottle, WebhookTestSendThrottle, WriteThrottle
from events.controllers.permissions import OrganizationPermission
from webhooks import schema
from webhooks.exception_handlers import WebhookErrorSchema
from webhooks.models import Delivery, Destination
from webhooks.permissions import OrgWebhooksEnabled
from webhooks.service import org_destinations

from .base import OrganizationAdminBaseController

ERRORS: dict[int, type[WebhookErrorSchema]] = {400: WebhookErrorSchema, 503: WebhookErrorSchema}
READ_PERMISSIONS = [OrgWebhooksEnabled(), OrganizationPermission("manage_webhooks")]
WRITE_PERMISSIONS = [OrgWebhooksEnabled(), OrganizationPermission("manage_webhooks"), NotImpersonated]


@api_controller(
    "/organization-admin/{slug}/webhooks",
    auth=I18nJWTAuth(),
    tags=["Organization Admin"],
    throttle=WriteThrottle(),
    permissions=READ_PERMISSIONS,
)
class OrganizationAdminWebhooksController(OrganizationAdminBaseController):
    """Manage the webhook destinations of an organization."""

    def get_destination(self, slug: str, destination_id: UUID) -> Destination:
        """Return an organization destination. A destination of another organization is a 404."""
        organization = self.get_one(slug)
        return get_object_or_404(
            organization.webhook_destinations.filter(scope=Destination.Scope.ORGANIZATION), pk=destination_id
        )

    @route.get(
        "/event-types",
        url_name="list_webhook_event_types",
        response=list[str],
        throttle=UserDefaultThrottle(),
    )
    def list_event_types(self, slug: str) -> list[str]:
        """List the event types a destination can subscribe to."""
        self.get_one(slug)
        return sorted(org_destinations.subscribable_org_event_types())

    @route.get(
        "/attendee-names-terms",
        url_name="get_webhook_attendee_names_terms",
        response=schema.AttendeeNamesTermsSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_attendee_names_terms(self, slug: str) -> schema.AttendeeNamesTermsSchema:
        """Get the terms version to echo when turning attendee names on, and whether names can be turned on."""
        self.get_one(slug)
        return org_destinations.attendee_names_terms()

    @route.get(
        "/destinations",
        url_name="list_webhook_destinations",
        response=list[schema.DestinationSchema],
        throttle=UserDefaultThrottle(),
    )
    def list_destinations(self, slug: str) -> QuerySet[Destination]:
        """List the destinations of the organization (there is a small maximum, so no pagination)."""
        organization = self.get_one(slug)
        return organization.webhook_destinations.filter(scope=Destination.Scope.ORGANIZATION).order_by("created_at")

    @route.post(
        "/destinations",
        url_name="create_webhook_destination",
        response={201: schema.DestinationSchema, **ERRORS},
        permissions=WRITE_PERMISSIONS,
    )
    def create_destination(self, slug: str, payload: schema.DestinationCreateSchema) -> tuple[int, Destination]:
        """Create a destination. The credentials are checked first and are never returned."""
        organization = self.get_one(slug)
        destination = org_destinations.create_destination(
            organization,
            name=payload.name,
            provider=payload.credentials.provider,
            event_types=payload.event_types,
            credentials=schema.credentials_dict(payload.credentials),
            actor=self.user(),
            summary_cadence=payload.summary_cadence,
            summary_hour=payload.summary_hour,
            timezone_name=payload.timezone,
            send_empty_summary=payload.send_empty_summary,
            include_attendee_names=payload.include_attendee_names,
            accept_attendee_names_terms_version=payload.accept_attendee_names_terms_version,
        )
        return 201, destination

    @route.get(
        "/destinations/{destination_id}",
        url_name="get_webhook_destination",
        response=schema.DestinationSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_destination_detail(self, slug: str, destination_id: UUID) -> Destination:
        """Get one destination."""
        return self.get_destination(slug, destination_id)

    @route.patch(
        "/destinations/{destination_id}",
        url_name="update_webhook_destination",
        response={200: schema.DestinationSchema, **ERRORS, 409: WebhookErrorSchema},
        permissions=WRITE_PERMISSIONS,
    )
    def update_destination(
        self, slug: str, destination_id: UUID, payload: schema.DestinationUpdateSchema
    ) -> Destination:
        """Update a destination. Submitted credential fields are merged over the stored ones."""
        destination = self.get_destination(slug, destination_id)
        credentials = payload.credentials
        org_destinations.update_destination(
            destination,
            name=payload.name,
            event_types=payload.event_types,
            credentials=schema.credentials_dict(credentials) if credentials is not None else None,
            provider=credentials.provider if credentials is not None else None,
            actor=self.user(),
            summary_cadence=payload.summary_cadence,
            summary_hour=payload.summary_hour,
            timezone_name=payload.timezone,
            send_empty_summary=payload.send_empty_summary,
            include_attendee_names=payload.include_attendee_names,
            accept_attendee_names_terms_version=payload.accept_attendee_names_terms_version,
        )
        return destination

    @route.delete(
        "/destinations/{destination_id}",
        url_name="delete_webhook_destination",
        response={204: None},
        permissions=WRITE_PERMISSIONS,
    )
    def delete_destination(self, slug: str, destination_id: UUID) -> tuple[int, None]:
        """Delete a destination and its deliveries."""
        org_destinations.delete_destination(self.get_destination(slug, destination_id))
        return 204, None

    @route.post(
        "/destinations/{destination_id}/enable",
        url_name="enable_webhook_destination",
        response={200: schema.DestinationSchema, 400: WebhookErrorSchema},
        permissions=WRITE_PERMISSIONS,
    )
    def enable_destination(self, slug: str, destination_id: UUID) -> Destination:
        """Enable a destination and clear its failure counters. A destination a Revel admin disabled stays off."""
        destination = self.get_destination(slug, destination_id)
        org_destinations.enable_destination(destination)
        return destination

    @route.post(
        "/destinations/{destination_id}/disable",
        url_name="disable_webhook_destination",
        response=schema.DestinationSchema,
        permissions=WRITE_PERMISSIONS,
    )
    def disable_destination(self, slug: str, destination_id: UUID) -> Destination:
        """Disable a destination. Its open deliveries are skipped."""
        destination = self.get_destination(slug, destination_id)
        org_destinations.disable_destination(destination)
        return destination

    @route.post(
        "/destinations/{destination_id}/test",
        url_name="test_webhook_destination",
        response={200: schema.TestSendResultSchema, 400: WebhookErrorSchema},
        permissions=WRITE_PERMISSIONS,
        throttle=WebhookTestSendThrottle(),
    )
    def test_destination(self, slug: str, destination_id: UUID) -> schema.TestSendResultSchema:
        """Send a test notification now. No delivery row is written and no failure counter changes.

        A destination a Revel admin disabled gets no test.
        """
        result = org_destinations.test_destination(self.get_destination(slug, destination_id))
        return schema.TestSendResultSchema(ok=result.ok, error_class=result.error_class, status=result.status)

    @route.get(
        "/destinations/{destination_id}/deliveries",
        url_name="list_webhook_deliveries",
        response=PaginatedResponseSchema[schema.DeliverySchema],
        throttle=UserDefaultThrottle(),
    )
    @paginate(PageNumberPaginationExtra, page_size=20)
    def list_deliveries(
        self,
        slug: str,
        destination_id: UUID,
        params: t.Annotated[schema.DeliveryFilterSchema, Query(...)],
    ) -> QuerySet[Delivery]:
        """List the deliveries of a destination, newest first. Filter by status."""
        destination = self.get_destination(slug, destination_id)
        return params.filter(destination.deliveries.select_related("event").order_by("-created_at"))
