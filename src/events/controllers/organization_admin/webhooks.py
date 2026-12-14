"""Org-admin webhook destination endpoints (#1682).

Gated by the ``manage_webhooks`` staff permission. Session-only: the controller is deliberately absent from
the app-token allow-list. The credentials are write-only and no response carries them.
"""

import typing as t
from uuid import UUID

from django.conf import settings
from django.db.models import QuerySet
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from ninja import Query
from ninja_extra import route
from ninja_extra.context import RouteContext
from ninja_extra.pagination import PageNumberPaginationExtra, PaginatedResponseSchema, paginate

from common.api_controller import api_controller
from common.authentication import I18nJWTAuth
from common.permissions import NotImpersonated, NotTenantSession
from common.throttling import UserDefaultThrottle, WebhookSecretRotateThrottle, WebhookTestSendThrottle, WriteThrottle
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
# Routes that set a destination's target or credentials, or show a signing secret, outlive the session.
CREDENTIAL_PERMISSIONS = [*WRITE_PERMISSIONS, NotTenantSession]


@api_controller(
    "/organization-admin/{slug}/webhooks",
    auth=I18nJWTAuth(),
    tags=["Organization Admin"],
    throttle=WriteThrottle(),
    permissions=READ_PERMISSIONS,
)
class OrganizationAdminWebhooksController(OrganizationAdminBaseController):
    """Manage the webhook destinations of an organization."""

    def _destinations(self, slug: str) -> QuerySet[Destination]:
        """Return the organization destinations. Generic ones are hidden while ``WEBHOOKS_GENERIC_ENABLED`` is off."""
        queryset = self.get_one(slug).webhook_destinations.filter(scope=Destination.Scope.ORGANIZATION)
        if not settings.WEBHOOKS_GENERIC_ENABLED:
            queryset = queryset.exclude(provider=Destination.Provider.GENERIC)
        return queryset

    def _no_store(self) -> None:
        """Mark the response as not cacheable: its body holds a signing secret."""
        t.cast(HttpResponse, t.cast(RouteContext, self.context).response)["Cache-Control"] = "no-store"

    def get_destination(self, slug: str, destination_id: UUID) -> Destination:
        """Return an organization destination. A destination of another organization is a 404."""
        return get_object_or_404(self._destinations(slug), pk=destination_id)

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
        return self._destinations(slug).order_by("created_at")

    @route.post(
        "/destinations",
        url_name="create_webhook_destination",
        response={201: schema.DestinationCreatedSchema, **ERRORS},
        permissions=CREDENTIAL_PERMISSIONS,
    )
    def create_destination(
        self, slug: str, payload: schema.DestinationCreateSchema
    ) -> tuple[int, schema.DestinationCreatedSchema]:
        """Create a destination. The credentials are checked first and are never returned.

        A generic destination also returns its signing secret. This is the only time the secret is shown.

        Refused (403) in a session issued on a custom domain.
        """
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
        self._no_store()
        created = schema.DestinationCreatedSchema.model_validate(destination, from_attributes=True)
        created.secret = org_destinations.created_secret(destination)
        return 201, created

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
        permissions=CREDENTIAL_PERMISSIONS,
    )
    def update_destination(
        self, slug: str, destination_id: UUID, payload: schema.DestinationUpdateSchema
    ) -> Destination:
        """Update a destination. Submitted credential fields are merged over the stored ones.

        After an ownership transfer only the owner can change the destination (403 ``owner_review_required``).

        Refused (403) in a session issued on a custom domain.
        """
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
        """Enable a destination and clear its failure counters. A destination a Revel admin disabled stays off.

        After an ownership transfer only the owner can enable a destination (403 ``owner_review_required``).
        """
        destination = self.get_destination(slug, destination_id)
        org_destinations.enable_destination(destination, self.user())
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

        A destination a Revel admin disabled gets no test. After an ownership transfer only the owner can test it
        (403 ``owner_review_required``).
        """
        result = org_destinations.test_destination(self.get_destination(slug, destination_id), self.user())
        return schema.TestSendResultSchema(ok=result.ok, error_class=result.error_class, status=result.status)

    @route.post(
        "/destinations/{destination_id}/rotate-secret",
        url_name="rotate_webhook_destination_secret",
        response={200: schema.RotatedSecretSchema, 400: WebhookErrorSchema},
        permissions=CREDENTIAL_PERMISSIONS,
        throttle=WebhookSecretRotateThrottle(),
    )
    def rotate_destination_secret(self, slug: str, destination_id: UUID) -> schema.RotatedSecretSchema:
        """Make a new signing secret for a generic destination. This is the only time the new secret is shown.

        The old secret keeps signing next to the new one for 24 hours. Only one old secret is kept: a second rotation
        inside the 24 hours drops the oldest secret at once. After an ownership transfer only the owner can rotate
        (403 ``owner_review_required``).

        Refused (403) in a session issued on a custom domain.
        """
        destination = self.get_destination(slug, destination_id)
        secret = org_destinations.rotate_secret(destination, self.user())
        self._no_store()
        return schema.RotatedSecretSchema(secret=secret)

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
