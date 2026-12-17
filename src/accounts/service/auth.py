"""Authentication service layer."""

import typing as t
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

import structlog
from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from ninja_extra.exceptions import AuthenticationFailed
from ninja_jwt import exceptions as ninja_jwt_exceptions
from ninja_jwt.schema import TokenObtainPairInputSchema, TokenObtainPairOutputSchema
from ninja_jwt.tokens import RefreshToken

from accounts import schema
from accounts.exceptions import EmailNotVerifiedError
from accounts.jwt import TOTPJWTPayload, consume_one_shot_token, create_token, validate_otp_jwt
from accounts.models import RevelUser
from accounts.service import totp as totp_service
from accounts.service.tenant_session import (
    TENANT_HOST_CLAIM,
    TENANT_SESSION_IAT_CLAIM,
    is_tenant_session_valid,
    tenant_claims,
)
from common.keys import signing_key

logger = structlog.get_logger(__name__)


def get_temporary_otp_jwt(
    user: RevelUser, *, tenant_host: str | None = None, tenant_session_iat: int | None = None
) -> str:
    """Get a temporary JWT.

    This will need to be used by a user in combination with their OTP code to obtain a valid JWT.

    Args:
        user: The user who passed the first factor.
        tenant_host: Set for an OIDC sign-in started on a custom domain: the token then has the new type
            ``totp-access-tenant`` and carries the host and ``tenant_session_iat``, so the 2FA step binds the
            session to that host whatever ``Origin`` says. Both or neither.
        tenant_session_iat: Unix time (int) the tenant session starts.
    """
    logger.info("otp_jwt_generated", user_id=str(user.id))
    tenant_fields: dict[str, t.Any] = {}
    if tenant_host is not None and tenant_session_iat is not None:
        tenant_fields = {
            "type": "totp-access-tenant",
            "tenant_host": tenant_host,
            "tenant_session_iat": tenant_session_iat,
        }
    payload = TOTPJWTPayload(
        sub=str(user.id),
        aud=settings.JWT_AUDIENCE,
        email=user.email,
        user_id=user.id,
        iat=datetime.now(),
        exp=datetime.now() + timedelta(minutes=5),
        jti=uuid4().hex,
        **tenant_fields,
    )
    return create_token(payload.model_dump(mode="json", exclude_none=True), signing_key(), settings.JWT_ALGORITHM)


def token_pair_or_otp_challenge(user: RevelUser) -> TokenObtainPairOutputSchema | schema.TempToken:
    """Issue a token pair, or the OTP challenge when the account has 2FA.

    For sign-ins that do not check a password (mailbox links): the holder still has to pass the
    second factor via ``POST /auth/token/pair/otp``.
    """
    if user.totp_active:
        return schema.TempToken(token=get_temporary_otp_jwt(user))
    return get_token_pair_for_user(user)


def verify_otp_jwt(token: str, otp: str) -> tuple[RevelUser, bool]:
    """Verify the OTP JWT token and the TOTP code.

    Raises:
        TOTPLockedError: Too many wrong codes for this account (see ``accounts.service.totp``).
    """
    user, issued_at = _burn_temporary_token(token)
    # Outside the atomic block, so the burn stays. Same whole-second comparison as ``common.auth_base``.
    if user.credentials_changed_at and int(issued_at.timestamp()) < int(user.credentials_changed_at.timestamp()):
        raise HttpError(401, str(_("Invalid token.")))
    is_valid = totp_service.verify_totp(user, otp, reason="login")
    logging_method, result = (
        (logger.info, "otp_verification_success") if is_valid else (logger.warning, "otp_verification_failure")
    )
    logging_method(result, user_id=str(user.id), email=user.email)
    return user, is_valid


# The atomic block must end *before* the TOTP check: raising ``TOTPLockedError`` out of it would roll
# back its savepoint (under ``ATOMIC_REQUESTS`` the 429 response itself still commits), un-burning the
# temp token and discarding the ``on_commit`` lock email registered by ``verify_totp``.
@transaction.atomic
def _burn_temporary_token(token: str) -> tuple[RevelUser, datetime]:
    """Validate the temporary token, blacklist it (single use) and return its user and issue time."""
    validated_token = validate_otp_jwt(token)  # accepts ``totp-access`` and ``totp-access-tenant`` only
    consume_one_shot_token(token)
    return get_object_or_404(RevelUser, id=validated_token.user_id), validated_token.iat


@dataclass(frozen=True)
class OTPTenantBinding:
    """The tenant host (and session start) a temporary OTP token binds the session to."""

    host: str
    session_iat: int


def otp_tenant_binding(token: str) -> OTPTenantBinding | None:
    """Return the tenant binding of a temporary OTP token, ``None`` for a platform one.

    Does not consume the token. An unreadable token gives ``None`` too: ``verify_otp_jwt`` refuses it
    right after, so that never downgrades a tenant sign-in to a platform session.

    Raises:
        HttpError: 401 when the token is bound to a host that is no longer active (or was re-verified
            since the sign-in began). Nothing else about the token is revealed.
    """
    try:
        payload = validate_otp_jwt(token)
    except AuthenticationFailed:
        return None
    if payload.tenant_host is None or payload.tenant_session_iat is None:
        return None
    claims = {TENANT_HOST_CLAIM: payload.tenant_host, TENANT_SESSION_IAT_CLAIM: payload.tenant_session_iat}
    if not is_tenant_session_valid(claims, check_reactivation=True):
        logger.info("otp_tenant_host_dead", user_id=str(payload.user_id), tenant_host=payload.tenant_host)
        raise HttpError(401, str(_("Invalid token.")))
    return OTPTenantBinding(host=payload.tenant_host, session_iat=payload.tenant_session_iat)


def refuse_staff_on_tenant(user: RevelUser) -> None:
    """Staff and superusers never hold a tenant-bound session started by SSO.

    Raises:
        HttpError: 401 for a staff or superuser account.
    """
    if user.is_staff or user.is_superuser:
        logger.warning("tenant_sso_staff_refused", user_id=str(user.id))
        raise HttpError(401, str(_("Invalid token.")))


def is_session_allowed(user: RevelUser) -> bool:
    """Whether the account may hold a session: guests always, everyone else only with a verified email."""
    return user.guest or user.email_verified


def refuse_banned_login(user: RevelUser) -> None:
    """Refuse a login for an account under a global ban, with the refusal an inactive account gets.

    Call it once the password has checked out, before the email and 2FA steps.

    Raises:
        AuthenticationFailed: The account is banned (401, same body as an inactive account).
    """
    from accounts.service.global_ban_service import is_user_banned  # lazy: it imports accounts.jwt

    if is_user_banned(user):
        raise ninja_jwt_exceptions.AuthenticationFailed(
            TokenObtainPairInputSchema._default_error_messages["no_active_account"]
        )


def require_verified_email(user: RevelUser) -> None:
    """Refuse a login for a non-guest account whose email nobody has verified.

    Call it once the password has checked out and before any 2FA step (``/auth/token/pair`` calls it
    ahead of the TOTP branch), so the refusal never tells a caller anything about an account they could
    not already prove the password for.

    Raises:
        EmailNotVerifiedError: The account's email is not verified (403, code ``email_not_verified``).
    """
    if not is_session_allowed(user):
        logger.info("login_refused_email_not_verified", user_id=str(user.id))
        raise EmailNotVerifiedError(str(_("Please verify your email address before signing in.")))


def get_token_pair_for_user(
    user: RevelUser, *, tenant_host: str | None = None, tenant_session_iat: int | None = None
) -> TokenObtainPairOutputSchema:
    """Get a token pair for the user.

    Args:
        user: The user to issue tokens for.
        tenant_host: The active tenant host the login happened on, if any. Binds the session to it
            (see ``accounts.service.tenant_session``). The interactive login paths pass it, and so does the
            OIDC exchange of a tenant sign-in (the host then comes from the signed hand-off token, never
            from ``Origin``). Impersonation stays platform-only.
        tenant_session_iat: Unix time (int) the tenant session dates from. Defaults to now. The OIDC exchange
            passes the confirm time recorded in the hand-off token.
    """
    user.last_login = timezone.now()
    user.save(update_fields=["last_login"])

    logger.info("token_pair_generated", user_id=str(user.id))
    token = RefreshToken.for_user(user)
    token.payload.update(schema.RevelUserSchema.from_orm(user).model_dump(mode="json"))
    token.payload.update(
        {
            "sub": str(user.id),
            "groups": list(user.groups.values_list("name", flat=True)),
            "is_staff": user.is_staff,
            "is_superuser": user.is_superuser,
        }
    )
    if tenant_host:
        token.payload.update(tenant_claims(tenant_host, tenant_session_iat))
    return TokenObtainPairOutputSchema(
        username=user.username,
        access=str(token.access_token),  # type: ignore[attr-defined]
        refresh=str(token),
    )
