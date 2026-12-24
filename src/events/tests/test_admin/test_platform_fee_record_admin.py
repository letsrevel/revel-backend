"""The admin of the platform fee records is read-only, and it does not block an organization delete."""

import typing as t
from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Organization, PlatformFeeRecord

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


@pytest.fixture
def record(organization: Organization) -> PlatformFeeRecord:
    return PlatformFeeRecord.objects.create(
        organization=organization,
        source=PlatformFeeRecord.Source.TICKET,
        status=PlatformFeeRecord.Status.SUCCEEDED,
        paid_at=timezone.now(),
        amount=Decimal("17.19"),
        currency="EUR",
        platform_fee=Decimal("4.07"),
        stripe_payment_intent_id="pi_admin_record",
    )


def _url(page: str, *args: t.Any) -> str:
    return reverse(f"admin:events_platformfeerecord_{page}", args=args)


def test_the_list_and_the_detail_page_open(admin_client: Client, record: PlatformFeeRecord) -> None:
    changelist = admin_client.get(_url("changelist"))
    detail = admin_client.get(_url("change", record.pk))

    assert changelist.status_code == 200
    assert _url("change", record.pk) in changelist.content.decode()
    assert detail.status_code == 200
    assert "pi_admin_record" in detail.content.decode()


def test_a_record_cannot_be_added(admin_client: Client) -> None:
    assert admin_client.get(_url("add")).status_code == 403
    assert admin_client.post(_url("add"), {}).status_code == 403
    assert not PlatformFeeRecord.objects.exists()


def test_a_record_cannot_be_changed(admin_client: Client, record: PlatformFeeRecord) -> None:
    data = {
        "organization": str(record.organization_id),
        "source": record.source,
        "status": record.status,
        "paid_at_0": "2026-05-14",
        "paid_at_1": "12:00:00",
        "amount": "17.19",
        "currency": "EUR",
        "platform_fee": "0.01",
        "stripe_payment_intent_id": "pi_admin_record",
    }

    response = admin_client.post(_url("change", record.pk), data)

    assert response.status_code == 403
    record.refresh_from_db()
    assert record.platform_fee == Decimal("4.07")


def test_a_record_cannot_be_deleted(admin_client: Client, record: PlatformFeeRecord) -> None:
    own_page = admin_client.post(_url("delete", record.pk), {"post": "yes"})
    admin_client.post(
        _url("changelist"), {"action": "delete_selected", "_selected_action": [str(record.pk)], "post": "yes"}
    )

    assert own_page.status_code == 403
    assert PlatformFeeRecord.objects.filter(pk=record.pk).exists()


def test_deleting_the_organization_keeps_the_record(
    admin_client: Client, organization: Organization, record: PlatformFeeRecord
) -> None:
    response = admin_client.post(reverse("admin:events_organization_delete", args=[organization.pk]), {"post": "yes"})

    assert response.status_code == 302
    assert not Organization.objects.filter(pk=organization.pk).exists()
    record.refresh_from_db()
    assert record.organization_id is None
