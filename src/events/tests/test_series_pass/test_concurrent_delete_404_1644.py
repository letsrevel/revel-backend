"""A row deleted between its load and its locked re-read answers 404, not 500 (#1644).

The update flows load the row, then read it again under ``select_for_update``. A delete that commits between the two
reads makes the locked read find no row. The locked read raises ``Http404``, which the API answers with its static
"Not found." body.
"""

import typing as t
from decimal import Decimal
from unittest.mock import patch

import orjson
import pytest
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from common.utils import update_db_instance
from events.models import DiscountCode, Event, EventSeries, Organization, SeriesPass
from events.service import discount_code_service, event_update_service

pytestmark = pytest.mark.django_db


def _delete_then_lock(series_pass: SeriesPass) -> t.Any:
    """Delete the pass just before the service's locked re-read, as a concurrent delete that commits first would."""

    def delete_then_lock(*args: t.Any, **kwargs: t.Any) -> t.Any:
        SeriesPass.objects.filter(pk=series_pass.pk).delete()
        return get_object_or_404(*args, **kwargs)

    return patch("events.service.series_pass_admin_service.get_object_or_404", side_effect=delete_then_lock)


def test_a_pass_deleted_before_the_locked_update_answers_404(
    series_pass: SeriesPass, event_series: EventSeries, organization_owner_user: RevelUser
) -> None:
    client = Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(organization_owner_user).access_token}")  # type: ignore[attr-defined]
    url = reverse("api:update_series_pass", kwargs={"series_id": event_series.pk, "pass_id": series_pass.pk})

    with _delete_then_lock(series_pass):
        response = client.patch(url, data=orjson.dumps({"name": "Renamed"}), content_type="application/json")

    assert response.status_code == 404, response.content
    assert response.json() == {"detail": "Not found."}


def test_the_shared_update_helper_raises_http404_for_a_deleted_row(series_pass: SeriesPass) -> None:
    SeriesPass.objects.filter(pk=series_pass.pk).delete()

    with pytest.raises(Http404):
        update_db_instance(series_pass, name="Renamed")


def test_a_status_change_of_a_deleted_event_raises_http404(event: Event) -> None:
    Event.objects.filter(pk=event.pk).delete()

    with pytest.raises(Http404):
        event_update_service.update_status(event, Event.EventStatus.CLOSED)


def test_a_delete_of_a_discount_code_deleted_meanwhile_raises_http404(organization: Organization) -> None:
    code = DiscountCode.objects.create(
        code="GONE",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10.00"),
    )
    DiscountCode.objects.filter(pk=code.pk).delete()

    with pytest.raises(Http404):
        discount_code_service.delete_discount_code(code)
