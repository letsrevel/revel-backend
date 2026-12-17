"""This module contains the controllers for the authentication app."""

import typing as t

import structlog
from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils.translation import gettext_lazy as _
from ninja import Path, Query
from ninja.errors import HttpError
from ninja_extra import route
from ninja_jwt.controller import TokenObtainPairController
from ninja_jwt.schema import (
    TokenObtainPairInputSchema,
    TokenObtainPairOutputSchema,
    TokenRefreshInputSchema,
    TokenRefreshOutputSchema,
)

from accounts import schema
from accounts.exceptions import OIDCLoginError
from accounts.service import auth as auth_service
from accounts.service import impersonation as impersonation_service
from accounts.service import oidc as oidc_service
from accounts.service import tenant_session, token_refresh
from common.api_controller import api_controller
from common.throttling import AuthThrottle
from events.service import tenant_service
from events.service.tenant_service import tenant_host_from_origin
from revel.oidc_config import KEY_PATTERN

from ..models import RevelUser

logger = structlog.get_logger(__name__)

ProviderKey = t.Annotated[str, Path(..., pattern=KEY_PATTERN)]


@api_controller("/auth", tags=["Auth"], throttle=AuthThrottle())
class AuthController(TokenObtainPairController):
    @route.post(
        "/token/pair",
        response={200: TokenObtainPairOutputSchema | schema.TempToken, 403: schema.LoginErrorSchema},
        url_name="token_obtain_pair",
    )
    def obtain_token(  # type: ignore[override]  # adds ``request``; ninja_jwt's untyped supertype has none
        self, request: HttpRequest, user_token: TokenObtainPairInputSchema
    ) -> TokenObtainPairOutputSchema | schema.TempToken:
        """Authenticate with email and password to obtain JWT access/refresh tokens.

        For users without 2FA: Returns standard JWT token pair for immediate access.
        For users with TOTP enabled: Returns a temporary token that must be exchanged for
        a full token pair via POST /auth/token/pair/otp along with the TOTP code.
        Users may also sign in through a configured OpenID Connect provider via GET /auth/oidc/{provider}/start.
        Returns 403 with code `email_not_verified` when the password is correct but the account's email
        has not been verified yet; the client should offer to resend the verification link.
        """
        user: RevelUser = t.cast(RevelUser, user_token._user)
        auth_service.require_verified_email(user)
        if user and user.totp_active:
            token = auth_service.get_temporary_otp_jwt(user)
            return schema.TempToken(token=token)
        pair = t.cast(TokenObtainPairOutputSchema, user_token.to_response_schema())  # type: ignore[no-untyped-call]
        # A login through a custom domain (the frontend sets ``Origin`` to it) binds the session to that domain.
        if tenant_host := tenant_host_from_origin(request.headers.get("origin")):
            tenant_session.restamp_pair_for_tenant(pair, tenant_host)
        return pair

    @route.post(
        "/token/pair/otp",
        response={200: TokenObtainPairOutputSchema, 403: schema.LoginErrorSchema, 429: schema.LoginRateLimitSchema},
        url_name="token_obtain_pair_otp",
    )
    def obtain_token_with_otp(
        self, request: HttpRequest, payload: schema.TempTokenWithTOTP
    ) -> TokenObtainPairOutputSchema:
        """Complete 2FA authentication by exchanging temporary token and TOTP code for JWT tokens.

        Call this after POST /auth/token/pair returns a temporary token for a 2FA-enabled user.
        Validates the TOTP code from the user's authenticator app and returns a standard JWT token
        pair on success. Returns 401 if the TOTP code is invalid, 403 with code `email_not_verified`
        when the account's email has not been verified, and 429 with code `totp_locked` (plus a
        `Retry-After` header, in seconds) once the account has had too many wrong codes in a row;
        while locked even a correct code is refused.
        """
        # A temp token from a tenant OIDC sign-in binds to its own host whatever ``Origin`` says.
        bound = auth_service.otp_tenant_binding(payload.token)
        user, verified = auth_service.verify_otp_jwt(payload.token, payload.otp)
        if not verified:
            raise HttpError(401, str(_("Invalid OTP.")))
        auth_service.require_verified_email(user)
        if bound is not None:
            auth_service.refuse_staff_on_tenant(user)
            return auth_service.get_token_pair_for_user(
                user, tenant_host=bound.host, tenant_session_iat=bound.session_iat
            )
        return auth_service.get_token_pair_for_user(
            user, tenant_host=tenant_host_from_origin(request.headers.get("origin"))
        )

    @route.post(
        "/refresh",
        response=TokenRefreshOutputSchema,
        url_name="token_refresh",
        operation_id="token_refresh",
    )
    def refresh_token(self, refresh_token: TokenRefreshInputSchema) -> t.Any:  # noqa: D102 - keeps ninja_jwt's OpenAPI entry
        # Same route as ninja_jwt's, but rotation lives in the service: it records the rotated token against
        # the user, allows a short single-use reuse grace, and refuses (and blacklists) a token bound to a dead
        # tenant host. No docstring on purpose: it would become the OpenAPI description, which must stay
        # identical to ninja_jwt's.
        return token_refresh.rotate(refresh_token.refresh)

    @route.post("/logout", response={204: None}, url_name="token_logout", operation_id="token_logout")
    def logout(self, payload: schema.LogoutSchema) -> tuple[int, None]:
        """Log out: revoke the refresh token and every token rotated from the same login.

        Other sessions are untouched. 401 if the token is invalid or expired.
        """
        token_refresh.logout(payload.refresh)
        return 204, None

    @route.get("/oidc/{provider}/start", include_in_schema=False, url_name="oidc_start", response=None)
    def oidc_start(
        self,
        provider: ProviderKey,
        return_url: t.Annotated[str | None, Query(max_length=2048)] = None,
        return_host: t.Annotated[str | None, Query(max_length=254)] = None,
        # No max_length: the exact-format check in ``begin_login`` is the only gate, so any bad value redirects.
        binding_hash: t.Annotated[str | None, Query()] = None,
    ) -> HttpResponseRedirect:
        """Begin an OpenID Connect login: redirect the browser to the provider.

        Not part of the OpenAPI schema — the frontend links here, it does not call it. A
        provider failure raises ``OIDCLoginError``, which the accounts exception handler turns
        into a login-page redirect (the browser is mid-navigation, so JSON would be a dead end).

        ``return_host`` is set when the sign-in starts on a custom domain. It must be an active tenant
        host, else the browser lands on the platform login page (no fallback to a platform session).

        ``binding_hash`` is the SHA-256 hex of a secret the frontend keeps in its own cookie. The hand-off
        token carries it, and ``/auth/oidc/exchange`` then requires the secret itself.
        """
        config = oidc_service.get_provider(provider)
        tenant_host: str | None = None
        if return_host is not None:
            tenant_host = tenant_service.active_tenant_host(return_host)
            if tenant_host is None:
                logger.warning("oidc_start_inactive_tenant_host")
                raise OIDCLoginError("state")
        start = oidc_service.begin_login(config, return_url, tenant_host=tenant_host, binding_hash=binding_hash)
        response = HttpResponseRedirect(start.url)
        response.set_cookie(
            oidc_service.OIDC_STATE_COOKIE,
            start.state,
            max_age=oidc_service.STATE_TTL_SECONDS,
            httponly=True,
            secure=not settings.DEBUG,
            samesite="Lax",
            path=oidc_service.OIDC_STATE_COOKIE_PATH,
        )
        if tenant_host is not None:
            # Lets a failure later in the flow return the browser to the login page of this host.
            response.set_cookie(
                oidc_service.OIDC_RETURN_HOST_COOKIE,
                tenant_host,
                max_age=oidc_service.STATE_TTL_SECONDS,
                httponly=True,
                secure=not settings.DEBUG,
                samesite="Lax",
                path=oidc_service.OIDC_STATE_COOKIE_PATH,
            )
        else:
            # A platform sign-in must not inherit the host of an earlier, abandoned custom-domain sign-in.
            response.delete_cookie(oidc_service.OIDC_RETURN_HOST_COOKIE, path=oidc_service.OIDC_STATE_COOKIE_PATH)
        return response

    @route.get("/oidc/{provider}/callback", include_in_schema=False, url_name="oidc_callback", response=None)
    def oidc_callback(
        self,
        request: HttpRequest,
        provider: ProviderKey,
        code: t.Annotated[str | None, Query(max_length=2048)] = None,
        state: t.Annotated[str | None, Query(max_length=256)] = None,
        error: t.Annotated[str | None, Query(max_length=128)] = None,
    ) -> HttpResponseRedirect:
        """Provider redirect target. Answers with a redirect to the frontend.

        Every failure raises ``OIDCLoginError``; see ``oidc_start`` for why that becomes a
        redirect rather than JSON.
        """
        config = oidc_service.get_provider(provider)
        if error:
            logger.info("oidc_login_denied", provider=provider, error=error)
            raise OIDCLoginError("denied")
        if not code or not state:
            raise OIDCLoginError("state")
        if not oidc_service.state_matches_cookie(request.COOKIES.get(oidc_service.OIDC_STATE_COOKIE), state):
            logger.warning("oidc_state_cookie_mismatch", provider=provider)
            raise OIDCLoginError("state")
        result = oidc_service.complete_login(config, code, state)
        base = oidc_service.frontend_base_url()
        if isinstance(result, oidc_service.TenantLoginPending):
            # A custom-domain sign-in is confirmed on the platform first (the cookie binds it to this browser).
            response = HttpResponseRedirect(f"{base}/auth/oidc/confirm?token={result.token}")
            response.set_cookie(
                oidc_service.OIDC_CONFIRM_COOKIE,
                result.binding_secret,
                max_age=oidc_service.OIDC_CONFIRM_COOKIE_MAX_AGE,
                httponly=True,
                secure=not settings.DEBUG,
                samesite="Lax",
                path=oidc_service.OIDC_STATE_COOKIE_PATH,
            )
        else:
            response = HttpResponseRedirect(f"{base}/auth/callback?token={result}")
        response.delete_cookie(oidc_service.OIDC_STATE_COOKIE, path=oidc_service.OIDC_STATE_COOKIE_PATH)
        response.delete_cookie(oidc_service.OIDC_RETURN_HOST_COOKIE, path=oidc_service.OIDC_STATE_COOKIE_PATH)
        # The URL carries a one-time token: keep it out of Referer headers and caches.
        response["Referrer-Policy"] = "no-referrer"
        response["Cache-Control"] = "no-store"
        return response

    @route.post(
        "/oidc/confirm/describe",
        response=schema.OIDCConfirmDescriptionSchema,
        url_name="oidc_confirm_describe",
    )
    def oidc_confirm_describe(
        self, request: HttpRequest, payload: schema.OIDCConfirmRequestSchema
    ) -> schema.OIDCConfirmDescriptionSchema:
        """Describe a pending sign-in on a custom domain, for the platform confirm page.

        Does not consume the token. Only the platform frontend, in the browser that finished the
        provider callback, may call it. Returns 401 on any failure.
        """
        return oidc_service.describe_pending_login(
            payload.token, request.COOKIES.get(oidc_service.OIDC_CONFIRM_COOKIE), request.headers.get("origin")
        )

    @route.post("/oidc/confirm", response=schema.OIDCConfirmResponseSchema, url_name="oidc_confirm")
    def oidc_confirm(
        self, request: HttpRequest, response: HttpResponse, payload: schema.OIDCConfirmRequestSchema
    ) -> schema.OIDCConfirmResponseSchema:
        """Let the custom domain sign the user in: consume the pending token, return where to send the browser.

        Single use. Same caller rules as `/auth/oidc/confirm/describe`. The returned URL carries a
        one-time token valid for ~60 seconds; the custom domain redeems it at `/auth/oidc/exchange`.
        Returns 401 on any failure.
        """
        redirect_url = oidc_service.confirm_pending_login(
            payload.token, request.COOKIES.get(oidc_service.OIDC_CONFIRM_COOKIE), request.headers.get("origin")
        )
        response.delete_cookie(oidc_service.OIDC_CONFIRM_COOKIE, path=oidc_service.OIDC_STATE_COOKIE_PATH)
        return schema.OIDCConfirmResponseSchema(redirect_url=redirect_url)

    @route.post(
        "/oidc/exchange",
        response=schema.OIDCExchangeResponseSchema | schema.OIDCOTPChallengeSchema,
        url_name="oidc_exchange",
    )
    def oidc_exchange(
        self, payload: schema.OIDCExchangeRequestSchema
    ) -> schema.OIDCExchangeResponseSchema | schema.OIDCOTPChallengeSchema:
        """Exchange the one-time login token from the OIDC callback for JWT tokens.

        Single use, valid for ~60 seconds. Returns 401 if the token is invalid, expired,
        or already redeemed. A token from a sign-in that started on a custom domain binds the session to
        that domain (the `Origin` header is ignored) and is refused for staff accounts.
        The token is bound to the browser that started the sign-in: send the secret as `binding` (its SHA-256 was
        the `binding_hash` of `/auth/oidc/{provider}/start`). A missing or wrong `binding` gives 401 and consumes
        the token. Always call this route, with `binding` null when there is no secret.
        If the account has 2FA enabled, the answer has `type == "otp"` and
        carries a temporary `token` instead of access/refresh tokens: finish with
        POST /auth/token/pair/otp (`token` + TOTP code), then go to `return_url`. One wrong code
        burns the temporary token, so the client restarts the OIDC sign-in.
        """
        result, return_url = oidc_service.redeem_login_token(payload.token, payload.binding)
        if isinstance(result, str):
            return schema.OIDCOTPChallengeSchema(token=result, return_url=return_url)
        return schema.OIDCExchangeResponseSchema(
            username=result.username,  # type: ignore[attr-defined]
            access=result.access,
            refresh=result.refresh,
            return_url=return_url,
        )

    @route.post("/impersonate", response=schema.ImpersonationTokenResponseSchema, url_name="impersonate")
    def redeem_impersonation_token(
        self, payload: schema.ImpersonationTokenRequestSchema
    ) -> schema.ImpersonationTokenResponseSchema:
        """Exchange an impersonation request token for an access token.

        This endpoint is called by the frontend after being redirected from the admin panel
        with an impersonation request token. No authentication is required since the token
        itself serves as authentication.

        The returned access token is valid for 15 minutes and includes claims identifying
        this as an impersonated session. No refresh token is issued - the admin must
        initiate a new impersonation session if needed.

        Returns 401 if the token is invalid, expired, or already used.
        Returns 403 if impersonation is no longer allowed (e.g., target became staff).
        """
        result = impersonation_service.redeem_impersonation_token(payload.token)
        return schema.ImpersonationTokenResponseSchema(
            access_token=result.access_token,
            expires_in=result.expires_in,
            user=schema.ImpersonatedUserSchema(
                id=result.user.id,
                email=result.user.email,
                display_name=result.user.display_name,
                first_name=result.user.first_name,
                last_name=result.user.last_name,
            ),
            impersonated_by=result.admin_email,
        )
