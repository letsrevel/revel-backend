"""The admin keeps ``scope_required`` in step with an explicit scope edit (#1812)."""

from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse

from accounts.models import RevelUser
from events import models
from events.tests.test_admin.test_admin_edit_guard import (  # noqa: PLC2701
    _round_trip,
    no_manifest_storage,  # noqa: F401
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_manifest_storage")]


def _code(organization: models.Organization, *, scope_required: bool = False) -> models.DiscountCode:
    return models.DiscountCode.objects.create(
        code="ADM",
        organization=organization,
        discount_type=models.DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10.00"),
        scope_required=scope_required,
    )


def test_add_with_a_scope_sets_the_flag(
    client: Client, superuser: RevelUser, organization: models.Organization, event: models.Event
) -> None:
    client.force_login(superuser)

    response = _round_trip(
        client,
        reverse("admin:events_discountcode_add"),
        edit={
            "code": "NEWCODE",
            "organization": str(organization.pk),
            "discount_type": "percentage",
            "discount_value": "10",
            "max_uses_per_user": "1",
            "events": str(event.pk),
        },
    )

    assert response.status_code == 302
    assert models.DiscountCode.objects.get(code="NEWCODE").scope_required is True


def test_change_that_clears_the_scope_resets_the_flag(
    client: Client, superuser: RevelUser, organization: models.Organization, event: models.Event
) -> None:
    client.force_login(superuser)
    dc = _code(organization, scope_required=True)
    dc.events.set([event])

    response = _round_trip(client, reverse("admin:events_discountcode_change", args=[dc.pk]), drop={"events"})

    assert response.status_code == 302
    dc.refresh_from_db()
    assert not dc.events.exists()
    assert dc.scope_required is False


def test_scalar_change_keeps_a_valid_nowhere_code_valid_nowhere(
    client: Client, superuser: RevelUser, organization: models.Organization
) -> None:
    client.force_login(superuser)
    dc = _code(organization, scope_required=True)

    response = _round_trip(
        client, reverse("admin:events_discountcode_change", args=[dc.pk]), edit={"discount_value": "20"}
    )

    assert response.status_code == 302
    dc.refresh_from_db()
    assert dc.discount_value == Decimal("20.00")
    assert dc.scope_required is True
