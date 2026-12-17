"""Email bans cover every spelling of the banned mailbox (case, ``+tag`` and Gmail dots)."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.db.models.signals import post_save

from accounts.models import GlobalBan, RevelUser
from accounts.service.global_ban_service import process_email_ban
from accounts.signals import handle_global_ban_created

pytestmark = pytest.mark.django_db


def _save_ban_without_signal(ban: GlobalBan) -> None:
    """Save a GlobalBan without triggering the post_save signal handler."""
    post_save.disconnect(handle_global_ban_created, sender=GlobalBan)
    try:
        ban.save()
    finally:
        post_save.connect(handle_global_ban_created, sender=GlobalBan)


class TestProcessEmailBanVariants:
    @patch("notifications.signals.notification_requested")
    def test_gmail_variants_are_all_deactivated(
        self, _mock_signal: MagicMock, django_user_model: t.Type[RevelUser], admin_user: RevelUser
    ) -> None:
        """A ban covers every stored spelling of the same Gmail mailbox, and only those."""

        def make(email: str, **extra: t.Any) -> RevelUser:
            return django_user_model.objects.create_user(
                username=email, email=email, password="strong-password-123!", is_active=True, **extra
            )

        plain = make("firstlast@gmail.com")
        dotted = make("first.last@gmail.com")
        mixed = make("First.Last@gmail.com")
        tagged = make("f.i.r.s.t.last+tag@gmail.com")
        edge_dots = make("firstlast.+t@gmail.com")
        other_domain = make("firstlast@googlemail.com")
        unrelated = make("xfirstlast@gmail.com")
        suffixed = make("firstlastx@gmail.com")
        staff = make("fi.rstlast+s@gmail.com", is_staff=True)
        ban = GlobalBan(
            ban_type=GlobalBan.BanType.EMAIL, value="first.last+x@gmail.com", reason="Variants", created_by=admin_user
        )
        _save_ban_without_signal(ban)

        process_email_ban(ban)

        for user in (plain, dotted, mixed, tagged, edge_dots):
            user.refresh_from_db()
            assert user.is_active is False, user.email
        for user in (other_domain, unrelated, suffixed, staff):
            user.refresh_from_db()
            assert user.is_active is True, user.email
        ban.refresh_from_db()
        # The account stored under the normalized address is the ban's primary account.
        assert ban.user == plain

    @patch("notifications.signals.notification_requested")
    def test_non_dot_provider_keeps_dots_significant(
        self, _mock_signal: MagicMock, django_user_model: t.Type[RevelUser], admin_user: RevelUser
    ) -> None:
        def make(email: str) -> RevelUser:
            return django_user_model.objects.create_user(
                username=email, email=email, password="strong-password-123!", is_active=True
            )

        exact = make("a.b@example.com")
        tagged = make("a.b+y@example.com")
        no_dot = make("ab@example.com")
        regex_trap = make("axb@example.com")
        ban = GlobalBan(
            ban_type=GlobalBan.BanType.EMAIL, value="a.b+x@example.com", reason="Plus", created_by=admin_user
        )
        _save_ban_without_signal(ban)

        process_email_ban(ban)

        for user in (exact, tagged):
            user.refresh_from_db()
            assert user.is_active is False, user.email
        for user in (no_dot, regex_trap):
            user.refresh_from_db()
            assert user.is_active is True, user.email
        ban.refresh_from_db()
        assert ban.user == exact


class TestNewEmailBanLinksOnlyTheExactAccount:
    @patch("notifications.signals.notification_requested")
    def test_no_exact_account_links_nothing_and_variants_keep_their_deletion_mark(
        self, _mock_signal: MagicMock, django_user_model: t.Type[RevelUser], admin_user: RevelUser
    ) -> None:
        """Without an account at the exact address, no variant gets the full (destructive) ban handling."""
        from datetime import timedelta

        from django.utils import timezone

        requested_at = timezone.now() - timedelta(days=2)
        variant = django_user_model.objects.create_user(
            username="t+v@example.com", email="t+v@example.com", password="strong-password-123!", is_active=False
        )
        RevelUser.objects.filter(pk=variant.pk).update(deletion_requested_at=requested_at)
        ban = GlobalBan(ban_type=GlobalBan.BanType.EMAIL, value="t@example.com", reason="R", created_by=admin_user)
        _save_ban_without_signal(ban)

        with patch("accounts.tasks.gdpr.account_deletion_dispatch") as deletion_dispatch:
            process_email_ban(ban)

        ban.refresh_from_db()
        assert ban.user is None
        deletion_dispatch.assert_not_called()
        variant.refresh_from_db()
        assert variant.deletion_requested_at == requested_at

    @patch("notifications.signals.notification_requested")
    def test_exact_account_is_linked_while_its_row_is_locked(
        self, _mock_signal: MagicMock, django_user_model: t.Type[RevelUser], admin_user: RevelUser
    ) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        exact = django_user_model.objects.create_user(
            username="t@example.com", email="t@example.com", password="strong-password-123!"
        )
        ban = GlobalBan(ban_type=GlobalBan.BanType.EMAIL, value="t@example.com", reason="R", created_by=admin_user)
        _save_ban_without_signal(ban)

        with CaptureQueriesContext(connection) as ctx:
            process_email_ban(ban)

        sqls = [q["sql"] for q in ctx.captured_queries]
        lock = next(
            i for i, sql in enumerate(sqls) if 'FROM "accounts_reveluser"' in sql and "FOR NO KEY UPDATE" in sql
        )
        link = next(i for i, sql in enumerate(sqls) if sql.startswith('UPDATE "accounts_globalban"'))
        assert lock < link
        ban.refresh_from_db()
        assert ban.user == exact

    @pytest.mark.parametrize("canonical_first", [True, False])
    @patch("notifications.signals.notification_requested")
    def test_banned_spelling_wins_over_the_normalized_account_in_any_pk_order(
        self,
        _mock_signal: MagicMock,
        canonical_first: bool,
        django_user_model: t.Type[RevelUser],
        admin_user: RevelUser,
    ) -> None:
        """With accounts at both ``t@`` and the banned ``t+v@``, only ``t+v@`` gets the full ban handling."""
        import uuid
        from datetime import timedelta

        from django.utils import timezone

        low, high = uuid.UUID(int=1), uuid.UUID(int=2)
        requested_at = timezone.now() - timedelta(days=2)
        canonical = django_user_model.objects.create_user(
            id=low if canonical_first else high,
            username="t@example.com",
            email="t@example.com",
            password="strong-password-123!",
            is_active=False,
        )
        RevelUser.objects.filter(pk=canonical.pk).update(deletion_requested_at=requested_at)
        literal = django_user_model.objects.create_user(
            id=high if canonical_first else low,
            username="t+v@example.com",
            email="t+v@example.com",
            password="strong-password-123!",
        )
        ban = GlobalBan(ban_type=GlobalBan.BanType.EMAIL, value="T+v@example.com", reason="R", created_by=admin_user)
        _save_ban_without_signal(ban)

        with patch("accounts.tasks.gdpr.account_deletion_dispatch") as deletion_dispatch:
            process_email_ban(ban)

        ban.refresh_from_db()
        assert ban.user == literal
        literal.refresh_from_db()
        assert literal.is_active is False
        canonical.refresh_from_db()
        assert canonical.deletion_requested_at == requested_at
        deletion_dispatch.assert_not_called()
