"""Refresh-token rotation with a short reuse grace, and lineage logout.

Every refresh token belongs to a *lineage* (one login). The lineage id is the ``sid`` claim, or the
token's own ``jti`` for the token a login minted (which has no ``sid``). Rotation and grace stamp
``sid`` on everything they issue and record each new token as an ``OutstandingToken`` owned by the
user, so ``accounts.jwt.blacklist_user_tokens`` and ``logout`` can find every live session.

Concurrency: rotation, grace, logout and ``blacklist_user_tokens`` all take the user-row lock, so a
logout can never miss a token minted at the same moment.
"""

import typing as t

import jwt
import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja_jwt.exceptions import InvalidToken, TokenError
from ninja_jwt.schema import TokenRefreshOutputSchema
from ninja_jwt.settings import api_settings
from ninja_jwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from ninja_jwt.tokens import RefreshToken
from ninja_jwt.utils import datetime_from_epoch

from accounts.models import RevelUser
from accounts.service import auth as auth_service
from accounts.service import global_ban_service, tenant_session

logger = structlog.get_logger(__name__)

SID_CLAIM = "sid"
_JTI = t.cast(str, api_settings.JTI_CLAIM)
_USER_ID = api_settings.USER_ID_CLAIM


class _RefreshIgnoringBlacklist(RefreshToken):
    """A refresh token that is fully verified (signature, exp, aud, type) except for the blacklist."""

    def check_blacklist(self) -> None:
        """Skip the blacklist check; callers decide what a blacklisted token means."""


def _verify(raw: str) -> _RefreshIgnoringBlacklist:
    try:
        return _RefreshIgnoringBlacklist(raw)
    except TokenError as exc:
        raise InvalidToken(str(exc)) from exc


def _verify_for_rotation(raw: str) -> _RefreshIgnoringBlacklist:
    """Like ``_verify``, but log why a refused token was refused (``expired`` or ``invalid``).

    The reason comes from the exception chain (the signature was checked), never from unverified claims.
    """
    try:
        return _verify(raw)
    except InvalidToken as exc:
        # The chain is InvalidToken -> TokenError -> TokenBackendError -> jwt error.
        cause: BaseException | None = exc
        expired = False
        while cause is not None and not expired:
            expired = isinstance(cause, jwt.ExpiredSignatureError)
            cause = cause.__cause__
        _log_rejected("expired" if expired else "invalid")
        raise


def _log_rejected(reason: str, **fields: t.Any) -> None:
    """Emit the one ``token_refresh_rejected`` line. Fields never include token values or the jti."""
    logger.warning("token_refresh_rejected", reason=reason, **fields)


def _age_s(token: RefreshToken) -> int | None:
    iat = token.payload.get("iat")
    return int(timezone.now().timestamp() - iat) if isinstance(iat, int | float) else None


def _lock_user(user_id: t.Any) -> RevelUser | None:
    # NO KEY UPDATE still excludes other lockers of the same mode (each other), but unlike FOR UPDATE it does
    # not block inserts of rows holding a foreign key to the user.
    return RevelUser.objects.select_for_update(no_key=True).filter(pk=user_id).first()


def _lineage_id(payload: t.Mapping[str, t.Any]) -> str:
    return str(payload.get(SID_CLAIM) or payload[_JTI])


def _blacklist(token: RefreshToken) -> bool:
    """Blacklist ``token``, returning whether this call created the blacklist row."""
    outstanding, _created = OutstandingToken.objects.get_or_create(
        jti=token[_JTI],
        defaults={"token": str(token), "expires_at": datetime_from_epoch(token["exp"])},
    )
    return BlacklistedToken.objects.get_or_create(token=outstanding)[1]


def _lineage_live_jtis(user: RevelUser, sid: str) -> list[str]:
    """Return the jtis of the user's unexpired, non-blacklisted refresh tokens in lineage ``sid``."""
    rows = OutstandingToken.objects.filter(user=user, expires_at__gt=timezone.now()).exclude(
        blacklistedtoken__isnull=False
    )
    jtis: list[str] = []
    for row in rows:
        try:
            # Our own DB rows, not input: the signature was verified when they were issued.
            payload = jwt.decode(row.token, options={"verify_signature": False})
        except jwt.PyJWTError:
            continue
        if _lineage_id(payload) == sid:
            jtis.append(row.jti)
    return jtis


def _issue(source: RefreshToken, user: RevelUser | None, sid: str) -> TokenRefreshOutputSchema:
    """Mint the successor of ``source`` in lineage ``sid`` and record it as outstanding."""
    source[SID_CLAIM] = sid
    source.set_jti()
    source.set_exp()
    source.set_iat()
    OutstandingToken.objects.create(
        user=user,
        jti=source[_JTI],
        token=str(source),
        created_at=source.current_time,
        expires_at=datetime_from_epoch(source["exp"]),
    )
    # An instance, not a dict: ninja re-validates the response, and the output schema's
    # before-validator would rotate a dict a second time.
    return TokenRefreshOutputSchema.model_construct(refresh=str(source), access=str(source.access_token))


def _grace_allows(user: RevelUser, jti: str, sid: str) -> tuple[bool, str | None]:
    """Whether a reused (already rotated) token may be exchanged once more, and why not. No side effects on denial.

    Only rotation writes the ``refresh_rotated`` marker, so a token blacklisted any other way never
    qualifies; a lineage with no live token left (logout, password reset, ban) never qualifies either.
    A cache failure fails strict: the reuse is rejected, never a 500.
    """
    grace: int = settings.REFRESH_TOKEN_REUSE_GRACE_SECONDS
    if grace <= 0:
        return False, "grace_disabled"
    if not user.is_active:
        return False, "user_inactive"
    try:
        rotated = cache.get(f"refresh_rotated:{jti}")
    except Exception:
        logger.warning("refresh_grace_cache_unavailable", user_id=str(user.id), jti=jti, exc_info=True)
        return False, "cache_error"
    if not rotated:
        return False, "no_rotation_marker"
    if not _lineage_live_jtis(user, sid):
        return False, "lineage_dead"
    try:
        if cache.add(f"refresh_grace_used:{jti}", 1, timeout=grace):
            return True, None
        return False, "grace_used"
    except Exception:
        logger.warning("refresh_grace_cache_unavailable", user_id=str(user.id), jti=jti, exc_info=True)
        return False, "cache_error"


def _log_reused(token: RefreshToken, user: RevelUser | None, sid: str, grace_reason: str | None) -> None:
    """Log a refused reuse with the fields that tell a lost rotation (live tokens left) from a revocation (none)."""
    blacklisted = BlacklistedToken.objects.filter(token__jti=token[_JTI]).first()
    _log_rejected(
        "reused",
        grace_reason=grace_reason,
        blacklisted_age_s=int((timezone.now() - blacklisted.blacklisted_at).total_seconds()) if blacklisted else None,
        lineage_live_tokens=len(_lineage_live_jtis(user, sid)) if user is not None else 0,
        user_id=str(token[_USER_ID]),
        sid=sid,
        token_age_s=_age_s(token),
    )


def _rotate_locked(token: _RefreshIgnoringBlacklist, user: RevelUser | None) -> TokenRefreshOutputSchema:
    jti = token[_JTI]
    sid = _lineage_id(token.payload)
    rejection = InvalidToken(str(_("Token is blacklisted")))

    blacklisted = BlacklistedToken.objects.filter(token__jti=jti).first()
    if blacklisted is not None:
        allowed, grace_reason = (False, "no_rotation_marker") if user is None else _grace_allows(user, jti, sid)
        if not allowed or user is None:
            _log_reused(token, user, sid, grace_reason)
            raise rejection
        logger.info("refresh_token_reuse_grace_used", user_id=str(user.id), jti=jti)
        return _issue(token, user, sid)

    if not _blacklist(token):
        # Lost a race with a concurrent rotation of the same token: the other request won.
        _log_reused(token, user, sid, "lost_race")
        raise rejection
    grace: int = settings.REFRESH_TOKEN_REUSE_GRACE_SECONDS
    if grace > 0:
        try:
            cache.set(f"refresh_rotated:{jti}", 1, timeout=grace)
        except Exception:
            logger.warning("refresh_rotation_marker_failed", user_id=str(token[_USER_ID]), jti=jti, exc_info=True)
    return _issue(token, user, sid)


def rotate(raw_refresh: str) -> TokenRefreshOutputSchema:
    """Exchange a refresh token for a new pair, honouring the single-use reuse grace.

    Raises:
        InvalidToken: The token is invalid, expired, revoked, reused outside the grace, bound to a dead
            tenant host, or owned by a banned account or a non-guest account whose email is not
            verified (401).
    """
    token = _verify_for_rotation(raw_refresh)
    with transaction.atomic():
        user = _lock_user(token[_USER_ID])
        # Checked after the lock wait, right before issuing, so a domain removed while this request queued
        # behind another refresh is seen (the lock wait is the only non-trivial gap).
        # A missing user, a dead tenant host, an unverified account and a banned account (which hold no
        # session; login refuses them too) are all refused and the token is burned.
        session_allowed = (
            user is not None and auth_service.is_session_allowed(user) and not global_ban_service.is_user_banned(user)
        )
        tenant_valid = session_allowed and tenant_session.is_tenant_session_valid(
            token.payload, check_reactivation=True
        )
        if tenant_valid:
            return _rotate_locked(token, user)
        _log_rejected(
            "user_missing" if user is None else "session_not_allowed" if not session_allowed else "tenant_invalid",
            user_id=str(token[_USER_ID]),
            sid=_lineage_id(token.payload),
            token_age_s=_age_s(token),
        )
        # Refused session (dead tenant host or unverified account): blacklist without raising inside the block,
        # so the write is kept. Under ATOMIC_REQUESTS this is a savepoint; ninja turns InvalidToken into a 401
        # response and the request transaction still commits.
        _blacklist(token)
    raise InvalidToken


def logout(raw_refresh: str) -> None:
    """Revoke the presented refresh token and every live token of its lineage (other logins untouched).

    A stale, already-rotated token still logs its lineage out.

    Raises:
        InvalidToken: The token is invalid, expired or forged (401).
    """
    token = _verify(raw_refresh)
    with transaction.atomic():
        user = _lock_user(token[_USER_ID])
        sid = _lineage_id(token.payload)
        _blacklist(token)
        jtis = _lineage_live_jtis(user, sid) if user is not None else []
        for outstanding in OutstandingToken.objects.filter(jti__in=jtis):
            BlacklistedToken.objects.get_or_create(token=outstanding)
        logger.info("refresh_lineage_logged_out", user_id=str(token[_USER_ID]), count=len(jtis) + 1)
