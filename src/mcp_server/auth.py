"""Authentication of the ``/mcp`` request itself.

Only a third-party app token is accepted here. A session JWT or an impersonation JWT is refused, so an impersonated
session can never drive tools. Auth failures are HTTP 401 with an RFC 6750 / RFC 9728 challenge, never a JSON-RPC
error: an MCP host must see the 401 to start its OAuth discovery.
"""

import typing as t

from django.conf import settings
from django.http import HttpRequest, JsonResponse
from ninja_extra.exceptions import APIException
from ninja_jwt.exceptions import InvalidToken

from common.authentication import OAuthPrincipal, ScopedJWTAuth


def _challenge(*, error: bool) -> str:
    params = ['error="invalid_token"'] if error else []
    if settings.OAUTH_ISSUER:
        params.append(f'resource_metadata="{settings.OAUTH_ISSUER}/.well-known/oauth-protected-resource/mcp"')
    return "Bearer" + (" " + ", ".join(params) if params else "")


def unauthorized(*, error: bool) -> JsonResponse:
    """A 401 with the challenge. The body is generic on purpose."""
    detail = "Invalid or expired token." if error else "Authentication credentials were not provided."
    response = JsonResponse({"detail": detail}, status=401)
    response["WWW-Authenticate"] = _challenge(error=error)
    return response


def authenticate(request: HttpRequest) -> OAuthPrincipal | JsonResponse:
    """Authenticate ``request`` as an app token.

    Returns:
        The principal (``request.user`` is set by the auth class), or the 401 response to send.
    """
    if not request.headers.get("Authorization"):
        return unauthorized(error=False)
    try:
        result: t.Any = ScopedJWTAuth()(request)
    except APIException, InvalidToken:
        return unauthorized(error=True)
    if not isinstance(result, OAuthPrincipal):
        # None (not a bearer), or a user: a session / impersonation JWT.
        return unauthorized(error=True)
    return result
