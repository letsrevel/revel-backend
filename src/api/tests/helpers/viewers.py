"""The people who look at an organization's pages, from the owner to somebody who is not signed in."""

import dataclasses
import itertools

from django.test.client import Client

from accounts.models import RevelUser
from events.models import Organization, OrganizationMember, OrganizationStaff
from events.models.organization import PermissionMap, PermissionsSchema
from events.tests.access_helpers import client_for

_numbers = itertools.count(1)


def person(name: str, **fields: object) -> RevelUser:
    """An invented person with a verified address; every name starts with ``name``."""
    email = f"{name}-{next(_numbers)}@example.com"
    values: dict[str, object] = {
        "first_name": f"{name.title()}first",
        "last_name": f"{name.title()}last",
        "email_verified": True,
        **fields,
    }
    return RevelUser.objects.create_user(username=email, email=email, password="a-Strong-password-123!", **values)


def staff_with(organization: Organization, *permissions: str) -> RevelUser:
    """A staff member who has exactly ``permissions`` and no other one, the defaults included."""
    unknown = set(permissions) - set(PermissionMap.model_fields)
    assert not unknown, f"no such permission: {unknown}"
    allowed = PermissionMap(**{name: name in permissions for name in PermissionMap.model_fields})
    user = person("staff")
    OrganizationStaff.objects.create(
        organization=organization, user=user, permissions=PermissionsSchema(default=allowed).model_dump(mode="json")
    )
    return user


@dataclasses.dataclass
class Viewers:
    """One client for each kind of viewer. ``staff`` has no permission at all; ``allowed`` has only the named ones."""

    owner: Client
    allowed: Client
    staff: Client
    member: Client
    stranger: Client
    anonymous: Client


def viewers(organization: Organization, *permissions: str) -> Viewers:
    """The viewers of ``organization``, with a staff member who has only ``permissions``."""
    member = person("member")
    OrganizationMember.objects.create(organization=organization, user=member)
    return Viewers(
        owner=client_for(organization.owner),
        allowed=client_for(staff_with(organization, *permissions)),
        staff=client_for(staff_with(organization)),
        member=client_for(member),
        stranger=client_for(person("stranger")),
        anonymous=Client(),
    )
