"""OAuth developer and consent routes refuse impersonation access tokens."""

import typing as t

import pytest

from accounts.models import RevelUser
from common.tests.test_not_impersonated import GUARD_MESSAGE, impersonated_client, normal_client
from oauth.tests.test_apps_controller import CREATE

pytestmark = pytest.mark.django_db

ROUTES: list[tuple[str, dict[str, t.Any]]] = [
    ("/api/oauth/authorize", {"allow": False}),
    ("/api/oauth/apps/", CREATE),
    ("/api/oauth/apps/00000000-0000-4000-8000-000000000000/rotate-secret", {}),
]


@pytest.mark.parametrize(("path", "body"), ROUTES)
def test_impersonated_token_is_refused(
    user: RevelUser, superuser: RevelUser, path: str, body: dict[str, t.Any]
) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = impersonated_client(user, superuser).post(path, data=body, content_type="application/json")
    assert response.status_code == 403, response.content
    assert response.json() == {"detail": GUARD_MESSAGE}


def test_impersonated_token_is_refused_on_app_update(user: RevelUser, superuser: RevelUser) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = impersonated_client(user, superuser).patch(
        "/api/oauth/apps/00000000-0000-4000-8000-000000000000", data={"name": "x"}, content_type="application/json"
    )
    assert response.status_code == 403, response.content
    assert response.json() == {"detail": GUARD_MESSAGE}


@pytest.mark.parametrize(("path", "body"), ROUTES)
def test_normal_token_is_not_refused_by_the_guard(user: RevelUser, path: str, body: dict[str, t.Any]) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = normal_client(user).post(path, data=body, content_type="application/json")
    assert GUARD_MESSAGE not in response.content.decode()
    assert response.status_code != 403
