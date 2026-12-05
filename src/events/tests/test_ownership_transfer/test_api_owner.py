"""Owner-side ownership transfer API (#1668)."""

import typing as t

import pytest
from django.test import Client
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferStatus

from ._api_helpers import client_for, impersonated_client_for, make_transfer, post

pytestmark = pytest.mark.django_db

START = {
    "recipient_email": "Recipient@example.com",
    "recipient_email_confirm": "recipient@example.com",
    "previous_owner_role": "stay_staff",
    "password": "pass",
    "acknowledge": True,
}


@pytest.fixture(autouse=True)
def flag_on(settings: Settings) -> None:
    settings.FEATURE_ORGANIZATION_TRANSFER = True


@pytest.fixture
def url(organization: Organization) -> str:
    return f"/api/organization-admin/{organization.slug}/ownership-transfer"


@pytest.fixture
def owner_client(organization_owner_user: RevelUser) -> Client:
    return client_for(organization_owner_user)


@pytest.mark.parametrize("method", ["post", "get", "delete"])
def test_flag_off_is_404(settings: Settings, owner_client: Client, url: str, method: str) -> None:
    settings.FEATURE_ORGANIZATION_TRANSFER = False
    kwargs: dict[str, t.Any] = {"data": START, "content_type": "application/json"} if method == "post" else {}
    assert getattr(owner_client, method)(url, **kwargs).status_code == 404


def test_flag_on_control(owner_client: Client, url: str) -> None:
    assert post(owner_client, url, START).status_code == 201


def test_start_happy_path(owner_client: Client, url: str, organization: Organization) -> None:
    response = post(owner_client, url, START)
    assert response.status_code == 201, response.content
    body = response.json()
    assert body["status"] == "pending_confirmation"
    assert body["recipient_email"] == "recipient@example.com"
    assert body["organization"]["slug"] == organization.slug
    assert not {"admin_reason", "initiated_by", "ended_by", "token"} & body.keys()
    assert OrganizationOwnershipTransfer.objects.filter(organization=organization).count() == 1


def test_start_by_staff_non_owner_is_403(organization_staff_user: RevelUser, staff_member: t.Any, url: str) -> None:
    response = post(client_for(organization_staff_user), url, START)
    assert response.status_code == 403
    assert not OrganizationOwnershipTransfer.objects.exists()


def test_start_wrong_password(owner_client: Client, url: str) -> None:
    response = post(owner_client, url, {**START, "password": "wrong"})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_password"
    assert not OrganizationOwnershipTransfer.objects.exists()


def test_start_email_mismatch_code(owner_client: Client, url: str) -> None:
    response = post(owner_client, url, {**START, "recipient_email_confirm": "other@example.com"})
    assert response.status_code == 400
    assert response.json()["code"] == "email_mismatch"
    assert response.json()["detail"]


def test_second_start_is_already_open(owner_client: Client, url: str) -> None:
    assert post(owner_client, url, START).status_code == 201
    response = post(owner_client, url, START)
    assert response.status_code == 400
    assert response.json()["code"] == "already_open"


def test_get_returns_open_transfer_then_404(
    owner_client: Client, url: str, organization: Organization, organization_owner_user: RevelUser
) -> None:
    assert owner_client.get(url).status_code == 404
    transfer = make_transfer(organization, organization_owner_user)
    response = owner_client.get(url)
    assert response.status_code == 200
    assert response.json()["id"] == str(transfer.id)
    assert response.json()["from_user"] == organization_owner_user.display_name
    assert "admin_reason" not in response.json()


def test_delete_cancels(
    owner_client: Client, url: str, organization: Organization, organization_owner_user: RevelUser
) -> None:
    transfer = make_transfer(organization, organization_owner_user)
    assert owner_client.delete(url).status_code == 204
    transfer.refresh_from_db()
    assert transfer.status == OwnershipTransferStatus.CANCELLED
    assert owner_client.delete(url).status_code == 404


def test_staff_cannot_read_or_cancel(
    organization_staff_user: RevelUser, staff_member: t.Any, url: str, organization: Organization
) -> None:
    client = client_for(organization_staff_user)
    assert client.get(url).status_code == 403
    assert client.delete(url).status_code == 403


@pytest.mark.parametrize("method", ["post", "delete", "get"])
def test_impersonated_session_is_refused(
    organization_owner_user: RevelUser, superuser: RevelUser, url: str, method: str
) -> None:
    client = impersonated_client_for(organization_owner_user, superuser)
    kwargs: dict[str, t.Any] = {"data": START, "content_type": "application/json"} if method == "post" else {}
    response = getattr(client, method)(url, **kwargs)
    assert response.status_code == 403, response.content
    assert response.json()["code"] == "impersonated_session"
    assert not OrganizationOwnershipTransfer.objects.exists()
