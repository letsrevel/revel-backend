"""Tests for the undo link of a confirmed email change (issue #1667)."""

import datetime
import json
import typing as t
from unittest.mock import MagicMock, patch

import pyotp
import pytest
from django.conf import settings
from django.db import IntegrityError
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja.errors import HttpError
from ninja_jwt.token_blacklist.models import BlacklistedToken
from ninja_jwt.tokens import RefreshToken

from accounts import schema
from accounts.exceptions import EmailChangeError, EmailChangeErrorCode, LinkTokenError, LinkTokenErrorCode
from accounts.jwt import create_token
from accounts.models import EmailChange, ExternalIdentity, RevelUser
from accounts.service import account as account_service
from accounts.service import email_change_revert as revert_service
from accounts.tasks import AccountEmail

pytestmark = pytest.mark.django_db

OLD = "testuser@example.com"
NEW = "intruder@example.com"


def _change_token(user: RevelUser, new_email: str) -> str:
    payload = schema.EmailChangeJWTPayloadSchema(
        user_id=user.id,
        email=user.email,
        new_email=new_email,
        exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        iat=timezone.now(),
    )
    return create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)


def _confirm(user: RevelUser, new_email: str, capture: t.Any) -> str:
    """Confirm an email change and return the undo token mailed to the old address."""
    with patch("accounts.tasks.send_account_email.delay") as mock_send:
        with capture(execute=True):
            account_service.confirm_email_change(_change_token(user, new_email))
    calls = [c for c in mock_send.call_args_list if c.args[0] == AccountEmail.CHANGE_COMPLETED_OLD]
    assert len(calls) == 1
    return t.cast(str, calls[0].kwargs["token"])


def _revert(token: str, capture: t.Any) -> MagicMock:
    with patch("accounts.tasks.send_account_email.delay") as mock_send:
        with capture(execute=True):
            revert_service.revert_email_change(token)
    return mock_send


class TestConfirmRecordsChange:
    def test_sets_timestamp_row_and_revert_link(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.email_changed_at is not None
        change = EmailChange.objects.get(user=user)
        assert (change.old_email, change.new_email) == (OLD, NEW)
        assert change.reverted_at is None and change.voided_at is None
        assert change.expires_at - change.changed_at == settings.EMAIL_CHANGE_REVERT_LIFETIME
        assert revert_service.has_live_email_revert(user)
        payload = account_service.token_to_payload(token, schema.EmailChangeRevertJWTPayloadSchema)
        assert payload.email_change_id == change.id

    def test_old_email_is_read_under_the_lock_when_another_change_commits_first(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        second = _change_token(user, "third@example.com")  # a second pending link, minted on OLD

        fired: list[bool] = []

        def ban_check_then_first_change_commits(_email: str) -> bool:
            # The second confirmation has loaded the row (still OLD); the first one now commits OLD -> NEW.
            if not fired:
                fired.append(True)
                _confirm(RevelUser.objects.get(pk=user.pk), NEW, django_capture_on_commit_callbacks)
            return False

        with (
            patch(
                "accounts.service.global_ban_service.is_email_globally_banned",
                side_effect=ban_check_then_first_change_commits,
            ),
            patch("accounts.tasks.send_account_email.delay") as mock_send,
            django_capture_on_commit_callbacks(execute=True),
        ):
            account_service.confirm_email_change(second)

        latest = EmailChange.objects.get(new_email="third@example.com")
        assert latest.old_email == NEW
        notices = [
            c
            for c in mock_send.call_args_list
            if c.args[0] == AccountEmail.CHANGE_COMPLETED_OLD
            and c.kwargs["context"]["new_email"] == "third@example.com"
        ]
        assert [c.args[1] for c in notices] == [NEW]

    def test_old_address_email_renders_revert_link(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        from django.core import mail

        from accounts.tasks import send_account_email

        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        send_account_email(
            AccountEmail.CHANGE_COMPLETED_OLD,
            OLD,
            token=token,
            context={"old_email": OLD, "new_email": NEW, "revert_hours": "72"},
        )
        assert f"/account/email-change-revert?token={token}" in mail.outbox[-1].body
        assert "72 hours" in mail.outbox[-1].body

    def test_old_address_email_without_token_still_renders(self, user: RevelUser) -> None:
        from django.core import mail

        from accounts.tasks import send_account_email

        send_account_email(AccountEmail.CHANGE_COMPLETED_OLD, OLD, context={"old_email": OLD, "new_email": NEW})
        assert "email-change-revert" not in mail.outbox[-1].body


class TestRevert:
    def test_happy_path(self, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        RefreshToken.for_user(user)
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        refresh = RefreshToken.for_user(user)  # a session of the new owner
        mock_send = _revert(token, django_capture_on_commit_callbacks)

        user.refresh_from_db()
        assert user.email == user.username == OLD
        assert user.email_verified is True
        assert not user.has_usable_password()
        assert user.credentials_changed_at is not None
        assert user.email_changed_at is not None
        assert BlacklistedToken.objects.filter(token__jti=refresh["jti"]).exists()
        assert EmailChange.objects.get(user=user).reverted_at is not None
        assert not revert_service.has_live_email_revert(user)
        reset_calls = [c for c in mock_send.call_args_list if c.args[0] == AccountEmail.PASSWORD_RESET]
        assert len(reset_calls) == 1
        assert reset_calls[0].args[1] == OLD

    def test_keeps_totp_enabled_before_the_change(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        secret = pyotp.random_base32()
        RevelUser.objects.filter(pk=user.pk).update(
            totp_active=True,
            totp_secret=secret,
            totp_changed_at=timezone.now() - datetime.timedelta(days=3),
        )
        user.refresh_from_db()
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.totp_active is True
        assert user.totp_secret == secret

    def test_turns_off_totp_enabled_after_the_change(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        secret = pyotp.random_base32()
        RevelUser.objects.filter(pk=user.pk).update(
            totp_active=True, totp_secret=secret, totp_changed_at=timezone.now() + datetime.timedelta(seconds=1)
        )
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.totp_active is False
        assert user.totp_secret != secret
        assert user.totp_changed_at is not None

    def test_removes_only_identities_created_at_or_after_the_change(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        ExternalIdentity.objects.create(user=user, provider="old-idp", subject="s1")
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        ExternalIdentity.objects.create(user=user, provider="new-idp", subject="s2")
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert list(user.external_identities.values_list("provider", flat=True)) == ["old-idp"]
        assert user.identities_changed_at is not None

    def test_keeps_identities_timestamp_when_none_removed(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.identities_changed_at is None

    def test_expired_link_refused(self, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        EmailChange.objects.filter(user=user).update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        with pytest.raises(LinkTokenError) as exc:
            revert_service.revert_email_change(token)
        assert exc.value.code == LinkTokenErrorCode.TOKEN_EXPIRED
        user.refresh_from_db()
        assert user.email == NEW
        # Any refusal other than email_taken burns the link.
        with pytest.raises(HttpError) as burned:
            revert_service.revert_email_change(token)
        assert burned.value.status_code == 401

    def test_link_is_single_use(self, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        _revert(token, django_capture_on_commit_callbacks)
        with pytest.raises(HttpError) as exc:
            revert_service.revert_email_change(token)
        assert exc.value.status_code == 401

    def test_works_after_a_later_password_reset(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        RevelUser.objects.filter(pk=user.pk).update(credentials_changed_at=timezone.now() + datetime.timedelta(hours=1))
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.email == OLD

    def test_second_change_a_to_b_to_c(self, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        token_a = _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        token_b = _confirm(user, "third@example.com", django_capture_on_commit_callbacks)
        _revert(token_a, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.email == OLD
        first, second = EmailChange.objects.filter(user=user).order_by("changed_at")
        assert first.reverted_at is not None and first.voided_at is None
        assert second.voided_at is not None and second.reverted_at is None
        with pytest.raises(LinkTokenError):
            revert_service.revert_email_change(token_b)

    def test_reverting_the_later_change_keeps_the_earlier_link(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token_a = _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        token_b = _confirm(user, "third@example.com", django_capture_on_commit_callbacks)
        _revert(token_b, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.email == NEW
        _revert(token_a, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.email == OLD

    def test_old_address_held_by_verified_account_refused_and_link_stays_usable(
        self, user: RevelUser, django_user_model: t.Type[RevelUser], django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        django_user_model.objects.create_user(username=OLD, email=OLD, password="x-strong-pass-1!", email_verified=True)
        with pytest.raises(EmailChangeError) as exc:
            revert_service.revert_email_change(token)
        assert exc.value.code == EmailChangeErrorCode.EMAIL_TAKEN
        user.refresh_from_db()
        assert user.email == NEW
        assert EmailChange.objects.get(user=user).reverted_at is None
        # Not burned: the same link answers email_taken again, not 401.
        with pytest.raises(EmailChangeError) as again:
            revert_service.revert_email_change(token)
        assert again.value.code == EmailChangeErrorCode.EMAIL_TAKEN

    def test_retry_succeeds_after_the_holder_frees_the_address(
        self, user: RevelUser, django_user_model: t.Type[RevelUser], django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        holder = django_user_model.objects.create_user(
            username=OLD, email=OLD, password="x-strong-pass-1!", email_verified=True
        )
        with pytest.raises(EmailChangeError):
            revert_service.revert_email_change(token)
        RevelUser.objects.filter(pk=holder.pk).update(username="freed@example.com", email="freed@example.com")
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.email == OLD
        with pytest.raises(HttpError) as used:
            revert_service.revert_email_change(token)
        assert used.value.status_code == 401

    def test_race_loss_on_the_address_leaves_the_link_usable(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        with patch.object(revert_service, "_lock_down", side_effect=IntegrityError):
            with pytest.raises(EmailChangeError) as exc:
                revert_service.revert_email_change(token)
        assert exc.value.code == EmailChangeErrorCode.EMAIL_TAKEN
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        assert user.email == OLD

    def test_old_address_held_by_newer_unverified_guest_displaces_it(
        self, user: RevelUser, django_user_model: t.Type[RevelUser], django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        guest = django_user_model.objects.create(username=OLD, email=OLD, guest=True, email_verified=False)
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        guest.refresh_from_db()
        assert user.email == OLD
        assert guest.email == guest.username == f"displaced-{guest.id}@revel.invalid"

    def test_old_address_held_by_newer_unverified_non_guest_displaces_it(
        self, user: RevelUser, django_user_model: t.Type[RevelUser], django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        holder = django_user_model.objects.create(username=OLD, email=OLD, guest=False, email_verified=False)
        _revert(token, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        holder.refresh_from_db()
        assert user.email == OLD
        assert holder.email == holder.username == f"displaced-{holder.id}@revel.invalid"

    def test_revert_unlinks_telegram(self, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        from telegram.models import TelegramUser

        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        tg = TelegramUser.objects.create(user=user, telegram_id=987654321)
        _revert(token, django_capture_on_commit_callbacks)
        tg.refresh_from_db()
        assert tg.user is None

    def test_failing_unlink_receiver_does_not_skip_the_reset_mail(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        """A raising unlink receiver must not stop the later commit callbacks (the reset mail)."""
        from telegram.models import TelegramUser
        from telegram.signals import telegram_account_unlinked

        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        TelegramUser.objects.create(user=user, telegram_id=987654322)

        def boom(**kwargs: t.Any) -> None:
            raise RuntimeError("receiver failed")

        telegram_account_unlinked.connect(boom, weak=False)
        try:
            mock_send = _revert(token, django_capture_on_commit_callbacks)
        finally:
            telegram_account_unlinked.disconnect(boom)
        assert any(c.args[0] == AccountEmail.PASSWORD_RESET for c in mock_send.call_args_list)

    def test_old_address_held_by_older_unverified_guest_refused(
        self, user: RevelUser, django_user_model: t.Type[RevelUser], django_capture_on_commit_callbacks: t.Any
    ) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        guest = django_user_model.objects.create(username=OLD, email=OLD, guest=True, email_verified=False)
        RevelUser.objects.filter(pk=guest.pk).update(date_joined=timezone.now() - datetime.timedelta(days=30))
        with pytest.raises(EmailChangeError):
            revert_service.revert_email_change(token)

    def test_account_pending_deletion_refused(self, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        RevelUser.objects.filter(pk=user.pk).update(deletion_requested_at=timezone.now())
        with pytest.raises(LinkTokenError):
            revert_service.revert_email_change(token)

    def test_endpoint(self, client: Client, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        with patch("accounts.tasks.send_account_email.delay"):
            response = client.post(
                reverse("api:email-change-revert"),
                data=json.dumps({"token": token}),
                content_type="application/json",
            )
        assert response.status_code == 200, response.content
        user.refresh_from_db()
        assert user.email == OLD

    def test_endpoint_invalid_token_is_400_with_code(self, client: Client) -> None:
        response = client.post(
            reverse("api:email-change-revert"),
            data=json.dumps({"token": "nope"}),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_token"


class TestLinksDoNotSurviveARevert:
    def test_reset_link_minted_for_the_new_address_is_refused(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        revert_token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        reset_token = account_service.create_password_reset_token(user)  # intruder, mailbox of NEW
        _revert(revert_token, django_capture_on_commit_callbacks)
        with pytest.raises(LinkTokenError) as exc:
            account_service.reset_password(reset_token, "a-New-strong-password-456!")
        assert exc.value.code == LinkTokenErrorCode.INVALID_TOKEN
        user.refresh_from_db()
        assert not user.has_usable_password()

    def test_reset_link_is_refused_when_the_revert_commits_after_the_unlocked_check(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        revert_token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        reset_token = account_service.create_password_reset_token(user)  # intruder, mailbox of NEW
        real_check = account_service._refuse_link_for_other_email

        def check_then_revert_commits(token: str, link_email: str, checked: RevelUser) -> None:
            real_check(token, link_email, checked)  # passes: the account is still on NEW
            _revert(revert_token, django_capture_on_commit_callbacks)

        with (
            patch.object(account_service, "_refuse_link_for_other_email", side_effect=check_then_revert_commits),
            pytest.raises(LinkTokenError) as exc,
        ):
            account_service.reset_password(reset_token, "a-New-strong-password-456!")
        assert exc.value.code == LinkTokenErrorCode.INVALID_TOKEN
        user.refresh_from_db()
        assert not user.has_usable_password()
        assert BlacklistedToken.objects.filter(token__token=reset_token).exists()

    def test_deletion_link_minted_for_the_new_address_is_refused(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        revert_token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        deletion_token = account_service.create_deletion_token(user)
        _revert(revert_token, django_capture_on_commit_callbacks)
        with pytest.raises(LinkTokenError):
            account_service.confirm_account_deletion(deletion_token)
        user.refresh_from_db()
        assert user.deletion_requested_at is None
        assert BlacklistedToken.objects.filter(token__token=deletion_token).exists()

    def test_deletion_link_is_refused_when_the_revert_commits_after_the_unlocked_check(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        revert_token = _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        # Minted directly: the request route refuses while the undo is live; the lock is the last line.
        deletion_token = account_service.create_deletion_token(user)
        real_check = account_service._refuse_link_for_other_email

        def check_then_revert_commits(token: str, link_email: str, checked: RevelUser) -> None:
            real_check(token, link_email, checked)  # passes: the account is still on NEW
            _revert(revert_token, django_capture_on_commit_callbacks)

        with (
            patch.object(account_service, "_refuse_link_for_other_email", side_effect=check_then_revert_commits),
            pytest.raises(LinkTokenError) as exc,
        ):
            account_service.confirm_account_deletion(deletion_token)
        assert exc.value.code == LinkTokenErrorCode.INVALID_TOKEN
        user.refresh_from_db()
        assert user.deletion_requested_at is None
        assert user.email == OLD
        assert BlacklistedToken.objects.filter(token__token=deletion_token).exists()

    def test_reset_link_for_the_current_address_still_works(self, user: RevelUser) -> None:
        reset_token = account_service.create_password_reset_token(user)
        account_service.reset_password(reset_token, "a-New-strong-password-456!")
        user.refresh_from_db()
        assert user.check_password("a-New-strong-password-456!")


class TestDeletionRequestBlocked:
    def test_refused_while_a_revert_is_live(self, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        with pytest.raises(HttpError) as exc:
            account_service.request_account_deletion(user)
        assert exc.value.status_code == 400

    def test_confirmation_refused_while_a_revert_is_live(
        self, user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        _confirm(user, NEW, django_capture_on_commit_callbacks)
        user.refresh_from_db()
        # A link for the current address minted while the undo is live (e.g. by a worker without the request check).
        deletion_token = account_service.create_deletion_token(user)
        with pytest.raises(HttpError) as exc:
            account_service.confirm_account_deletion(deletion_token)
        assert exc.value.status_code == 400
        user.refresh_from_db()
        assert user.is_active
        assert user.deletion_requested_at is None
        assert not BlacklistedToken.objects.filter(token__token=deletion_token).exists()

    def test_allowed_after_expiry(self, user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
        _confirm(user, NEW, django_capture_on_commit_callbacks)
        EmailChange.objects.filter(user=user).update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        user.refresh_from_db()
        with patch("accounts.tasks.send_account_email.delay"):
            assert account_service.request_account_deletion(user)

    def test_allowed_without_any_change(self, user: RevelUser) -> None:
        with patch("accounts.tasks.send_account_email.delay"):
            assert account_service.request_account_deletion(user)


class TestHasLiveEmailRevert:
    def _row(self, user: RevelUser, **kw: t.Any) -> EmailChange:
        now = timezone.now()
        defaults: dict[str, t.Any] = {
            "old_email": OLD,
            "new_email": NEW,
            "changed_at": now,
            "expires_at": now + datetime.timedelta(hours=1),
        }
        return EmailChange.objects.create(user=user, **{**defaults, **kw})

    def test_none(self, user: RevelUser) -> None:
        assert revert_service.has_live_email_revert(user) is False

    def test_live(self, user: RevelUser) -> None:
        self._row(user)
        assert revert_service.has_live_email_revert(user) is True

    @pytest.mark.parametrize(
        "kw",
        [
            {"reverted_at": timezone.now()},
            {"voided_at": timezone.now()},
            {"expires_at": timezone.now() - datetime.timedelta(minutes=1)},
        ],
    )
    def test_not_live(self, user: RevelUser, kw: dict[str, t.Any]) -> None:
        self._row(user, **kw)
        assert revert_service.has_live_email_revert(user) is False
