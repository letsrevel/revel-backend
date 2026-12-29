"""Controller for recurring event management."""

import typing as t
from uuid import UUID

from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja import Body
from ninja.errors import HttpError
from ninja_extra import route

from common.api_controller import api_controller
from common.authentication import ScopedJWTAuth
from common.schema import ErrorDetail, ValidationErrorResponse
from common.throttling import UserDefaultThrottle, WriteThrottle
from events import models, schema
from events.controllers.permissions import OrganizationPermission, can_change_org
from events.service import recurrence_service
from events.service.recurrence_service import PropagateScope
from oauth.permissions import RequireScope

from .base import OrganizationAdminBaseController


@api_controller(
    "/organization-admin/{slug}",
    auth=ScopedJWTAuth(),
    tags=["Organization Admin"],
    throttle=WriteThrottle(),
    permissions=[RequireScope("org:read"), OrganizationPermission("edit_event_series")],
)
class OrganizationAdminRecurringEventsController(OrganizationAdminBaseController):
    """Recurring event management endpoints.

    Handles creation of recurring events, template editing with propagation,
    recurrence rule updates, occurrence cancellation, manual generation,
    pause/resume, admin detail retrieval, and cadence-drift detection.
    """

    def _request(self) -> HttpRequest:
        return t.cast(HttpRequest, self.context.request)  # type: ignore[union-attr]

    def _get_series(self, slug: str, series_id: UUID) -> models.EventSeries:
        """Fetch series and validate it belongs to the organization."""
        organization = self.get_one(slug)
        return get_object_or_404(
            models.EventSeries.objects.select_related(
                "recurrence_rule",
                "template_event",
                "template_event__venue",
            ),
            id=series_id,
            organization=organization,
        )

    @route.post(
        "/create-recurring-event",
        url_name="create_recurring_event",
        response={
            201: schema.EventSeriesRecurrenceDetailSchema,
            400: ValidationErrorResponse,
            409: schema.OrgVisibilityTooLowSchema | ErrorDetail,
        },
        permissions=[RequireScope("org:read"), OrganizationPermission("create_event")],
    )
    def create_recurring_event(
        self, slug: str, payload: schema.RecurringEventCreateSchema
    ) -> tuple[int, models.EventSeries]:
        """Create a recurring event series with template and initial generation."""
        organization = self.get_one(slug)
        series = recurrence_service.create_recurring_event_series(
            organization,
            recurrence_data=payload.recurrence.model_dump(),
            series_name=payload.series_name,
            series_description=payload.series_description,
            auto_publish=payload.auto_publish,
            generation_window_weeks=payload.generation_window_weeks,
            # series_pass_links is meaningless on a recurring template: the coverage gate
            # (validate_events_coverable) already rejects series passes on recurring series.
            event_data=payload.event.model_dump(exclude={"event_series_id", "series_pass_links", "org_visibility"}),
            org_visibility_target=payload.event.org_visibility,
            can_change_org=can_change_org(self._request(), organization),
        )
        return 201, series

    @route.patch(
        "/event-series/{series_id}/template",
        url_name="update_series_template",
        response={
            200: schema.EventSeriesRecurrenceDetailSchema,
            400: ValidationErrorResponse | ErrorDetail,
            409: schema.OrgVisibilityTooLowSchema,
        },
    )
    def update_template(
        self,
        slug: str,
        series_id: UUID,
        payload: schema.TemplateEditSchema,
        propagate: PropagateScope = PropagateScope.NONE,
    ) -> models.EventSeries:
        """Update the series template event, optionally propagating to future occurrences.

        Use the `propagate` query parameter:
        - "none" (default): only the template is updated; next generation picks up changes.
        - "future_unmodified": update future occurrences that haven't been manually edited.
        - "all_future": update all future occurrences, including manually edited ones.

        Only safe fields are propagated (name, description, visibility, etc.).
        Date/time, status, FK, and slug fields are per-occurrence and never propagated.
        The template is bound to its series and venue at creation time; use dedicated
        endpoints if those associations must change.
        """
        series = self._get_series(slug, series_id)
        try:
            return recurrence_service.update_template(
                series, payload, scope=propagate, can_change_org=can_change_org(self._request(), series.organization)
            )
        except ValueError as exc:
            raise HttpError(400, str(exc)) from exc

    @route.patch(
        "/event-series/{series_id}/recurrence",
        url_name="update_series_recurrence",
        response={200: schema.EventSeriesRecurrenceDetailSchema, 400: ValidationErrorResponse},
    )
    def update_recurrence(
        self, slug: str, series_id: UUID, payload: schema.EventSeriesRecurrenceUpdateSchema
    ) -> models.EventSeries:
        """Update recurrence rule and/or series settings."""
        series = self._get_series(slug, series_id)
        recurrence_data = payload.recurrence.model_dump(exclude_unset=True) if payload.recurrence else None
        return recurrence_service.update_series_recurrence(
            series,
            auto_publish=payload.auto_publish,
            generation_window_weeks=payload.generation_window_weeks,
            recurrence_data=recurrence_data,
        )

    @route.post(
        "/event-series/{series_id}/cancel-occurrence",
        url_name="cancel_series_occurrence",
        response={200: schema.EventSeriesRecurrenceDetailSchema},
    )
    def cancel_occurrence(
        self, slug: str, series_id: UUID, payload: schema.CancelOccurrenceSchema
    ) -> models.EventSeries:
        """Cancel a single occurrence. Adds to exdates and cancels materialized event if present."""
        series = self._get_series(slug, series_id)
        recurrence_service.cancel_occurrence(series, payload.occurrence_date)
        series.refresh_from_db()
        return series

    @route.post(
        "/event-series/{series_id}/generate",
        url_name="generate_series_events",
        response={200: list[schema.GeneratedEventSchema], 409: schema.OrgVisibilityTooLowSchema | ErrorDetail},
    )
    def generate_events(
        self,
        slug: str,
        series_id: UUID,
        payload: t.Annotated[schema.GenerateSeriesEventsSchema | None, Body(None)] = None,
    ) -> list[models.Event]:
        """Manually generate events for the series within the rolling window."""
        series = self._get_series(slug, series_id)
        until = payload.until if payload else None
        events = recurrence_service.generate_series_events(
            series,
            until_override=until,
            org_visibility_target=payload.org_visibility if payload else None,
            on_low_org="raise",
            can_change_org=can_change_org(self._request(), series.organization),
        )
        # Re-fetch with full() so EventDetailSchema (incl. compliance) doesn't query per event.
        fetched = models.Event.objects.full().without_checkboxes().in_bulk([event.pk for event in events])
        return [fetched[event.pk] for event in events]

    @route.get(
        "/event-series/{series_id}",
        url_name="get_series_detail",
        response=schema.EventSeriesRecurrenceDetailSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_series_detail(self, slug: str, series_id: UUID) -> models.EventSeries:
        """Return the full admin detail for a recurring series.

        This is the read counterpart to the PATCH/POST endpoints that also
        return ``EventSeriesRecurrenceDetailSchema``: the FE dashboard needs
        the same shape on page load without having to issue a no-op mutation
        to read it back.
        """
        return self._get_series(slug, series_id)

    @route.get(
        "/event-series/{series_id}/drift",
        url_name="get_series_drift",
        response=schema.EventSeriesDriftSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_series_drift(self, slug: str, series_id: UUID) -> schema.EventSeriesDriftSchema:
        """Return occurrences whose start doesn't match the current recurrence rule.

        After a cadence change, already-materialized future occurrences keep
        their old dates. This endpoint computes — server-side, against the
        authoritative ``dateutil.rrule`` — which of those occurrences are now
        off-cadence, so the admin UI can highlight them and surface a bulk
        "cancel stale dates" action.
        """
        series = self._get_series(slug, series_id)
        return schema.EventSeriesDriftSchema(stale_occurrences=recurrence_service.detect_cadence_drift(series))

    @route.get(
        "/event-series/{series_id}/template-event",
        url_name="get_series_template_event",
        response=schema.EventDetailSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_series_template_event(self, slug: str, series_id: UUID) -> models.Event:
        """Return the full EventDetailSchema for the series template event.

        The public ``GET /events/{event_id}`` endpoint filters ``is_template=True``
        events out via ``Event.objects.for_user()``, so the admin dashboard's
        TemplateEditDialog cannot use it to load the template's full surface
        (visibility, capacity, toggles, etc.). This dedicated path returns the
        template directly, gated by ``edit_event_series`` on the organization.
        """
        series = self._get_series(slug, series_id)
        if not series.template_event_id:
            raise HttpError(404, str(_("Series has no template event.")))
        return get_object_or_404(models.Event.objects.full(), pk=series.template_event_id)

    @route.post(
        "/event-series/{series_id}/pause",
        url_name="pause_series",
        response=schema.EventSeriesRecurrenceDetailSchema,
    )
    def pause_series(self, slug: str, series_id: UUID) -> models.EventSeries:
        """Pause generation without cancelling existing events."""
        series = self._get_series(slug, series_id)
        recurrence_service.pause_series(series)
        series.refresh_from_db()
        return series

    @route.post(
        "/event-series/{series_id}/resume",
        url_name="resume_series",
        response=schema.EventSeriesRecurrenceDetailSchema,
    )
    def resume_series(self, slug: str, series_id: UUID) -> models.EventSeries:
        """Resume generation for a paused series."""
        series = self._get_series(slug, series_id)
        recurrence_service.resume_series(series)
        series.refresh_from_db()
        return series
