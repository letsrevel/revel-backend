"""Django admin tests for the ownership transfer (#1668): read-only owner, transfer view, audit admin."""

import typing as t
from unittest.mock import MagicMock

import pytest
from django.contrib.admin.sites import site
from django.test import Client, RequestFactory
from django.urls import reverse
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from events.admin.organization import OrganizationAdmin
from events.admin.ownership_transfer import OrganizationOwnershipTransferAdmin
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferStatus
from events.tests.test_ownership_transfer.flow_helpers import make_transfer

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_manifest_storage(settings: Settings) -> None:
    """Rendering a whole admin page needs a staticfiles manifest that whitenoise's storage lacks here."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def su(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="adm_su", email="adm_su@example.com", password="pw", is_superuser=True, is_staff=True
    )


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="adm_owner", email="adm_owner@example.com", password="pw")


@pytest.fixture
def new_owner(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="Adm_NewOwner", email="adm_new@example.com", password="pw")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Admin Org", slug="admin-org", owner=owner)


@pytest.fixture
def su_client(su: RevelUser) -> Client:
    client = Client()
    client.force_login(su)
    return client


def _transfer_url(org: Organization) -> str:
    return reverse("admin:events_organization_transfer_ownership", args=[org.pk])


def _payload(**overrides: t.Any) -> dict[str, t.Any]:
    data: dict[str, t.Any] = {
        "recipient": "Adm_NewOwner",
        "previous_owner_role": OrganizationOwnershipTransfer.PreviousOwnerRole.STAY_STAFF,
        "reason": "Verified by support",
    }
    data.update(overrides)
    return data


def test_owner_is_readonly_on_change_for_superuser(rf: RequestFactory, su: RevelUser, org: Organization) -> None:
    request = rf.get("/")
    request.user = su
    admin_instance = t.cast(OrganizationAdmin, site._registry[Organization])
    assert "owner" in admin_instance.get_readonly_fields(request, org)


def test_owner_is_editable_on_add(rf: RequestFactory, su: RevelUser) -> None:
    request = rf.get("/")
    request.user = su
    admin_instance = t.cast(OrganizationAdmin, site._registry[Organization])
    assert "owner" not in admin_instance.get_readonly_fields(request, None)


def test_change_form_does_not_post_owner(su_client: Client, org: Organization) -> None:
    response = su_client.get(reverse("admin:events_organization_change", args=[org.pk]))
    assert response.status_code == 200
    assert "owner" not in response.context["adminform"].form.fields


def test_transfer_get_renders_form(su_client: Client, org: Organization) -> None:
    response = su_client.get(_transfer_url(org))
    assert response.status_code == 200
    assert "form" in response.context
    assert set(response.context["form"].fields) == {
        "recipient",
        "previous_owner_role",
        "disconnect_integrations",
        "reason",
    }


def test_transfer_post_moves_owner_and_redirects(
    su_client: Client, org: Organization, owner: RevelUser, new_owner: RevelUser
) -> None:
    response = su_client.post(_transfer_url(org), _payload())

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:events_organization_change", args=[org.pk])
    org.refresh_from_db()
    assert org.owner_id == new_owner.pk
    row = OrganizationOwnershipTransfer.objects.get(organization=org)
    assert row.status == OwnershipTransferStatus.COMPLETED
    assert row.from_user_id == owner.pk


def test_transfer_unknown_username_shows_error(su_client: Client, org: Organization, owner: RevelUser) -> None:
    response = su_client.post(_transfer_url(org), _payload(recipient="nobody-here"))

    assert response.status_code == 200
    assert "recipient" in response.context["form"].errors
    org.refresh_from_db()
    assert org.owner_id == owner.pk
    assert not OrganizationOwnershipTransfer.objects.exists()


def test_transfer_case_variant_usernames_need_the_exact_case(
    su_client: Client, org: Organization, owner: RevelUser, django_user_model: type[RevelUser]
) -> None:
    lower = django_user_model.objects.create_user(username="dupname", email="dup_l@example.com", password="pw")
    django_user_model.objects.create_user(username="DupName", email="dup_u@example.com", password="pw")

    ambiguous = su_client.post(_transfer_url(org), _payload(recipient="DUPNAME"))

    assert ambiguous.status_code == 200
    assert "recipient" in ambiguous.context["form"].errors
    org.refresh_from_db()
    assert org.owner_id == owner.pk

    exact = su_client.post(_transfer_url(org), _payload(recipient="dupname"))

    assert exact.status_code == 302
    org.refresh_from_db()
    assert org.owner_id == lower.pk


def test_transfer_exact_username_wins_among_many_case_variants(
    su_client: Client, org: Organization, django_user_model: type[RevelUser]
) -> None:
    for name in ("dupname", "DupName"):
        django_user_model.objects.create_user(username=name, email=f"{name}@example.com", password="pw")
    upper = django_user_model.objects.create_user(username="DUPNAME", email="dup_up@example.com", password="pw")

    response = su_client.post(_transfer_url(org), _payload(recipient="DUPNAME"))

    assert response.status_code == 302
    org.refresh_from_db()
    assert org.owner_id == upper.pk


def test_transfer_missing_reason_is_invalid(su_client: Client, org: Organization, owner: RevelUser) -> None:
    response = su_client.post(_transfer_url(org), _payload(reason=""))

    assert response.status_code == 200
    assert "reason" in response.context["form"].errors
    org.refresh_from_db()
    assert org.owner_id == owner.pk


def test_transfer_to_current_owner_shows_form_error(su_client: Client, org: Organization, owner: RevelUser) -> None:
    response = su_client.post(_transfer_url(org), _payload(recipient=owner.username))

    assert response.status_code == 200
    assert response.context["form"].non_field_errors()
    org.refresh_from_db()
    assert org.owner_id == owner.pk


def test_staff_non_superuser_cannot_transfer(
    org: Organization, owner: RevelUser, new_owner: RevelUser, django_user_model: type[RevelUser]
) -> None:
    from django.contrib.auth.models import Permission

    staff = django_user_model.objects.create_user(
        username="adm_staff", email="adm_staff@example.com", password="pw", is_staff=True
    )
    staff.user_permissions.add(*Permission.objects.filter(content_type__app_label="events"))
    client = Client()
    client.force_login(django_user_model.objects.get(pk=staff.pk))

    response = client.post(_transfer_url(org), _payload())

    assert response.status_code in (302, 403)
    org.refresh_from_db()
    assert org.owner_id == owner.pk
    assert not OrganizationOwnershipTransfer.objects.exists()


def test_audit_admin_changelist_for_superuser(su_client: Client) -> None:
    response = su_client.get(reverse("admin:events_organizationownershiptransfer_changelist"))
    assert response.status_code == 200


def test_audit_admin_is_read_only(rf: RequestFactory, su: RevelUser) -> None:
    request = rf.get("/")
    request.user = su
    admin_instance = t.cast(OrganizationOwnershipTransferAdmin, site._registry[OrganizationOwnershipTransfer])
    assert admin_instance.has_add_permission(request) is False
    assert admin_instance.has_change_permission(request) is False
    assert "delete_selected" not in admin_instance.get_actions(request)


def test_audit_admin_offers_no_delete_page(su_client: Client, org: Organization) -> None:
    transfer = make_transfer(org, OwnershipTransferStatus.COMPLETED)
    url = reverse("admin:events_organizationownershiptransfer_delete", args=[transfer.pk])
    assert su_client.get(url).status_code == 403
    assert su_client.post(url, {"post": "yes"}).status_code == 403
    assert OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).exists()


def test_superuser_can_delete_organization_with_transfer_row(su_client: Client, org: Organization) -> None:
    """The transfer admin must not block an organization delete: the audit row goes with the organization."""
    make_transfer(org, OwnershipTransferStatus.COMPLETED)
    url = reverse("admin:events_organization_delete", args=[org.pk])

    assert su_client.get(url).status_code == 200
    response = su_client.post(url, {"post": "yes"})

    assert response.status_code == 302
    assert not Organization.objects.filter(pk=org.pk).exists()
    assert not OrganizationOwnershipTransfer.objects.exists()


def test_change_save_keeps_an_owner_that_changed_after_the_read(
    rf: RequestFactory, su: RevelUser, org: Organization, owner: RevelUser, new_owner: RevelUser
) -> None:
    """save() writes every column: a transfer that committed after the admin read must not be undone (#1668)."""
    stale = Organization.objects.get(pk=org.pk)
    Organization.objects.filter(pk=org.pk).update(owner=new_owner)
    request = rf.post("/")
    request.user = su
    admin_instance = t.cast(OrganizationAdmin, site._registry[Organization])
    stale.name = "Renamed"

    admin_instance.save_model(request, stale, MagicMock(changed_data=["name"]), change=True)

    org.refresh_from_db()
    assert org.owner_id == new_owner.pk
    assert org.name == "Renamed"
