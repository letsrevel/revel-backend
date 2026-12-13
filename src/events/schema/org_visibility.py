"""Error bodies and the request validator of the org-visibility rule (#1882)."""

import typing as t

from ninja import Schema
from pydantic import AfterValidator

from events.exceptions import OrgVisibilityErrorCode
from events.models import Organization

_REJECTED_FOR_ORGS = frozenset({Organization.Visibility.PRIVATE})
_REJECTED_AS_TARGET = frozenset({Organization.Visibility.PRIVATE, Organization.Visibility.STAFF_ONLY})


def reject_private_org_visibility(value: Organization.Visibility | None) -> Organization.Visibility | None:
    """Validator for an organization's own ``visibility``: ``private`` is not an org visibility."""
    if value in _REJECTED_FOR_ORGS:
        raise ValueError("'private' is not a valid organization visibility; use 'members-only'.")
    return value


def validate_target_org_visibility(value: Organization.Visibility | None) -> Organization.Visibility | None:
    """Validator for the ``org_visibility`` retry field: only a visibility that can make events reachable."""
    if value in _REJECTED_AS_TARGET:
        raise ValueError("org_visibility must be 'public', 'unlisted' or 'members-only'.")
    return value


# An organization's own visibility (org create/edit bodies).
OrgOwnVisibility = t.Annotated[Organization.Visibility, AfterValidator(reject_private_org_visibility)]
# The optional retry field on requests that can make an event live (status change, create, edit, series).
TargetOrgVisibility = t.Annotated[Organization.Visibility | None, AfterValidator(validate_target_org_visibility)]

ORG_VISIBILITY_DESCRIPTION = (
    "Only needed after a 409 org_visibility_too_low: raise the organization to this visibility (one of `allowed`) "
    "in the same transaction. Ignored when the organization is already visible enough."
)


class OrgVisibilityTooLowSchema(Schema):
    """409 body: the event needs a more visible org. Retry the same request with ``org_visibility`` in ``allowed``."""

    detail: str
    code: OrgVisibilityErrorCode
    required_min: Organization.Visibility
    current: Organization.Visibility
    allowed: list[Organization.Visibility]


class OrgVisibilityBelowLiveEventsSchema(Schema):
    """409 body: the org cannot be less visible than its live, not-yet-ended events need."""

    detail: str
    code: OrgVisibilityErrorCode
    required_min: Organization.Visibility
    blocking_events: int
