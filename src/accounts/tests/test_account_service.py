# src/accounts/tests/test_account_service.py

import typing as t
from unittest.mock import ANY, MagicMock, patch

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ninja.errors import HttpError
from structlog.testing import capture_logs

from accounts import schema
from accounts.exceptions import LinkTokenError, LinkTokenErrorCode
from accounts.jwt import create_token
from accounts.models import Referral, ReferralCode, RevelUser
from accounts.service import account as account_service
from accounts.tasks import AccountEmail
from notifications.enums import DeliveryChannel, NotificationType
from notifications.models import NotificationPreference, get_default_notification_type_settings
from telegram.models import TelegramUser

pytestmark = pytest.mark.django_db


class TestRegisterUserSchemaEmailNormalization:
    """Tests for email normalization in RegisterUserSchema."""

    def test_uppercase_email_converted_to_lowercase(self) -> None:
        """Test that uppercase email is converted to lowercase."""
        payload = schema.RegisterUserSchema(
            email="TEST@EXAMPLE.COM",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            accept_toc_and_privacy=True,
        )
        assert payload.email == "test@example.com"

    def test_mixed_case_email_converted_to_lowercase(self) -> None:
        """Test that mixed case email is converted to lowercase."""
        payload = schema.RegisterUserSchema(
            email="Test.User@Example.COM",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            accept_toc_and_privacy=True,
        )
        assert payload.email == "test.user@example.com"

    def test_lowercase_email_stays_lowercase(self) -> None:
        """Test that already lowercase email remains unchanged."""
        payload = schema.RegisterUserSchema(
            email="user@example.com",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            accept_toc_and_privacy=True,
        )
        assert payload.email == "user@example.com"

    @patch("accounts.tasks.send_account_email.delay")
    def test_registration_saves_lowercase_email(self, mock_send_email: MagicMock) -> None:
        """Test that user registration saves email as lowercase in database."""
        payload = schema.RegisterUserSchema(
            email="MixedCase@Example.COM",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            accept_toc_and_privacy=True,
        )
        user, _ = account_service.register_user(payload)

        assert user.email == "mixedcase@example.com"
        assert user.username == "mixedcase@example.com"


# transaction=True: register_user dispatches send_account_email via transaction.on_commit.
# In default pytest-django mode the wrapping transaction is rolled back and the callback never
# fires, breaking the delay_mock assertion.
@pytest.mark.django_db(transaction=True)
@patch("accounts.tasks.send_account_email.delay")
def test_register_user_success(mock_send_email: MagicMock, valid_register_payload: schema.RegisterUserSchema) -> None:
    """Test successful user registration creates a user and sends an email."""
    assert RevelUser.objects.count() == 0

    user, token = account_service.register_user(valid_register_payload)

    assert RevelUser.objects.count() == 1
    assert user.username == valid_register_payload.email
    assert not user.email_verified
    assert user.is_active  # Active by default to allow email verification
    mock_send_email.assert_called_once_with(
        AccountEmail.VERIFICATION, user.email, token=token, context={"language": user.language, "deletion_token": ANY}
    )


@patch("accounts.tasks.send_account_email.delay")
def test_register_user_already_exists(
    mock_send_email: MagicMock, user: RevelUser, valid_register_payload: schema.RegisterUserSchema
) -> None:
    """Test registering with an email that already exists raises an HttpError."""
    valid_register_payload.email = user.email
    user.email_verified = True  # Make user verified
    user.save()

    with pytest.raises(HttpError, match="A user with this email already exists."):
        account_service.register_user(valid_register_payload)

    assert RevelUser.objects.count() == 1
    mock_send_email.assert_not_called()


@patch("accounts.tasks.send_account_email.delay")
def test_register_user_sends_activation_for_guest(mock_activation: MagicMock, guest_user: RevelUser) -> None:
    """Test that registering with a guest email sends activation email and raises 400."""
    original_password = guest_user.password
    payload = schema.RegisterUserSchema(
        email=guest_user.email,
        password1="a-Strong-password-123!",
        password2="a-Strong-password-123!",
        first_name="Real",
        last_name="Person",
        accept_toc_and_privacy=True,
    )

    with pytest.raises(HttpError, match="A user with this email already exists."):
        account_service.register_user(payload)

    mock_activation.assert_called_once()
    # Guest account must NOT be modified
    guest_user.refresh_from_db()
    assert guest_user.guest is True
    assert guest_user.first_name == "Guest"
    assert guest_user.last_name == "User"
    assert guest_user.password == original_password


@patch("accounts.tasks.send_account_email.delay")
def test_register_user_sends_activation_for_verified_guest(mock_activation: MagicMock, guest_user: RevelUser) -> None:
    """Test that registration sends activation for a guest even with anomalous email_verified=True."""
    guest_user.email_verified = True
    guest_user.save(update_fields=["email_verified"])

    payload = schema.RegisterUserSchema(
        email=guest_user.email,
        password1="a-Strong-password-123!",
        password2="a-Strong-password-123!",
        first_name="Real",
        last_name="Person",
        accept_toc_and_privacy=True,
    )

    with pytest.raises(HttpError, match="A user with this email already exists."):
        account_service.register_user(payload)

    mock_activation.assert_called_once()
    guest_user.refresh_from_db()
    assert guest_user.guest is True


@patch("accounts.tasks.send_account_email.delay")
def test_register_guest_activation_uses_password_reset_token(mock_activation: MagicMock, guest_user: RevelUser) -> None:
    """Test that the activation email uses a password-reset token so reset_password() handles conversion."""
    payload = schema.RegisterUserSchema(
        email=guest_user.email,
        password1="a-Strong-password-123!",
        password2="a-Strong-password-123!",
        accept_toc_and_privacy=True,
    )

    with pytest.raises(HttpError):
        account_service.register_user(payload)

    mock_activation.assert_called_once()
    token = mock_activation.call_args.kwargs["token"]
    # The token must be decodable as a PasswordResetJWTPayloadSchema
    decoded = account_service.token_to_payload(token, schema.PasswordResetJWTPayloadSchema)
    assert decoded.user_id == guest_user.id


def test_verify_email_success(user: RevelUser) -> None:
    """Test that a valid verification token correctly verifies the user's email."""
    user.email_verified = False
    user.save()
    payload = schema.VerifyEmailJWTPayloadSchema(
        user_id=user.id, email=user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    verified_user = account_service.verify_email(token)

    assert verified_user.id == user.id
    verified_user.refresh_from_db()
    assert verified_user.email_verified is True
    assert verified_user.is_active is True


def test_verify_email_invalid_token(user: RevelUser) -> None:
    """A bad token raises the coded link-token error."""
    with pytest.raises(LinkTokenError) as exc_info:
        account_service.verify_email("this.is.a.bad.token")
    assert exc_info.value.code == LinkTokenErrorCode.INVALID_TOKEN


def test_verify_email_blocks_guest_user(guest_user: RevelUser) -> None:
    """Test that guest users cannot verify their email through the registration flow."""
    payload = schema.VerifyEmailJWTPayloadSchema(
        user_id=guest_user.id, email=guest_user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    with pytest.raises(HttpError, match="Invalid verification token."):
        account_service.verify_email(token)

    guest_user.refresh_from_db()
    assert guest_user.guest is True
    assert guest_user.email_verified is False
    assert guest_user.is_active is True  # is_active must not be toggled


def test_verify_email_consistently_rejects_guest_on_retry(guest_user: RevelUser) -> None:
    """Test that a guest user is rejected on every attempt, not just the first.

    The guest guard fires before blacklist_token, so the token is never consumed
    and the guard blocks on every retry.
    """
    payload = schema.VerifyEmailJWTPayloadSchema(
        user_id=guest_user.id, email=guest_user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    with pytest.raises(HttpError, match="Invalid verification token."):
        account_service.verify_email(token)

    with pytest.raises(HttpError, match="Invalid verification token."):
        account_service.verify_email(token)


def test_verify_email_succeeds_for_converted_guest(guest_user: RevelUser) -> None:
    """Test that a former guest who set their password can verify their email.

    Exercises the path where a guest was converted via reset_password() (the
    activation link flow). After conversion, the user is no longer a guest and
    email verification succeeds.
    """
    # Convert the guest via password reset (activation link flow)
    reset_payload = schema.PasswordResetJWTPayloadSchema(
        user_id=guest_user.id, email=guest_user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    reset_token = create_token(reset_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)
    account_service.reset_password(reset_token, "a-Strong-password-123!")

    guest_user.refresh_from_db()
    assert guest_user.guest is False
    assert guest_user.email_verified is True


@patch("accounts.service.account.send_verification_email_for_user")
def test_resend_verification_email_blocks_guest_user(mock_send: MagicMock, guest_user: RevelUser) -> None:
    """Test that verification emails are not sent to guest users."""
    account_service.resend_verification_email(guest_user.email)

    mock_send.assert_not_called()
    guest_user.refresh_from_db()
    assert guest_user.guest is True
    assert guest_user.email_verified is False


@patch("accounts.tasks.send_account_email.delay")
def test_register_user_existing_unverified_non_guest(
    mock_send_email: MagicMock,
    user: RevelUser,
    valid_register_payload: schema.RegisterUserSchema,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Re-registering an unverified non-guest email contests it, sends a new link and changes nothing stored."""
    valid_register_payload.email = user.email
    user.email_verified = False
    user.save(update_fields=["email_verified"])
    stored_hash = RevelUser.objects.get(pk=user.pk).password
    stored_first_name = RevelUser.objects.get(pk=user.pk).first_name
    assert stored_first_name != valid_register_payload.first_name

    with django_capture_on_commit_callbacks(execute=True):
        returned, token = account_service.register_user(valid_register_payload)

    assert returned.pk != user.pk  # built from the payload, not the stored row
    assert returned.first_name == valid_register_payload.first_name
    assert RevelUser.objects.count() == 1
    user.refresh_from_db()
    assert user.signup_contested_at is not None
    assert user.password == stored_hash
    assert user.first_name == stored_first_name
    mock_send_email.assert_called_once()
    assert mock_send_email.call_args.kwargs["token"] == token


# transaction=True: request_password_reset dispatches send_account_email via transaction.on_commit.
# Default pytest-django mode rolls back the wrapping transaction so the callback never fires.
@pytest.mark.django_db(transaction=True)
@patch("accounts.tasks.send_account_email.delay")
def test_request_password_reset_success(mock_send_email: MagicMock, user: RevelUser) -> None:
    """Test requesting a password reset sends an email for an existing user."""
    token = account_service.request_password_reset(user.email)
    assert token is not None
    mock_send_email.assert_called_once_with(
        AccountEmail.PASSWORD_RESET, user.email, token=token, context={"language": user.language}
    )


@patch("accounts.tasks.send_account_email.delay")
def test_request_password_reset_nonexistent_user(mock_send_email: MagicMock) -> None:
    """Test that no email is sent for a nonexistent user (to prevent enumeration)."""
    token = account_service.request_password_reset("nobody@example.com")
    assert token is None
    mock_send_email.assert_not_called()


# transaction=True: request_password_reset dispatches send_account_email via transaction.on_commit.
# Default pytest-django mode rolls back the wrapping transaction so the callback never fires.
@pytest.mark.django_db(transaction=True)
@patch("accounts.tasks.send_account_email.delay")
def test_request_password_reset_for_guest_user(mock_send_email: MagicMock, guest_user: RevelUser) -> None:
    """Test that guest users can request a password reset (converts them on reset)."""
    token = account_service.request_password_reset(guest_user.email)
    assert token is not None
    mock_send_email.assert_called_once_with(
        AccountEmail.PASSWORD_RESET, guest_user.email, token=token, context={"language": guest_user.language}
    )


def test_reset_password_converts_guest_user(guest_user: RevelUser) -> None:
    """Test that resetting password for a guest user converts them to a full user."""
    payload = schema.PasswordResetJWTPayloadSchema(
        user_id=guest_user.id, email=guest_user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    reset_user = account_service.reset_password(token, "a-new-valid-Password-123!")

    reset_user.refresh_from_db()
    assert reset_user.guest is False
    assert reset_user.email_verified is True
    assert reset_user.check_password("a-new-valid-Password-123!")


def test_reset_password_success(user: RevelUser) -> None:
    """Test that a user's password can be successfully reset with a valid token."""
    old_password_hash = user.password
    payload = schema.PasswordResetJWTPayloadSchema(
        user_id=user.id, email=user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    new_valid_password = "a-new-valid-Password-123!"
    reset_user = account_service.reset_password(token, new_valid_password)

    reset_user.refresh_from_db()
    assert reset_user.password != old_password_hash
    assert reset_user.check_password(new_valid_password)


def test_reset_password_of_a_verified_account_detaches_telegram(user: RevelUser) -> None:
    """A password reset signs out linked Telegram accounts too, not only sessions and app tokens."""
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    TelegramUser.objects.create(telegram_id=7001, user=user)
    payload = schema.PasswordResetJWTPayloadSchema(
        user_id=user.id, email=user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    account_service.reset_password(token, "a-new-valid-Password-123!")

    assert not user.telegram_users.exists()
    assert TelegramUser.objects.filter(telegram_id=7001, user__isnull=True).exists()


def test_reset_password_disables_telegram_in_notification_preferences(
    user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The detach sends the unlink signal, so TELEGRAM leaves the global list and every per-type override."""
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    TelegramUser.objects.create(telegram_id=7003, user=user)
    prefs = NotificationPreference.objects.get(user=user)
    prefs.enabled_channels = [DeliveryChannel.EMAIL, DeliveryChannel.TELEGRAM]
    prefs.notification_type_settings = {NotificationType.EVENT_UPDATED: {"enabled": True, "channels": ["telegram"]}}
    prefs.save()
    payload = schema.PasswordResetJWTPayloadSchema(
        user_id=user.id, email=user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    with django_capture_on_commit_callbacks(execute=True):
        account_service.reset_password(token, "a-new-valid-Password-123!")

    prefs.refresh_from_db()
    assert DeliveryChannel.TELEGRAM not in prefs.enabled_channels
    assert prefs.notification_type_settings[NotificationType.EVENT_UPDATED]["channels"] == []


@patch("accounts.tasks.send_account_email.delay")
def test_reset_password_for_identity_only_user_sets_usable_password(
    mock_send_email: MagicMock, google_user: RevelUser
) -> None:
    """An account created through an IdP can gain a password via the normal reset flow (spec §2 coexist)."""
    assert not google_user.has_usable_password()
    token = account_service.request_password_reset(google_user.email)
    assert token
    account_service.reset_password(token, "a-New-strong-password-456!")
    google_user.refresh_from_db()
    assert google_user.has_usable_password()
    assert google_user.check_password("a-New-strong-password-456!")
    assert google_user.external_identities.exists()


# transaction=True: request_account_deletion dispatches send_account_email via transaction.on_commit.
# Default pytest-django mode rolls back the wrapping transaction so the callback never fires.
@pytest.mark.django_db(transaction=True)
@patch("accounts.tasks.send_account_email.delay")
def test_request_account_deletion(mock_send_email: MagicMock, user: RevelUser) -> None:
    """Test that requesting account deletion sends the correct email task."""
    token = account_service.request_account_deletion(user)
    assert token is not None
    mock_send_email.assert_called_once_with(
        AccountEmail.DELETION, user.email, token=token, context={"language": user.language}
    )


# transaction=True: confirm_account_deletion dispatches delete_user_account via transaction.on_commit.
# Default pytest-django mode rolls back the wrapping transaction so the eager task never runs and
# the user is never deleted.
@pytest.mark.django_db(transaction=True)
def test_confirm_account_deletion_success(user: RevelUser) -> None:
    """Test that a valid deletion token successfully deletes the user."""
    payload = schema.DeleteAccountJWTPayloadSchema(
        user_id=user.id, email=user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)
    user_id = user.id

    assert RevelUser.objects.filter(id=user_id).exists()
    account_service.confirm_account_deletion(token)
    # With CELERY_TASK_ALWAYS_EAGER=True, the task runs synchronously
    assert not RevelUser.objects.filter(id=user_id).exists()


def test_confirm_account_deletion_locks_user_row_before_owner_check(user: RevelUser) -> None:
    """The user row is locked FOR NO KEY UPDATE before the organization-ownership check (#1669).

    Not ``transaction=True`` on purpose: the deletion task (dispatched on commit) takes its own account lock, which
    would satisfy the assertion without the confirmation step's lock.
    """
    payload = schema.DeleteAccountJWTPayloadSchema(
        user_id=user.id, email=user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    with CaptureQueriesContext(connection) as ctx:
        account_service.confirm_account_deletion(token)

    sqls = [q["sql"] for q in ctx.captured_queries]
    lock_at = next(i for i, sql in enumerate(sqls) if "accounts_reveluser" in sql and "FOR NO KEY UPDATE" in sql)
    owner_check_at = next(i for i, sql in enumerate(sqls) if 'FROM "events_organization"' in sql)
    assert lock_at < owner_check_at


@patch("accounts.tasks.send_account_email.delay")
def test_full_guest_to_full_user_lifecycle(mock_activation: MagicMock, guest_user: RevelUser) -> None:
    """Test the complete guest activation lifecycle.

    1. Guest user exists with event data
    2. Someone registers with that email → 400, activation email sent
    3. Click activation link (password reset) → guest converted to full user
    """
    guest_id = guest_user.id

    # Step 1: Attempt registration — should get 400 + activation email
    payload = schema.RegisterUserSchema(
        email=guest_user.email,
        password1="a-Strong-password-123!",
        password2="a-Strong-password-123!",
        first_name="Real",
        last_name="Person",
        accept_toc_and_privacy=True,
    )

    with pytest.raises(HttpError, match="A user with this email already exists."):
        account_service.register_user(payload)

    mock_activation.assert_called_once()
    activation_token = mock_activation.call_args.kwargs["token"]

    # Guest is still a guest
    guest_user.refresh_from_db()
    assert guest_user.guest is True

    # Step 2: Click the activation link (password reset with the token)
    converted_user = account_service.reset_password(activation_token, "a-Strong-password-123!")

    # User is now a full user
    converted_user.refresh_from_db()
    assert converted_user.id == guest_id
    assert converted_user.guest is False
    assert converted_user.email_verified is True
    assert converted_user.check_password("a-Strong-password-123!")
    assert RevelUser.objects.count() == 1


class TestRegisterWithReferralCode:
    """Tests for referral code handling during registration."""

    @pytest.fixture
    def referrer(self, django_user_model: t.Type[RevelUser]) -> RevelUser:
        return django_user_model.objects.create_user(
            username="referrer@example.com",
            email="referrer@example.com",
            password="strong-password-123!",
        )

    @pytest.fixture
    def active_code(self, referrer: RevelUser) -> ReferralCode:
        return ReferralCode.objects.create(user=referrer, code="TESTCODE")

    @patch("accounts.tasks.send_account_email.delay")
    def test_register_with_valid_referral_code(self, mock_send_email: MagicMock, active_code: ReferralCode) -> None:
        """Test that a valid referral code creates a Referral record."""
        payload = schema.RegisterUserSchema(
            email="referred@example.com",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            referral_code="TESTCODE",
            accept_toc_and_privacy=True,
        )

        user, _ = account_service.register_user(payload)

        referral = Referral.objects.get(referred_user=user)
        assert referral.referral_code == active_code
        assert referral.referrer == active_code.user
        assert referral.revenue_share_percent == settings.DEFAULT_REFERRAL_SHARE_PERCENT

    @patch("accounts.tasks.send_account_email.delay")
    def test_register_with_case_insensitive_referral_code(
        self, mock_send_email: MagicMock, active_code: ReferralCode
    ) -> None:
        """Test that referral code lookup is case-insensitive."""
        payload = schema.RegisterUserSchema(
            email="referred@example.com",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            referral_code="testcode",
            accept_toc_and_privacy=True,
        )

        user, _ = account_service.register_user(payload)

        assert Referral.objects.filter(referred_user=user, referral_code=active_code).exists()

    @patch("accounts.tasks.send_account_email.delay")
    def test_register_with_lowercase_stored_code_any_case(
        self, mock_send_email: MagicMock, referrer: RevelUser
    ) -> None:
        """Registration matches codes case-insensitively regardless of stored case."""
        code = ReferralCode.objects.create(user=referrer, code="mixed-Case")
        payload = schema.RegisterUserSchema(
            email="new@example.com",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            referral_code="MIXED-CASE",
            accept_toc_and_privacy=True,
        )
        user, _ = account_service.register_user(payload)
        assert Referral.objects.get(referred_user=user).referral_code == code

    def test_register_with_invalid_referral_code_fails(self) -> None:
        """Test that an invalid referral code raises 422."""
        payload = schema.RegisterUserSchema(
            email="referred@example.com",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            referral_code="NOSUCHCODE",
            accept_toc_and_privacy=True,
        )

        with pytest.raises(HttpError, match="Invalid or inactive referral code."):
            account_service.register_user(payload)

        assert RevelUser.objects.filter(email="referred@example.com").count() == 0
        assert Referral.objects.count() == 0

    def test_register_with_inactive_referral_code_fails(self, referrer: RevelUser) -> None:
        """Test that an inactive referral code raises 422."""
        ReferralCode.objects.create(user=referrer, code="DISABLED", is_active=False)

        payload = schema.RegisterUserSchema(
            email="referred@example.com",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            referral_code="DISABLED",
            accept_toc_and_privacy=True,
        )

        with pytest.raises(HttpError, match="Invalid or inactive referral code."):
            account_service.register_user(payload)

        assert RevelUser.objects.filter(email="referred@example.com").count() == 0

    @patch("accounts.tasks.send_account_email.delay")
    def test_register_without_referral_code(self, mock_send_email: MagicMock) -> None:
        """Test that registration without a referral code creates no Referral."""
        payload = schema.RegisterUserSchema(
            email="noreferral@example.com",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            accept_toc_and_privacy=True,
        )

        user, _ = account_service.register_user(payload)

        assert not Referral.objects.filter(referred_user=user).exists()

    def test_register_with_empty_referral_code_fails(self) -> None:
        """Test that an explicitly provided empty referral code raises 422."""
        payload = schema.RegisterUserSchema(
            email="referred@example.com",
            password1="a-Strong-password-123!",
            password2="a-Strong-password-123!",
            referral_code="",
            accept_toc_and_privacy=True,
        )

        with pytest.raises(HttpError, match="Invalid or inactive referral code."):
            account_service.register_user(payload)

        assert RevelUser.objects.filter(email="referred@example.com").count() == 0


def test_reset_password_for_banned_user_is_blocked_and_token_stays_consumed(user: RevelUser) -> None:
    """A ban added after the token was issued blocks the reset with a 403, and the token is
    blacklisted *durably* — the raise must not roll the blacklist row back with the reset's
    savepoint, or the token would become redeemable again once the ban is lifted."""
    from ninja_jwt.token_blacklist.models import BlacklistedToken

    from accounts.models import GlobalBan

    payload = schema.PasswordResetJWTPayloadSchema(
        user_id=user.id, email=user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)
    ban = GlobalBan.objects.create(
        ban_type=GlobalBan.BanType.EMAIL, value=user.email, normalized_value=user.email, reason="spam"
    )

    with pytest.raises(HttpError) as exc:
        account_service.reset_password(token, "a-new-valid-Password-123!")
    assert exc.value.status_code == 403
    assert BlacklistedToken.objects.filter(token__jti=payload.jti).exists()

    ban.delete()
    with pytest.raises(HttpError) as exc:
        account_service.reset_password(token, "a-new-valid-Password-123!")
    assert exc.value.status_code == 401  # blacklisted, not redeemable


@patch("accounts.tasks.send_account_email.delay")
def test_reset_password_enrolls_a_converted_guest_with_an_approved_invite(
    mock_send_email: MagicMock, guest_user: RevelUser, superuser: RevelUser
) -> None:
    """A guest with an approved referral invite is enrolled when they become a full user."""
    from accounts.models import ReferralApplication, ReferralCode
    from accounts.service import referral_application_service

    application = ReferralApplication.objects.create(
        email=guest_user.email, code="guestcode", source=ReferralApplication.Source.INVITE
    )
    referral_application_service.approve(application, actor=superuser)
    assert not ReferralCode.objects.filter(user=guest_user).exists()

    payload = schema.PasswordResetJWTPayloadSchema(
        user_id=guest_user.id, email=guest_user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    token = create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)
    account_service.reset_password(token, "a-new-valid-Password-123!")

    assert ReferralCode.objects.get(user=guest_user).code == "guestcode"
    application.refresh_from_db()
    assert application.user == guest_user


def test_reset_password_conversion_clears_guest_notification_defaults(guest_user: RevelUser) -> None:
    """Converting a guest via password reset removes the guest-default notification overrides (#1248)."""
    assert guest_user.notification_preferences.notification_type_settings != get_default_notification_type_settings()
    reset_payload = schema.PasswordResetJWTPayloadSchema(
        user_id=guest_user.id, email=guest_user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    reset_token = create_token(reset_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

    account_service.reset_password(reset_token, "a-Strong-password-123!")

    guest_user.notification_preferences.refresh_from_db()
    assert guest_user.notification_preferences.notification_type_settings == get_default_notification_type_settings()


def test_token_of_another_shape_is_logged_without_its_content() -> None:
    """The pydantic error quotes the payload, so the log keeps only its type (#1650)."""
    token = create_token(
        {"type": "email_verification", "email": "quoted-input-value", "aud": settings.JWT_AUDIENCE},
        settings.SECRET_KEY,
        settings.JWT_ALGORITHM,
    )
    with capture_logs() as logs, pytest.raises(LinkTokenError):
        account_service.verify_email(token)
    (entry,) = [log for log in logs if log["event"] == "token_validation_failed"]
    assert entry["error"] == "ValidationError"
    assert "quoted-input-value" not in str(entry)
