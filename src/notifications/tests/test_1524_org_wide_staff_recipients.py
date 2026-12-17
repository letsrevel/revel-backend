"""Organization-wide staff notices follow the default permission map (#1524).

A notice that is not about one event (membership requests, joins, whitelist requests, contact
messages, followers) goes to the owner and to the staff whose ``default`` map grants the required
permission. An event override must not add or remove a recipient of such a notice.
"""

import typing as t
import uuid
from unittest.mock import patch

import pytest

from accounts.models import RevelUser
from events.models import Event, Organization, OrganizationMembershipRequest, OrganizationStaff
from events.models.organization import PermissionMap, PermissionsSchema
from events.service import whitelist_service
from events.service.membership_manager.notifications import notify_membership_request_created
from notifications.enums import NotificationType
from notifications.service.eligibility import NOTIFICATION_REQUIRED_PERMISSIONS, get_staff_for_notification

pytestmark = pytest.mark.django_db

ORG_WIDE_TYPES = [
    NotificationType.MEMBERSHIP_REQUEST_CREATED,
    NotificationType.MEMBERSHIP_OFFLINE_JOINED,
    NotificationType.MEMBERSHIP_JOINED,
    NotificationType.STAFF_MEMBER_RECORD_AUTO_LINKED,
    NotificationType.WHITELIST_REQUEST_CREATED,
    NotificationType.ORG_CONTACT_MESSAGE_RECEIVED,
    NotificationType.ORGANIZATION_FOLLOWED,
    NotificationType.EVENT_SERIES_FOLLOWED,
]


def _make_staff(
    organization: Organization,
    email: str,
    default: dict[str, bool],
    overrides: dict[uuid.UUID, dict[str, bool]] | None = None,
) -> RevelUser:
    """Create a staff user with the given permission maps."""
    user = RevelUser.objects.create_user(username=email, email=email, password="pass")
    permissions: dict[str, t.Any] = PermissionsSchema(
        default=PermissionMap(**default),
        event_overrides={eid: PermissionMap(**m) for eid, m in (overrides or {}).items()},
    ).model_dump(mode="json")
    OrganizationStaff.objects.create(organization=organization, user=user, permissions=permissions)
    return user


@pytest.mark.parametrize("notification_type", ORG_WIDE_TYPES)
def test_org_wide_notice_follows_default_map_not_overrides(
    organization: Organization, public_event: Event, notification_type: NotificationType
) -> None:
    """Granted by default -> included; revoked by default -> excluded; event overrides change neither."""
    permission = NOTIFICATION_REQUIRED_PERMISSIONS[notification_type]
    granted = _make_staff(organization, "granted@example.com", {permission: True})
    revoked = _make_staff(organization, "revoked@example.com", {permission: False})
    granted_override_off = _make_staff(
        organization, "granted-ovr-off@example.com", {permission: True}, {public_event.id: {permission: False}}
    )
    revoked_override_on = _make_staff(
        organization, "revoked-ovr-on@example.com", {permission: False}, {public_event.id: {permission: True}}
    )

    recipients = {u.id for u in get_staff_for_notification(organization.id, notification_type)}

    assert organization.owner_id in recipients
    assert granted.id in recipients
    assert granted_override_off.id in recipients
    assert revoked.id not in recipients
    assert revoked_override_on.id not in recipients


def test_org_wide_types_are_permission_gated() -> None:
    """Every type above needs a permission, so the test above cannot pass by "all staff" fallback."""
    for notification_type in ORG_WIDE_TYPES:
        assert notification_type in NOTIFICATION_REQUIRED_PERMISSIONS


def _resolver_spy() -> t.Any:
    """Spy on the resolver as ``notify_org_staff`` sees it, calling through to the real one."""
    return patch(
        "notifications.service.notification_helpers.get_staff_for_notification", wraps=get_staff_for_notification
    )


def _assert_org_wide_lookup(spy: t.Any, notification_type: NotificationType) -> None:
    """The notice resolved its recipients once, with no event scope."""
    calls = [c for c in spy.call_args_list if c.args[1] == notification_type]
    assert len(calls) == 1
    assert calls[0].kwargs.get("event_id") is None
    assert not calls[0].kwargs.get("event_ids")


def test_whitelist_request_notice_has_no_event_scope(
    organization: Organization, revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The real whitelist-request path asks for org-wide recipients, so overrides cannot change them."""
    with _resolver_spy() as spy, django_capture_on_commit_callbacks(execute=True):
        whitelist_service.create_whitelist_request(
            user=revel_user_factory(), organization=organization, matched_entries=[], message="hi"
        )
    _assert_org_wide_lookup(spy, NotificationType.WHITELIST_REQUEST_CREATED)


def test_membership_request_notice_has_no_event_scope(
    organization: Organization, revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The real membership-request path asks for org-wide recipients, so overrides cannot change them."""
    application = OrganizationMembershipRequest.objects.create(user=revel_user_factory(), organization=organization)
    with _resolver_spy() as spy, django_capture_on_commit_callbacks(execute=True):
        notify_membership_request_created(application)
    _assert_org_wide_lookup(spy, NotificationType.MEMBERSHIP_REQUEST_CREATED)
