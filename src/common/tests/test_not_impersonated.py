"""The ``NotImpersonated`` guard: impersonation access tokens are refused on account-security routes."""

import typing as t

import pytest
from django.test import Client, RequestFactory
from ninja_jwt.tokens import RefreshToken

from accounts.jwt import create_impersonation_access_token
from accounts.models import RevelUser
from accounts.service.impersonation import create_impersonation_request
from common.permissions import NotImpersonated

pytestmark = pytest.mark.django_db

GUARD_MESSAGE = "This action is not available in an impersonated session."


def impersonated_client(user: RevelUser, admin: RevelUser) -> Client:
    """A client carrying an impersonation access token for ``user``, minted as the app does."""
    _token, log = create_impersonation_request(admin=admin, target=user)
    access = create_impersonation_access_token(user, admin, str(log.id))
    return Client(HTTP_AUTHORIZATION=f"Bearer {access}")


def normal_client(user: RevelUser) -> Client:
    """A client carrying a normal session access token for ``user``."""
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


# (method, path, body)
ROUTES: list[tuple[str, str, dict[str, t.Any] | None]] = [
    ("get", "/api/otp/setup", None),
    ("post", "/api/otp/verify", {"otp": "123456", "password": "x"}),
    ("post", "/api/otp/disable", {"otp": "123456", "password": "x"}),
    ("post", "/api/account/email-change-request", {"new_email": "new@example.com", "password": "x"}),
    ("post", "/api/account/delete-request", None),
    ("post", "/api/account/export-data", None),
    ("delete", "/api/account/identities/google", None),
    ("post", "/api/telegram/connect", {"otp": "123456789"}),
    ("post", "/api/telegram/disconnect", None),
    ("post", "/api/referral/stripe/connect", None),
]


def _call(client: Client, method: str, path: str, body: dict[str, t.Any] | None) -> t.Any:
    kwargs: dict[str, t.Any] = {}
    if body is not None:
        kwargs = {"data": body, "content_type": "application/json"}
    return getattr(client, method)(path, **kwargs)


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_impersonated_token_is_refused(
    settings: t.Any, user: RevelUser, superuser: RevelUser, method: str, path: str, body: dict[str, t.Any] | None
) -> None:
    settings.FEATURE_TELEGRAM = True
    response = _call(impersonated_client(user, superuser), method, path, body)
    assert response.status_code == 403, response.content
    assert response.json() == {"detail": GUARD_MESSAGE, "code": "impersonated_session"}


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_normal_token_is_not_refused_by_the_guard(
    settings: t.Any, user: RevelUser, method: str, path: str, body: dict[str, t.Any] | None
) -> None:
    settings.FEATURE_TELEGRAM = True
    response = _call(normal_client(user), method, path, body)
    # The route runs its own checks (some answer 403 for other reasons), but the session is accepted.
    assert response.status_code != 401, response.content
    assert response.status_code < 500, response.content
    assert GUARD_MESSAGE not in response.content.decode()


def test_otp_setup_works_with_a_normal_token(user: RevelUser) -> None:
    assert normal_client(user).get("/api/otp/setup").status_code == 200


def test_unguarded_route_works_with_an_impersonated_token(user: RevelUser, superuser: RevelUser) -> None:
    assert impersonated_client(user, superuser).get("/api/account/me").status_code == 200


def test_guard_fails_closed_without_claims() -> None:
    request = RequestFactory().get("/")
    assert NotImpersonated().has_permission(request, t.cast(t.Any, None)) is False


def test_guard_allows_normal_claims_and_refuses_impersonated_ones() -> None:
    request = RequestFactory().get("/")
    request.jwt_claims = {"is_impersonated": False}  # type: ignore[attr-defined]
    assert NotImpersonated().has_permission(request, t.cast(t.Any, None)) is True
    request.jwt_claims = {"is_impersonated": True}  # type: ignore[attr-defined]
    assert NotImpersonated().has_permission(request, t.cast(t.Any, None)) is False
    request.jwt_claims = {}  # type: ignore[attr-defined]
    assert NotImpersonated().has_permission(request, t.cast(t.Any, None)) is True
