"""``private`` is not an organization visibility (#1882)."""

import typing as t

import pytest
from django.core.exceptions import ValidationError

from accounts.models import RevelUser
from events.models import Organization

pytestmark = pytest.mark.django_db


def test_new_organization_defaults_to_members_only(organization_owner_user: RevelUser) -> None:
    org = Organization.objects.create(name="Default vis", slug="default-vis", owner=organization_owner_user)

    assert org.visibility == Organization.Visibility.MEMBERS_ONLY


def test_private_is_not_a_choice() -> None:
    field = Organization._meta.get_field("visibility")
    choices = t.cast(t.Any, field).choices

    assert "private" not in [value for value, _label in choices]


def test_saving_private_raises_validation_error(organization_owner_user: RevelUser) -> None:
    with pytest.raises(ValidationError) as excinfo:
        Organization.objects.create(
            name="Private org", slug="private-org", owner=organization_owner_user, visibility="private"
        )

    assert "visibility" in excinfo.value.message_dict
    assert not Organization.objects.filter(slug="private-org").exists()
