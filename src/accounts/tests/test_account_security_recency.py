"""Recency timestamps and purpose binding of the undo token (issue #1667)."""

import pytest
from django.conf import settings
from django.utils import timezone

from accounts import schema
from accounts.exceptions import LinkTokenError
from accounts.jwt import create_token
from accounts.models import EmailChange, RevelUser
from accounts.service import account as account_service
from accounts.service import account_tokens
from accounts.service import email_change_revert as revert_service
from accounts.service.auth import get_token_pair_for_user

pytestmark = pytest.mark.django_db


def test_reset_unverified_credentials_sets_totp_changed_at(unverified_user: RevelUser) -> None:
    assert unverified_user.totp_changed_at is None
    account_service.reset_unverified_credentials(unverified_user, password=None)
    unverified_user.refresh_from_db()
    assert unverified_user.totp_changed_at is not None


def test_new_recency_fields_default_to_none(user: RevelUser) -> None:
    assert (user.email_changed_at, user.totp_changed_at, user.identities_changed_at) == (None, None, None)


def _revert_token(user: RevelUser) -> str:
    now = timezone.now()
    change = EmailChange.objects.create(
        user=user,
        old_email=user.email,
        new_email="x@example.com",
        changed_at=now,
        expires_at=now + settings.EMAIL_CHANGE_REVERT_LIFETIME,
    )
    return account_tokens.create_email_change_revert_token(change)


def test_revert_token_is_refused_by_other_endpoints(user: RevelUser) -> None:
    token = _revert_token(user)
    for schema_class in (
        schema.EmailChangeJWTPayloadSchema,
        schema.PasswordResetJWTPayloadSchema,
        schema.DeleteAccountJWTPayloadSchema,
        schema.VerifyEmailJWTPayloadSchema,
    ):
        with pytest.raises(LinkTokenError):
            account_service.token_to_payload(token, schema_class)
    with pytest.raises(LinkTokenError):
        account_service.reset_password(token, "a-New-strong-password-456!")


def test_other_tokens_are_refused_by_revert(user: RevelUser) -> None:
    pair = get_token_pair_for_user(user)
    reset = account_service.create_password_reset_token(user)
    for token in (pair.access, pair.refresh, reset, account_service.create_deletion_token(user)):
        with pytest.raises(LinkTokenError):
            revert_service.revert_email_change(token)


def test_session_token_is_not_a_revert_token(user: RevelUser) -> None:
    pair = get_token_pair_for_user(user)
    with pytest.raises(LinkTokenError):
        account_service.token_to_payload(pair.access, schema.EmailChangeRevertJWTPayloadSchema)


def test_action_token_without_type_claim_is_refused(user: RevelUser) -> None:
    now = timezone.now()
    payload = schema.EmailChangeRevertJWTPayloadSchema(
        user_id=user.id, email=user.email, email_change_id=user.id, exp=now + settings.VERIFY_TOKEN_LIFETIME, iat=now
    ).model_dump(mode="json")
    del payload["type"]
    token = create_token(payload, settings.SECRET_KEY, settings.JWT_ALGORITHM)
    with pytest.raises(LinkTokenError):
        revert_service.revert_email_change(token)
