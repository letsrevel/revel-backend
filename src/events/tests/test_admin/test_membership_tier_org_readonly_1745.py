"""A membership tier cannot change organization once it exists (#1745).

Tokens and members reference the tier. Moving it to another organization breaks the same-organization rule
that every later save of such a token enforces.
"""

import typing as t

import pytest
from django.contrib.admin.sites import site

from accounts.models import RevelUser
from events import models
from events.service import organization_service

pytestmark = pytest.mark.django_db


@pytest.fixture
def tier(organization: models.Organization) -> models.MembershipTier:
    return models.MembershipTier.objects.create(organization=organization, name="Gold")


def _request(rf: t.Any, superuser: RevelUser) -> t.Any:
    request = rf.get("/")
    request.user = superuser
    return request


def test_organization_is_read_only_on_change(rf: t.Any, superuser: RevelUser, tier: models.MembershipTier) -> None:
    model_admin = site._registry[models.MembershipTier]

    fields = model_admin.get_readonly_fields(_request(rf, superuser), tier)

    assert "organization" in fields
    assert "kind" in fields


def test_organization_is_editable_on_add(rf: t.Any, superuser: RevelUser) -> None:
    model_admin = site._registry[models.MembershipTier]

    assert "organization" not in model_admin.get_readonly_fields(_request(rf, superuser), None)


def test_revoking_an_invitation_saves_the_token(
    organization: models.Organization, tier: models.MembershipTier, member_user: RevelUser, superuser: RevelUser
) -> None:
    """The revoke path saves the token, which re-checks that the tier belongs to the organization."""
    invitation = organization_service.invite_member(organization, member_user, tier, superuser)

    organization_service.revoke_invitation(organization, str(invitation.pk))

    invitation.refresh_from_db()
    assert invitation.expires_at is not None
    assert not organization_service.list_pending_invitations(organization).exists()
