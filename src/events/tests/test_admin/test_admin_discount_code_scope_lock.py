"""The Django admin locks the targets of a discount code scope before it writes the code (#1812)."""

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

    with patch("events.admin.discount_code.lock_scope_targets", side_effect=record_lock) as lock:
        site._registry[DiscountCode].save_model(request, code, form, change=False)

    assert calls == ["lock"]
    lock.assert_called_once_with(organization, series_ids=[event_series.pk], event_ids=[event.pk], tier_ids=[tier.pk])
    assert DiscountCode.objects.filter(code="ADMINLOCK").exists()


def _saved_code(organization: Organization) -> DiscountCode:
    return DiscountCode.objects.create(
        code="ADMINEDIT",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
    )


def _change_form(code: DiscountCode, changed: list[str], **cleaned: t.Any) -> MagicMock:
    form = MagicMock()
    form.instance = code
    form.fields = {}  # no editable column besides the auto_now stamp: the save writes ``updated_at`` only
    form.changed_data = changed
    form.cleaned_data = {"series": [], "events": [], "tiers": [], **cleaned}
    return form


def test_save_model_on_change_locks_the_scope_before_the_save_when_the_scope_changed(
    rf: RequestFactory, superuser: RevelUser, organization: Organization, event: Event
) -> None:
    tier = TicketTier.objects.create(event=event, name="VIP", price=0)
    code = _saved_code(organization)
    old_updated_at = code.updated_at
    form = _change_form(code, ["tiers"], tiers=[tier])
    request = rf.post("/")
    request.user = superuser
    calls: list[str] = []

    def record_lock(*args: t.Any, **kwargs: t.Any) -> None:
        calls.append("lock")
        assert DiscountCode.objects.get(pk=code.pk).updated_at == old_updated_at  # before the save

    with patch("events.admin.discount_code.lock_scope_targets", side_effect=record_lock) as lock:
        site._registry[DiscountCode].save_model(request, code, form, change=True)

    assert calls == ["lock"]
    lock.assert_called_once_with(organization, series_ids=[], event_ids=[], tier_ids=[tier.pk])
    assert DiscountCode.objects.get(pk=code.pk).updated_at > old_updated_at


def test_save_model_on_change_takes_no_scope_lock_when_the_scope_did_not_change(
    rf: RequestFactory, superuser: RevelUser, organization: Organization
) -> None:
    code = _saved_code(organization)
    form = _change_form(code, ["max_uses"])
    request = rf.post("/")
    request.user = superuser

    with patch("events.admin.discount_code.lock_scope_targets") as lock:
        site._registry[DiscountCode].save_model(request, code, form, change=True)

    lock.assert_not_called()
