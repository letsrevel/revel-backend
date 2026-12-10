"""The Django admin locks the series of a discount code scope before it writes the code (#1812)."""

import typing as t
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import site
from django.test import RequestFactory

from accounts.models import RevelUser
from events.models import Event, EventSeries, Organization, TicketTier
from events.models.discount_code import DiscountCode

pytestmark = pytest.mark.django_db


def test_save_model_locks_the_scope_series_before_the_code_row(
    rf: RequestFactory, superuser: RevelUser, organization: Organization, event: Event, event_series: EventSeries
) -> None:
    tier = TicketTier.objects.create(event=event, name="VIP", price=0)
    code = DiscountCode(
        code="ADMINLOCK",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
    )
    form = MagicMock()
    form.cleaned_data = {"series": [event_series], "events": [event], "tiers": [tier]}
    calls: list[str] = []
    request = rf.post("/")
    request.user = superuser

    def record_lock(*args: t.Any, **kwargs: t.Any) -> None:
        calls.append("lock")
        assert not DiscountCode.objects.filter(code="ADMINLOCK").exists()  # before the code row write

    with patch("events.admin.discount_code.lock_series_for_scope", side_effect=record_lock) as lock:
        site._registry[DiscountCode].save_model(request, code, form, change=False)

    assert calls == ["lock"]
    lock.assert_called_once_with(organization, series_ids=[event_series.pk], event_ids=[event.pk], tier_ids=[tier.pk])
    assert DiscountCode.objects.filter(code="ADMINLOCK").exists()
