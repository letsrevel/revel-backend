"""Tests for the ``email-ban-variant-sweep`` post-deploy task."""

import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts import post_deploy as accounts_post_deploy
from accounts.models import GlobalBan, RevelUser
from accounts.service import global_ban_service
from accounts.service.global_ban_service import sweep_email_bans
from common import post_deploy

pytestmark = pytest.mark.django_db

TASK_ID = "email-ban-variant-sweep"


def _make(model: t.Type[RevelUser], email: str, **extra: t.Any) -> RevelUser:
    return model.objects.create_user(username=email, email=email, password="strong-password-123!", **extra)


def _ban(ban_type: GlobalBan.BanType, value: str, normalized: str) -> None:
    """Insert a ban without the post_save signal, as an old release left it."""
    GlobalBan.objects.bulk_create([GlobalBan(ban_type=ban_type, value=value, normalized_value=normalized)])


def test_task_is_registered() -> None:
    task = next(task for task in post_deploy.registered() if task.id == TASK_ID)
    assert task.release == "3.20.3"
    with patch("notifications.signals.notification_requested"):
        assert task.run() == "Deactivated 0 account(s)."


@patch("notifications.signals.notification_requested")
def test_sweep_deactivates_variant_accounts_once(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    variant = _make(django_user_model, "Target+x@example.com")
    other = _make(django_user_model, "someone@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")

    assert sweep_email_bans() == 1
    assert sweep_email_bans() == 0

    variant.refresh_from_db()
    other.refresh_from_db()
    assert variant.is_active is False
    assert other.is_active is True


@patch("notifications.signals.notification_requested")
def test_task_run_returns_text(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    _make(django_user_model, "Target+x@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")

    assert accounts_post_deploy._sweep_email_bans() == "Deactivated 1 account(s)."


@patch("notifications.signals.notification_requested")
def test_domain_ban_without_the_signal_stays_future_only(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    user = _make(django_user_model, "member@banned-domain.example")
    _ban(GlobalBan.BanType.DOMAIN, "banned-domain.example", "banned-domain.example")

    with patch(
        "accounts.service.global_ban_service._accounts_matching_email_ban",
        wraps=global_ban_service._accounts_matching_email_ban,
    ) as matcher:
        assert sweep_email_bans() == 0

    # The domain ban is never looked at: only email bans are swept.
    matcher.assert_not_called()
    user.refresh_from_db()
    assert user.is_active is True


@patch("notifications.signals.notification_requested")
def test_staff_account_stays_active(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    staff = _make(django_user_model, "target+s@example.com", is_staff=True)
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")

    assert sweep_email_bans() == 0

    staff.refresh_from_db()
    assert staff.is_active is True


@patch("notifications.signals.notification_requested")
def test_inactive_account_keeps_its_deletion_mark_and_loses_tokens_and_apps(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """An inactive match keeps its row and deletion mark, no deletion run is queued; tokens and apps are revoked."""
    requested_at = timezone.now() - timedelta(days=3)
    user = _make(django_user_model, "target+y@example.com", is_active=False)
    RevelUser.objects.filter(pk=user.pk).update(deletion_requested_at=requested_at)
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")

    with (
        patch("accounts.service.global_ban_service.blacklist_user_tokens") as revoke_tokens,
        patch("accounts.service.global_ban_service._deactivate_apps_owned_by") as disarm_apps,
        patch("accounts.tasks.gdpr.account_deletion_dispatch") as deletion_dispatch,
    ):
        assert sweep_email_bans() == 0

    assert [c.args[0].pk for c in revoke_tokens.call_args_list] == [user.pk]
    assert [c.args[0].pk for c in disarm_apps.call_args_list] == [user.pk]
    deletion_dispatch.assert_not_called()
    user.refresh_from_db()
    assert user.is_active is False
    assert user.deletion_requested_at == requested_at


@patch("notifications.signals.notification_requested")
def test_account_reactivated_after_the_list_was_read_is_deactivated(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """The sweep reads ``is_active`` again under the row lock, so a stale inactive read does not skip the account."""
    user = _make(django_user_model, "target+r@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")
    stale = RevelUser.objects.get(pk=user.pk)
    stale.is_active = False  # as read before the account became active again

    with patch("accounts.service.global_ban_service._accounts_matching_email_ban", return_value=[stale]):
        assert sweep_email_bans() == 1

    user.refresh_from_db()
    assert user.is_active is False


@patch("notifications.signals.notification_requested")
def test_account_whose_email_changed_after_the_list_was_read_is_skipped(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """An account that left the banned address before the row lock is not deactivated."""
    user = _make(django_user_model, "other@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")
    stale = RevelUser.objects.get(pk=user.pk)
    stale.email = "target+x@example.com"  # as read before the email change

    with patch("accounts.service.global_ban_service._accounts_matching_email_ban", return_value=[stale]):
        assert sweep_email_bans() == 0

    user.refresh_from_db()
    assert user.is_active is True
