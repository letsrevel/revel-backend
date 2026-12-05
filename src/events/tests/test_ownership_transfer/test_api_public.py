"""Public and recipient ownership transfer API (#1668)."""

import typing as t

import pytest
from django.test import Client
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferStatus

from ._api_helpers import Purpose, client_for, impersonated_client_for, issue, make_transfer, post

pytestmark = pytest.mark.django_db

BASE = "/api/ownership-transfers"
Status = OwnershipTransferStatus


@pytest.fixture(autouse=True)
def flag_on(settings: Settings) -> None:
    settings.FEATURE_ORGANIZATION_TRANSFER = True


@pytest.fixture
def recipient(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="recipient", email="recipient@example.com", password="pass", email_verified=True
    )


@pytest.fixture
def offered(organization: Organization, organization_owner_user: RevelUser) -> OrganizationOwnershipTransfer:
    return make_transfer(organization, organization_owner_user, status=Status.OFFERED)


def _body(token: str, **extra: t.Any) -> dict[str, t.Any]:
    return {"token": token, **extra}


ACCEPT = {"acknowledge": True}


@pytest.mark.parametrize(
    ("method", "path", "needs_token"),
    [
        ("post", "/confirm", True),
        ("post", "/offer", True),
        ("post", "/accept", True),
        ("post", "/cancel", True),
        ("get", "/mine", False),
        ("post", "/00000000-0000-0000-0000-000000000001/cancel", False),
    ],
)
def test_flag_off_is_404(settings: Settings, recipient: RevelUser, method: str, path: str, needs_token: bool) -> None:
    settings.FEATURE_ORGANIZATION_TRANSFER = False
    client = client_for(recipient)
    kwargs: dict[str, t.Any] = {}
    if method == "post":
        kwargs = {"data": {"token": "x", **ACCEPT}, "content_type": "application/json"}
    assert getattr(client, method)(BASE + path, **kwargs).status_code == 404


def test_flag_on_control_mine(recipient: RevelUser) -> None:
    assert client_for(recipient).get(f"{BASE}/mine").status_code == 200


def test_confirm_moves_to_offered_and_token_is_single_use(
    organization: Organization, organization_owner_user: RevelUser
) -> None:
    transfer = make_transfer(organization, organization_owner_user)
    token = issue(transfer, Purpose.CONFIRM)
    response = post(Client(), f"{BASE}/confirm", _body(token))
    assert response.status_code == 200, response.content
    assert response.json()["status"] == "offered"
    transfer.refresh_from_db()
    assert transfer.status == Status.OFFERED
    again = post(Client(), f"{BASE}/confirm", _body(token))
    assert again.status_code == 400
    assert again.json()["code"] == "invalid_token"


def test_confirm_unknown_token(db: None) -> None:
    response = post(Client(), f"{BASE}/confirm", _body("nope"))
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_token"


def test_offer_preview_is_anonymous_and_keeps_token(offered: OrganizationOwnershipTransfer) -> None:
    token = issue(offered, Purpose.OFFER)
    for _ in range(2):
        response = post(Client(), f"{BASE}/offer", _body(token))
        assert response.status_code == 200, response.content
    body = response.json()
    assert body["organization"]["slug"] == offered.organization.slug
    assert body["previous_owner_role"] == "stay_staff"
    assert body["connected_integrations"] == []
    flat = str(body)
    for hidden in ("recipient_email", "admin_reason", "recipient@example.com", offered.from_user_email):
        assert hidden not in flat


def test_offer_preview_lists_integrations(offered: OrganizationOwnershipTransfer) -> None:
    from integrations.models import PlatformConnection

    PlatformConnection.objects.create(
        organization=offered.organization, provider="eventbrite", access_token="a", remote_account_id="1"
    )
    response = post(Client(), f"{BASE}/offer", _body(issue(offered, Purpose.OFFER)))
    assert response.json()["connected_integrations"] == ["eventbrite"]


def test_offer_preview_of_confirm_token_is_invalid(offered: OrganizationOwnershipTransfer) -> None:
    response = post(Client(), f"{BASE}/offer", _body(issue(offered, Purpose.CONFIRM)))
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_token"


def test_accept_by_right_user(offered: OrganizationOwnershipTransfer, recipient: RevelUser) -> None:
    token = issue(offered, Purpose.OFFER)
    response = post(client_for(recipient), f"{BASE}/accept", _body(token, **ACCEPT))
    assert response.status_code == 200, response.content
    assert response.json()["status"] == "accepted"
    assert response.json()["completes_at"] is not None
    offered.refresh_from_db()
    assert offered.to_user == recipient


def test_accept_requires_login(offered: OrganizationOwnershipTransfer) -> None:
    response = post(Client(), f"{BASE}/accept", _body(issue(offered, Purpose.OFFER), **ACCEPT))
    assert response.status_code == 401


def test_accept_requires_acknowledge(offered: OrganizationOwnershipTransfer, recipient: RevelUser) -> None:
    response = post(client_for(recipient), f"{BASE}/accept", _body(issue(offered, Purpose.OFFER), acknowledge=False))
    assert response.status_code == 400
    assert response.json()["code"] == "acknowledgement_required"


def test_accept_wrong_email(offered: OrganizationOwnershipTransfer, django_user_model: type[RevelUser]) -> None:
    other = django_user_model.objects.create_user(
        username="other", email="other@example.com", password="pass", email_verified=True
    )
    response = post(client_for(other), f"{BASE}/accept", _body(issue(offered, Purpose.OFFER), **ACCEPT))
    assert response.status_code == 400
    assert response.json()["code"] == "email_mismatch"


def test_accept_by_recipient_who_owns_another_org(offered: OrganizationOwnershipTransfer, recipient: RevelUser) -> None:
    Organization.objects.create(name="Mine", slug="mine", owner=recipient)
    token = issue(offered, Purpose.OFFER)
    response = post(client_for(recipient), f"{BASE}/accept", _body(token, **ACCEPT))
    assert response.status_code == 400
    assert response.json()["code"] == "cannot_own"
    offered.refresh_from_db()
    assert offered.status == Status.OFFERED


def test_accept_positive_control_without_other_org(
    offered: OrganizationOwnershipTransfer, recipient: RevelUser
) -> None:
    assert not Organization.objects.filter(owner=recipient).exists()
    response = post(client_for(recipient), f"{BASE}/accept", _body(issue(offered, Purpose.OFFER), **ACCEPT))
    assert response.status_code == 200


def test_accept_impersonated_is_refused(
    offered: OrganizationOwnershipTransfer, recipient: RevelUser, superuser: RevelUser
) -> None:
    client = impersonated_client_for(recipient, superuser)
    response = post(client, f"{BASE}/accept", _body(issue(offered, Purpose.OFFER), **ACCEPT))
    assert response.status_code == 403
    assert response.json()["code"] == "impersonated_session"
    offered.refresh_from_db()
    assert offered.status == Status.OFFERED


def test_cancel_by_token(offered: OrganizationOwnershipTransfer) -> None:
    token = issue(offered, Purpose.CANCEL)
    response = post(Client(), f"{BASE}/cancel", _body(token))
    assert response.status_code == 204
    offered.refresh_from_db()
    assert offered.status == Status.CANCELLED
    assert post(Client(), f"{BASE}/cancel", _body(token)).status_code == 400


def test_cancel_by_recipient(offered: OrganizationOwnershipTransfer, recipient: RevelUser) -> None:
    response = post(client_for(recipient), f"{BASE}/{offered.id}/cancel")
    assert response.status_code == 204
    offered.refresh_from_db()
    assert offered.status == Status.CANCELLED


def test_cancel_by_recipient_wrong_user_is_404(
    offered: OrganizationOwnershipTransfer, django_user_model: type[RevelUser]
) -> None:
    other = django_user_model.objects.create_user(
        username="other", email="other@example.com", password="pass", email_verified=True
    )
    assert post(client_for(other), f"{BASE}/{offered.id}/cancel").status_code == 404
    offered.refresh_from_db()
    assert offered.status == Status.OFFERED


def test_cancel_by_recipient_impersonated_is_refused(
    offered: OrganizationOwnershipTransfer, recipient: RevelUser, superuser: RevelUser
) -> None:
    response = post(impersonated_client_for(recipient, superuser), f"{BASE}/{offered.id}/cancel")
    assert response.status_code == 403
    assert response.json()["code"] == "impersonated_session"


def test_mine_lists_offer_for_verified_recipient(
    offered: OrganizationOwnershipTransfer, recipient: RevelUser, django_user_model: type[RevelUser]
) -> None:
    response = client_for(recipient).get(f"{BASE}/mine")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [str(offered.id)]
    assert "admin_reason" not in response.json()[0]
    stranger = django_user_model.objects.create_user(
        username="stranger", email="stranger@example.com", password="pass", email_verified=True
    )
    assert client_for(stranger).get(f"{BASE}/mine").json() == []


def test_mine_hides_offer_from_unverified_recipient(
    offered: OrganizationOwnershipTransfer, recipient: RevelUser
) -> None:
    RevelUser.objects.filter(pk=recipient.pk).update(email_verified=False)
    recipient.refresh_from_db()
    assert client_for(recipient).get(f"{BASE}/mine").json() == []
