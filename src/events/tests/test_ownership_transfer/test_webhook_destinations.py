"""An ownership change disables the organization webhook destinations and tells the new owner (#1725)."""

import typing as t
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Organization
from events.service.organization_service import ownership_transfer_flow as flow
from events.service.organization_service.ownership_transfer import transfer_ownership_now
from events.tests.test_ownership_transfer.flow_helpers import (
    CaptureOnCommit,
    Role,
    Status,
    make_org,
    make_transfer,
    make_user,
)
from notifications.enums import NotificationType
from notifications.models import Notification
from webhooks.models import Destination
from webhooks.service.destinations import DISABLED_BY_ADMIN, DISABLED_BY_ORGANIZATION, set_enabled
from webhooks.tests.helpers import make_destination

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return make_user(django_user_model, "tr_owner")


@pytest.fixture
def recipient(django_user_model: type[RevelUser]) -> RevelUser:
    return make_user(django_user_model, "tr_recipient")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return make_org(owner)


@pytest.fixture
def destinations(org: Organization) -> dict[str, Destination]:
    rows = {
        name: make_destination(scope=Destination.Scope.ORGANIZATION, organization=org, name=name)
        for name in ("live", "by_admin", "by_org")
    }
    set_enabled(rows["by_admin"], False, reason=DISABLED_BY_ADMIN)
    set_enabled(rows["by_org"], False, reason=DISABLED_BY_ORGANIZATION)
    return rows


def _assert_disabled_and_new_owner_told(
    destinations: dict[str, Destination], owner: RevelUser, recipient: RevelUser
) -> None:
    for dest in destinations.values():
        dest.refresh_from_db()
    assert destinations["live"].enabled is False
    assert destinations["live"].disabled_reason == "disabled after an ownership transfer"
    assert destinations["by_admin"].disabled_reason == DISABLED_BY_ADMIN
    assert destinations["by_org"].disabled_reason == DISABLED_BY_ORGANIZATION  # Reason kept, no notice for it.
    assert all(dest.owner_review_required for dest in destinations.values())
    assert not any(dest.enabled for dest in destinations.values())
    rows = Notification.objects.filter(notification_type=NotificationType.WEBHOOK_DESTINATION_DISABLED)
    assert [(row.user_id, row.context["reason_code"]) for row in rows] == [(recipient.pk, "ownership_transfer")]
    assert not rows.filter(user=owner).exists()


def test_admin_transfer_disables_the_destinations(
    org: Organization,
    owner: RevelUser,
    recipient: RevelUser,
    django_user_model: type[RevelUser],
    destinations: dict[str, Destination],
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    admin = make_user(django_user_model, "tr_admin", is_superuser=True, is_staff=True)

    with django_capture_on_commit_callbacks(execute=True):
        transfer_ownership_now(
            admin=admin,
            organization=org,
            recipient=recipient,
            previous_owner_role=Role.STAY_STAFF,
            disconnect_integrations=False,
            reason="Support request",
        )

    _assert_disabled_and_new_owner_told(destinations, owner, recipient)


@override_settings(FEATURE_ORGANIZATION_TRANSFER=True)
def test_completed_flow_disables_the_destinations(
    org: Organization,
    owner: RevelUser,
    recipient: RevelUser,
    destinations: dict[str, Destination],
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    make_transfer(
        org,
        Status.ACCEPTED,
        recipient_email=recipient.email,
        to_user=recipient,
        completes_at=timezone.now() - timedelta(minutes=1),
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert flow.complete_due_transfers() == 1

    _assert_disabled_and_new_owner_told(destinations, owner, recipient)


def test_a_later_transfer_never_enables_a_destination(
    org: Organization,
    recipient: RevelUser,
    django_user_model: type[RevelUser],
    destinations: dict[str, Destination],
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    """A to B, then B to C: the destination the first transfer disabled stays off, and nobody is told again."""
    admin = make_user(django_user_model, "tr_admin", is_superuser=True, is_staff=True)
    third = make_user(django_user_model, "tr_third")
    kwargs: dict[str, t.Any] = {
        "admin": admin,
        "previous_owner_role": Role.LEAVE,
        "disconnect_integrations": False,
        "reason": "Support request",
    }
    with django_capture_on_commit_callbacks(execute=True):
        transfer_ownership_now(organization=org, recipient=recipient, **kwargs)
    org.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        transfer_ownership_now(organization=org, recipient=third, **kwargs)

    live = Destination.objects.get(pk=destinations["live"].pk)
    assert live.enabled is False
    assert live.disabled_reason == "disabled after an ownership transfer"
    assert Destination.objects.filter(organization=org, enabled=True).count() == 0
    rows = Notification.objects.filter(notification_type=NotificationType.WEBHOOK_DESTINATION_DISABLED)
    assert [row.user_id for row in rows] == [recipient.pk]
