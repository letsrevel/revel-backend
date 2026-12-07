"""A read-only organization token (no membership, no staff grant) is not supported (#1735)."""

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Organization, OrganizationToken

pytestmark = pytest.mark.django_db


def test_clean_refuses_token_that_grants_nothing(
    organization: Organization, organization_owner_user: RevelUser
) -> None:
    """A new token with neither grant fails validation."""
    token = OrganizationToken(
        organization=organization, issuer=organization_owner_user, grants_membership=False, grants_staff_status=False
    )

    with pytest.raises(ValidationError, match="At least one of grants_membership or grants_staff_status"):
        token.clean()


def test_clean_accepts_staff_only_token(organization: Organization, organization_owner_user: RevelUser) -> None:
    """The refusal does not touch a staff-only token."""
    OrganizationToken(
        organization=organization, issuer=organization_owner_user, grants_membership=False, grants_staff_status=True
    ).clean()


def test_existing_read_only_token_still_previews_until_expiry(
    client: Client, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """An old read-only row is left alone: the preview endpoint still serves it."""
    token = OrganizationToken.objects.create(
        organization=organization, issuer=organization_owner_user, grants_membership=False, grants_staff_status=True
    )
    # Reproduce a row from before the rule (no save, so no validation runs).
    OrganizationToken.objects.filter(pk=token.pk).update(grants_staff_status=False)

    response = client.get(reverse("api:get_organization_token", kwargs={"token_id": token.pk}))

    assert response.status_code == 200
    body = response.json()
    assert body["grants_membership"] is False
    assert body["grants_staff_status"] is False


def test_existing_no_grant_row_stays_valid_but_cannot_be_created_anew(
    organization: Organization, organization_owner_user: RevelUser
) -> None:
    """A stored row that grants nothing still validates (so it can expire); turning grants off on a good row does not."""
    token = OrganizationToken.objects.create(
        organization=organization, issuer=organization_owner_user, grants_membership=False, grants_staff_status=True
    )
    token.grants_staff_status = False
    with pytest.raises(ValidationError):
        token.clean()

    OrganizationToken.objects.filter(pk=token.pk).update(grants_staff_status=False)
    token.refresh_from_db()
    token.clean()
