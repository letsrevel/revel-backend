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
