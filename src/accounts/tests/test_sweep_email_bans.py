"""Tests for the email-ban sweep and its ``sweep_email_bans`` management command."""

import typing as t
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import GlobalBan, RevelUser
from accounts.service import global_ban_service
from accounts.service.global_ban_service import sweep_email_bans

pytestmark = pytest.mark.django_db


def _make(model: t.Type[RevelUser], email: str, **extra: t.Any) -> RevelUser:
    return model.objects.create_user(username=email, email=email, password="strong-password-123!", **extra)


def _ban(ban_type: GlobalBan.BanType, value: str, normalized: str) -> None:
    """Insert a ban without the post_save signal, as an old release left it."""
    GlobalBan.objects.bulk_create([GlobalBan(ban_type=ban_type, value=value, normalized_value=normalized)])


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
def test_command_is_a_dry_run_by_default(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    variant = _make(django_user_model, "Target+x@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")
    out = StringIO()

    call_command("sweep_email_bans", stdout=out)

    assert out.getvalue().strip() == "Would deactivate 1 account(s)."
    variant.refresh_from_db()
    assert variant.is_active is True


@patch("notifications.signals.notification_requested")
def test_command_apply_deactivates(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    variant = _make(django_user_model, "Target+x@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")
    out = StringIO()

    call_command("sweep_email_bans", "--apply", stdout=out)

    assert out.getvalue().strip() == "Deactivated 1 account(s)."
    variant.refresh_from_db()
    assert variant.is_active is False


@patch("notifications.signals.notification_requested")
def test_bans_are_locked_before_the_accounts(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    """A ban edited during the sweep waits for it: the email bans are read FOR UPDATE, before any account lock."""
    _make(django_user_model, "Target+x@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")

    with CaptureQueriesContext(connection) as ctx:
        sweep_email_bans()

    sqls = [q["sql"] for q in ctx.captured_queries]
    ban_lock = next(i for i, sql in enumerate(sqls) if 'FROM "accounts_globalban"' in sql and "FOR UPDATE" in sql)
    user_lock = next(i for i, sql in enumerate(sqls) if 'FROM "accounts_reveluser"' in sql and "FOR UPDATE" in sql)
    assert ban_lock < user_lock


@patch("notifications.signals.notification_requested")
def test_account_deleted_after_the_list_was_read_is_skipped(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """An account deleted before the row lock does not stop the sweep of the others."""
    gone = _make(django_user_model, "target+g@example.com")
    stale = RevelUser.objects.get(pk=gone.pk)
    kept = _make(django_user_model, "target+k@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")
    gone.delete()

    with patch(
        "accounts.service.global_ban_service._accounts_matching_email_ban",
        return_value=[stale, RevelUser.objects.get(pk=kept.pk)],
    ):
        assert sweep_email_bans() == 1

    kept.refresh_from_db()
    assert kept.is_active is False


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


@patch("notifications.signals.notification_requested")
def test_reapply_uses_the_ban_as_it_is_now(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    """A ban deleted or changed after it was read is not applied with its old address."""
    variant = _make(django_user_model, "Target+x@example.com")
    _ban(GlobalBan.BanType.EMAIL, "target@example.com", "target@example.com")
    stale = GlobalBan.objects.get(normalized_value="target@example.com")

    GlobalBan.objects.filter(pk=stale.pk).update(value="else@example.com", normalized_value="else@example.com")
    assert global_ban_service.reapply_email_ban(stale) == 0
    GlobalBan.objects.filter(pk=stale.pk).delete()
    assert global_ban_service.reapply_email_ban(stale) == 0

    variant.refresh_from_db()
    assert variant.is_active is True
