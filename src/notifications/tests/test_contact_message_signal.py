"""Tests for the OrganizationContactMessage post_save signal handler."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import RevelUser
from events.models import Organization, OrganizationContactMessage, OrganizationStaff, PermissionMap, PermissionsSchema
from notifications.enums import DeliveryChannel, NotificationType
from notifications.models import get_default_notification_type_settings

pytestmark = pytest.mark.django_db


@pytest.fixture
def org_in_form_mode(organization: Organization) -> Organization:
    """Org wired up to receive form submissions."""
    organization.contact_email = "info@example.com"
    organization.contact_email_verified = True
    organization.contact_method = Organization.ContactMethod.FORM
    organization.save()
    return organization


def test_default_channels_are_in_app_and_telegram() -> None:
    """ORG_CONTACT_MESSAGE_RECEIVED defaults to IN_APP + TELEGRAM (no email)."""
    defaults = get_default_notification_type_settings()
    setting = defaults.get(NotificationType.ORG_CONTACT_MESSAGE_RECEIVED)
    assert setting is not None
    assert setting["enabled"] is True
    channels = setting["channels"]
    assert DeliveryChannel.IN_APP in channels
    assert DeliveryChannel.TELEGRAM in channels
    assert DeliveryChannel.EMAIL not in channels


@patch("events.tasks.send_organization_contact_message_email.delay")
@patch("notifications.signals.notification_requested.send")
def test_signal_dispatches_to_owner_and_edit_org_staff(
    mock_signal: MagicMock,
    mock_email: MagicMock,
    org_in_form_mode: Organization,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A new contact message dispatches notifications to org owner + staff with edit_organization."""
    # `regular_user` owns `org_in_form_mode` (per notifications/tests/conftest.py).
    staff_with_perm = RevelUser.objects.create_user(
        username="staff_with_perm", email="staff_perm@example.com", password="pass"
    )
    OrganizationStaff.objects.create(
        organization=org_in_form_mode,
        user=staff_with_perm,
        permissions=PermissionsSchema(default=PermissionMap(edit_organization=True)).model_dump(mode="json"),
    )
    staff_without_perm = RevelUser.objects.create_user(
        username="no_perm_staff", email="noperm@example.com", password="pass"
    )
    OrganizationStaff.objects.create(
        organization=org_in_form_mode,
        user=staff_without_perm,
        permissions=PermissionsSchema(default=PermissionMap(edit_organization=False)).model_dump(mode="json"),
    )

    sender = RevelUser.objects.create_user(username="contactsender", email="contactsender@example.com", password="pass")
    with django_capture_on_commit_callbacks(execute=True):
        OrganizationContactMessage.objects.create(
            organization=org_in_form_mode,
            sender=sender,
            sender_email_snapshot=sender.email,
            subject="Question",
            message="Hello there",
        )

    # Filter to ORG_CONTACT_MESSAGE_RECEIVED dispatches only
    calls = [
        call
        for call in mock_signal.call_args_list
        if call.kwargs.get("notification_type") == NotificationType.ORG_CONTACT_MESSAGE_RECEIVED
    ]

    notified_user_ids = {call.kwargs["user"].id for call in calls}
    assert regular_user.id in notified_user_ids  # owner
    assert staff_with_perm.id in notified_user_ids
    assert staff_without_perm.id not in notified_user_ids
    assert all("admin_url" not in call.kwargs["context"] for call in calls)

    # Email task fired exactly once for the message
    assert mock_email.called


@patch("events.tasks.send_organization_contact_message_email.delay")
@patch("notifications.signals.notification_requested.send")
def test_signal_does_not_fire_on_update(
    mock_signal: MagicMock,
    mock_email: MagicMock,
    org_in_form_mode: Organization,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Only post_save with created=True triggers dispatch."""
    with django_capture_on_commit_callbacks(execute=True):
        msg = OrganizationContactMessage.objects.create(
            organization=org_in_form_mode,
            sender=regular_user,
            sender_email_snapshot=regular_user.email,
            message="Body",
        )
    mock_signal.reset_mock()
    mock_email.reset_mock()

    msg.subject = "Changed"
    with django_capture_on_commit_callbacks(execute=True):
        msg.save(update_fields=["subject"])

    contact_calls = [
        call
        for call in mock_signal.call_args_list
        if call.kwargs.get("notification_type") == NotificationType.ORG_CONTACT_MESSAGE_RECEIVED
    ]
    assert contact_calls == []
    assert not mock_email.called
