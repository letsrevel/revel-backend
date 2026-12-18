"""Accounts exception handlers.

Registered on the global ``NinjaExtraAPI`` from
:meth:`accounts.apps.AccountsConfig.ready`. Each entry maps an accounts-specific
exception to its HTTP status code, keeping controllers free of try/except
boilerplate.

Ninja Extra dispatches exceptions by MRO — most specific handler wins — so these
app-specific handlers take precedence over the generic global handlers defined in
:mod:`api.api`. The reusable handler factories and the registration loop live in
:mod:`common.exception_handlers`.
"""

import typing as t

import structlog
from django.http import HttpRequest, HttpResponseRedirect
from django.utils.translation import gettext as _
from ninja.responses import Response

from accounts.exceptions import (
    EmailChangeError,
    EmailNotVerifiedError,
    LinkTokenError,
    OIDCLoginError,
    PasswordLockedError,
    ReferralAlreadyActiveError,
    ReferralApplicationConflictError,
    ReferralApplicationError,
    ReferralApplicationsDisabledError,
    ReferralForfeitureConfirmationRequiredError,
    TOTPLockedError,
    TurnstileFailedError,
)
from accounts.service import oidc as oidc_service
from common.exception_handlers import ExceptionHandler, make_simple_handler, register_handlers

logger = structlog.get_logger(__name__)

#: Machine-readable discriminator the frontend keys its consequence screen off.
REFERRAL_FORFEITURE_CODE = "referral_forfeiture_confirmation_required"


def handle_referral_forfeiture_confirmation_required(
    request: HttpRequest, exc: Exception | t.Type[Exception]
) -> Response:
    """Render the referral-forfeiture consequences as a structured 409.

    The deletion token is deliberately *not* burned on this path (the guard runs
    before ``blacklist_token``), so the user can re-submit the same token with
    ``force=true`` once they have seen what they would lose.
    """
    summary = t.cast(ReferralForfeitureConfirmationRequiredError, exc).summary
    detail = _(
        "Deleting your account will permanently forfeit %(count)s unpaid referral "
        "payout(s) totalling %(total)s %(currency)s, of which %(failed)s %(currency)s "
        "comes from failed transfers. Contact support before deleting if you want "
        "these paid out, or re-submit with force=true to delete anyway."
    ) % {
        "count": summary.unpaid_count,
        "total": summary.unpaid_total,
        "failed": summary.failed_total,
        "currency": summary.currency,
    }
    return Response(
        status=409,
        data={
            "detail": detail,
            "code": REFERRAL_FORFEITURE_CODE,
            "unpaid_count": summary.unpaid_count,
            "unpaid_total": str(summary.unpaid_total),
            "failed_total": str(summary.failed_total),
            "currency": summary.currency,
        },
    )


def handle_oidc_login_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> HttpResponseRedirect:
    """Send the browser to the frontend login page with ``?error=oidc_<code>``.

    The OIDC start/callback routes are browser navigations, so a failure must land on the
    login page rather than as a JSON body. Also clears the cookies set by ``/start``.

    The login page is the one of the host the sign-in started from, when that host is still an active
    tenant domain: ``return_host`` on ``/start``, else the ``oidc_return_host`` cookie when the callback's
    ``state`` is the one in the state cookie. Anything else gets the platform login page.
    """
    code = t.cast(OIDCLoginError, exc).code
    logger.warning("oidc_login_failed", path=request.path, code=code)
    match = request.resolver_match
    candidate: str | None = None
    if match is not None and match.url_name == "oidc_start":
        candidate = request.GET.get("return_host")
    elif oidc_service.state_matches_cookie(
        request.COOKIES.get(oidc_service.OIDC_STATE_COOKIE), request.GET.get("state", "")
    ):
        # The cookie belongs to the latest start: use it only for the callback of that same attempt.
        candidate = request.COOKIES.get(oidc_service.OIDC_RETURN_HOST_COOKIE)
    response = HttpResponseRedirect(oidc_service.login_error_url(code, candidate))
    response.delete_cookie(oidc_service.OIDC_STATE_COOKIE, path=oidc_service.OIDC_STATE_COOKIE_PATH)
    response.delete_cookie(oidc_service.OIDC_RETURN_HOST_COOKIE, path=oidc_service.OIDC_STATE_COOKIE_PATH)
    return response


def handle_link_token_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a :class:`LinkTokenError` as ``{"detail": <message>, "code": <code>}`` (400)."""
    error = t.cast(LinkTokenError, exc)
    return Response(status=400, data={"detail": str(error), "code": error.code.value})


def handle_email_change_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render an :class:`EmailChangeError` as ``{"detail": <message>, "code": <code>}`` (400)."""
    error = t.cast(EmailChangeError, exc)
    return Response(status=400, data={"detail": str(error), "code": error.code.value})


def handle_email_not_verified(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render an :class:`EmailNotVerifiedError` as ``{"detail": <message>, "code": "email_not_verified"}`` (403)."""
    error = t.cast(EmailNotVerifiedError, exc)
    return Response(status=403, data={"detail": str(error), "code": error.code.value})


def handle_totp_locked(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a :class:`TOTPLockedError` as a 429 ``{"detail", "code": "totp_locked"}`` with ``Retry-After``."""
    error = t.cast(TOTPLockedError, exc)
    response = Response(
        status=429,
        data={
            "detail": _(
                "Too many incorrect two-factor codes. For your security, verification is paused. "
                "Please try again later."
            ),
            "code": error.code.value,
        },
    )
    response["Retry-After"] = str(error.retry_after)
    return response


def handle_password_locked(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a :class:`PasswordLockedError` as a 429 ``{"detail", "code": "password_locked"}`` with ``Retry-After``."""
    error = t.cast(PasswordLockedError, exc)
    response = Response(
        status=429,
        data={
            "detail": _(
                "Too many incorrect passwords. For your security, this action is paused. Please try again later."
            ),
            "code": error.code.value,
        },
    )
    response["Retry-After"] = str(error.retry_after)
    return response


def make_referral_application_handler(status: int) -> ExceptionHandler:
    """Render a :class:`ReferralApplicationError` as ``{"detail": <message>, "code": <code>}``.

    Same shape as the referral-forfeiture 409 so the frontend can branch on ``code`` instead
    of matching translated text.
    """

    def handler(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
        error = t.cast(ReferralApplicationError, exc)
        return Response(status=status, data={"detail": str(error), "code": error.code})

    return handler


# Single source of truth for the exception → status mapping.
HANDLERS: dict[type[Exception], ExceptionHandler] = {
    ReferralForfeitureConfirmationRequiredError: handle_referral_forfeiture_confirmation_required,
    OIDCLoginError: handle_oidc_login_error,
    ReferralApplicationsDisabledError: make_referral_application_handler(404),
    ReferralApplicationConflictError: make_referral_application_handler(409),
    ReferralAlreadyActiveError: make_referral_application_handler(409),
    TurnstileFailedError: make_simple_handler(400),
    LinkTokenError: handle_link_token_error,
    EmailChangeError: handle_email_change_error,
    EmailNotVerifiedError: handle_email_not_verified,
    TOTPLockedError: handle_totp_locked,
    PasswordLockedError: handle_password_locked,
}


def register() -> None:
    """Install accounts exception handlers on the global Ninja API.

    Called from :meth:`accounts.apps.AccountsConfig.ready`. Imports the global
    ``api`` lazily to avoid AppConfig import-cycle issues.
    """
    from api.api import api

    register_handlers(api, HANDLERS)
