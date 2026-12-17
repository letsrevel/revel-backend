"""Tests for re-applying existing email bans: the sweep, its management command, and the admin re-apply."""

import re
import typing as t
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ninja_jwt.token_blacklist.models import BlacklistedToken
from ninja_jwt.tokens import RefreshToken

from accounts.models import GlobalBan, RevelUser
from accounts.service import global_ban_service
from accounts.service.global_ban_service import SweepCounts, reapply_email_ban, sweep_email_bans

pytestmark = pytest.mark.django_db

BANNED = "target@example.com"


def _make(model: t.Type[RevelUser], email: str, **extra: t.Any) -> RevelUser:
    return model.objects.create_user(username=email, email=email, password="strong-password-123!", **extra)


def _ban(ban_type: GlobalBan.BanType = GlobalBan.BanType.EMAIL, value: str = BANNED, normalized: str = BANNED) -> None:
    """Insert a ban without the post_save signal, as an old release left it."""
    GlobalBan.objects.bulk_create([GlobalBan(ban_type=ban_type, value=value, normalized_value=normalized)])


def _inactive_with_mark(model: t.Type[RevelUser], email: str) -> tuple[RevelUser, t.Any]:
    requested_at = timezone.now() - timedelta(days=3)
    user = _make(model, email, is_active=False)
    RevelUser.objects.filter(pk=user.pk).update(deletion_requested_at=requested_at)
    return user, requested_at


@patch("notifications.signals.notification_requested")
def test_sweep_deactivates_variant_accounts_once(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    variant = _make(django_user_model, "Target+x@example.com")
    other = _make(django_user_model, "someone@example.com")
    _ban()

    assert sweep_email_bans() == SweepCounts(deactivated=1, revoked=0)
    assert sweep_email_bans() == SweepCounts(deactivated=0, revoked=0)

    variant.refresh_from_db()
    other.refresh_from_db()
    assert variant.is_active is False
    assert other.is_active is True


@patch("notifications.signals.notification_requested")
def test_command_is_a_dry_run_by_default(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    variant = _make(django_user_model, "Target+x@example.com")
    leaving, _ = _inactive_with_mark(django_user_model, "target+l@example.com")
    RefreshToken.for_user(leaving)
    _ban()
    out = StringIO()

    call_command("sweep_email_bans", stdout=out)

    lines = out.getvalue().strip().splitlines()
    assert lines[-1] == "Would deactivate 1 account(s) and revoke credentials of 1 inactive account(s)."
    assert sorted(lines[:-1]) == sorted(
        [
            f"deactivate\tuser={variant.pk}\tverified=False\tsame_spelling_as_ban=False\temail=-",
            f"revoke\tuser={leaving.pk}\tverified=False\tsame_spelling_as_ban=False\temail=-",
        ]
    )
    assert "@" not in out.getvalue()  # no addresses unless --show-emails
    variant.refresh_from_db()
    assert variant.is_active is True
    assert not BlacklistedToken.objects.filter(token__user=leaving).exists()


@patch("notifications.signals.notification_requested")
def test_command_apply_deactivates(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    variant = _make(django_user_model, "Target+x@example.com")
    _ban()
    out = StringIO()

    call_command("sweep_email_bans", "--apply", stdout=out)

    assert out.getvalue().strip().splitlines()[-1] == (
        "Deactivated 1 account(s); revoked credentials of 0 inactive account(s)."
    )
    variant.refresh_from_db()
    assert variant.is_active is False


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
        assert sweep_email_bans() == SweepCounts(deactivated=0, revoked=0)

    # The domain ban is never looked at: only email bans are swept.
    matcher.assert_not_called()
    user.refresh_from_db()
    assert user.is_active is True


@patch("notifications.signals.notification_requested")
def test_staff_account_stays_active(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    staff = _make(django_user_model, "target+s@example.com", is_staff=True)
    _ban()

    assert sweep_email_bans() == SweepCounts(deactivated=0, revoked=0)

    staff.refresh_from_db()
    assert staff.is_active is True


@patch("notifications.signals.notification_requested")
def test_inactive_account_keeps_its_deletion_mark_and_loses_its_sessions(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """An inactive match keeps its row and deletion mark, no deletion run is queued; its sessions are revoked."""
    user, requested_at = _inactive_with_mark(django_user_model, "target+y@example.com")
    RefreshToken.for_user(user)
    _ban()

    with (
        patch("accounts.service.global_ban_service._deactivate_apps_owned_by") as disarm_apps,
        patch("accounts.tasks.gdpr.account_deletion_dispatch") as deletion_dispatch,
    ):
        assert sweep_email_bans() == SweepCounts(deactivated=0, revoked=1)

    assert BlacklistedToken.objects.filter(token__user=user).exists()
    assert [c.args[0].pk for c in disarm_apps.call_args_list] == [user.pk]
    deletion_dispatch.assert_not_called()
    user.refresh_from_db()
    assert user.is_active is False
    assert user.deletion_requested_at == requested_at


@patch("notifications.signals.notification_requested")
def test_inactive_account_without_credentials_is_not_counted(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """Revoking still runs for such an account (pending authorization codes, ID tokens), but it is not counted."""
    user, _ = _inactive_with_mark(django_user_model, "target+n@example.com")
    _ban()

    assert sweep_email_bans(apply=False) == SweepCounts(deactivated=0, revoked=0)
    with patch("accounts.service.global_ban_service.blacklist_user_tokens") as revoke:
        assert sweep_email_bans() == SweepCounts(deactivated=0, revoked=0)
    assert [c.args[0].pk for c in revoke.call_args_list] == [user.pk]


@patch("notifications.signals.notification_requested")
def test_account_reactivated_after_the_list_was_read_is_deactivated(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """The sweep reads the account again under its row lock, so a stale inactive read does not skip it."""
    user = _make(django_user_model, "target+r@example.com")
    _ban()
    stale = RevelUser.objects.get(pk=user.pk)
    stale.is_active = False  # as read before the account became active again

    with patch("accounts.service.global_ban_service._accounts_matching_email_ban", return_value=[stale]):
        assert sweep_email_bans() == SweepCounts(deactivated=1, revoked=0)

    user.refresh_from_db()
    assert user.is_active is False


@patch("notifications.signals.notification_requested")
def test_account_whose_email_changed_after_the_list_was_read_is_skipped(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    user = _make(django_user_model, "other@example.com")
    _ban()
    stale = RevelUser.objects.get(pk=user.pk)
    stale.email = "target+x@example.com"  # as read before the email change

    with patch("accounts.service.global_ban_service._accounts_matching_email_ban", return_value=[stale]):
        assert sweep_email_bans() == SweepCounts(deactivated=0, revoked=0)

    user.refresh_from_db()
    assert user.is_active is True


@patch("notifications.signals.notification_requested")
def test_account_deleted_after_the_list_was_read_is_skipped(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """An account deleted before the row lock does not stop the sweep of the others."""
    gone = _make(django_user_model, "target+g@example.com")
    stale = RevelUser.objects.get(pk=gone.pk)
    kept = _make(django_user_model, "target+k@example.com")
    _ban()
    gone.delete()

    with patch(
        "accounts.service.global_ban_service._accounts_matching_email_ban",
        return_value=[stale, RevelUser.objects.get(pk=kept.pk)],
    ):
        assert sweep_email_bans() == SweepCounts(deactivated=1, revoked=0)

    kept.refresh_from_db()
    assert kept.is_active is False


@patch("notifications.signals.notification_requested")
def test_reapply_reads_the_ban_by_address(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    """A ban changed to another address or deleted after it was read is not applied with its old address."""
    variant = _make(django_user_model, "Target+x@example.com")
    _ban()

    GlobalBan.objects.filter(normalized_value=BANNED).update(
        value="else@example.com", normalized_value="else@example.com"
    )
    assert reapply_email_ban(BANNED) == SweepCounts(deactivated=0, revoked=0)
    GlobalBan.objects.filter(normalized_value="else@example.com").delete()
    assert reapply_email_ban(BANNED) == SweepCounts(deactivated=0, revoked=0)

    variant.refresh_from_db()
    assert variant.is_active is True


@patch("notifications.signals.notification_requested")
def test_reapply_locks_only_accounts_and_never_writes_a_ban(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """Lock order: account rows (FOR NO KEY UPDATE, like the GDPR deletion); ban rows are never locked or written."""
    _make(django_user_model, "Target+x@example.com")
    _ban()

    with CaptureQueriesContext(connection) as ctx:
        reapply_email_ban(BANNED)

    sqls = [q["sql"] for q in ctx.captured_queries]
    account_locks = [sql for sql in sqls if re.search(r'FROM "accounts_reveluser".*FOR (NO KEY )?UPDATE', sql)]
    # The first account lock is the NO KEY one (the mark read inside deactivate_user_for_ban follows on the same row).
    assert account_locks
    assert "FOR NO KEY UPDATE" in account_locks[0]
    ban_sqls = [sql for sql in sqls if '"accounts_globalban"' in sql]
    assert ban_sqls
    assert not any(re.search(r"FOR (NO KEY )?UPDATE|FOR (KEY )?SHARE|^UPDATE|^DELETE|^INSERT", sql) for sql in ban_sqls)


@patch("notifications.signals.notification_requested")
def test_sweep_commits_each_account_on_its_own(_mock_signal: MagicMock, django_user_model: t.Type[RevelUser]) -> None:
    """A failure on one account does not undo the accounts done before it."""
    _make(django_user_model, "target+a@example.com")
    _make(django_user_model, "target+b@example.com")
    _ban()
    real = global_ban_service.deactivate_user_for_ban
    done: list[t.Any] = []

    def fail_second(user: RevelUser, reason: str) -> None:
        if done:
            raise RuntimeError("boom")
        real(user, reason=reason)
        done.append(user.pk)

    with (
        patch("accounts.service.global_ban_service.deactivate_user_for_ban", side_effect=fail_second),
        pytest.raises(RuntimeError),
    ):
        sweep_email_bans()

    assert RevelUser.objects.get(pk=done[0]).is_active is False


@patch("notifications.signals.notification_requested")
def test_email_ban_without_a_normalized_address_covers_nobody(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """A row inserted without save() and an empty normalized value never matches accounts with an empty email."""
    no_email = django_user_model.objects.create_user(username="no-email", email="", password="strong-password-123!")
    _ban(value="x@example.com", normalized="")

    assert sweep_email_bans() == SweepCounts(deactivated=0, revoked=0)

    no_email.refresh_from_db()
    assert no_email.is_active is True


@patch("notifications.signals.notification_requested")
def test_command_show_emails_lists_addresses_and_flags_the_banned_spelling(
    _mock_signal: MagicMock, django_user_model: t.Type[RevelUser]
) -> None:
    """``--show-emails`` adds the address; ``same_spelling_as_ban`` marks the account the ban names verbatim."""
    named = _make(django_user_model, "victim+spam@example.com")
    real = _make(django_user_model, "victim@example.com")
    _ban(value="victim+spam@example.com", normalized="victim@example.com")
    out = StringIO()

    call_command("sweep_email_bans", "--show-emails", stdout=out)

    lines = sorted(out.getvalue().strip().splitlines()[:-1])
    assert lines == sorted(
        [
            f"deactivate\tuser={named.pk}\tverified=False\tsame_spelling_as_ban=True\temail=victim+spam@example.com",
            f"deactivate\tuser={real.pk}\tverified=False\tsame_spelling_as_ban=False\temail=victim@example.com",
        ]
    )
