"""A Django session cookie must not switch off the anonymous-route throttles.

On a ninja route with ``auth=None`` the authentication middleware still sets ``request.user``
from a session cookie. The stock ``AnonRateThrottle`` skips authenticated users, so these
throttles key by client IP instead (``_IPRateThrottle``).
"""

import json
import time
import typing as t
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.urls import reverse

from accounts.models import RevelUser
from common.throttling import (
    AuthThrottle,
    GeoThrottle,
    MediaValidationThrottle,
    MemberRegisterInviteLookupThrottle,
    ReferralApplicationThrottle,
    UserDefaultThrottle,
    UserRegistrationThrottle,
)

IP_KEYED_THROTTLES: list[type[t.Any]] = [
    AuthThrottle,
    UserRegistrationThrottle,
    ReferralApplicationThrottle,
    GeoThrottle,
    MemberRegisterInviteLookupThrottle,
    MediaValidationThrottle,
]


@pytest.fixture(autouse=True)
def _enable_throttling(settings: t.Any) -> None:
    """The local ``.env`` may disable throttling; these tests need it live."""
    settings.DISABLE_THROTTLING = False
    cache.clear()


@pytest.mark.parametrize("throttle_cls", IP_KEYED_THROTTLES, ids=lambda c: c.__name__)
def test_ip_keyed_throttles_key_an_authenticated_request(throttle_cls: type[t.Any]) -> None:
    request = RequestFactory().get("/", REMOTE_ADDR="203.0.113.7")
    request.user = t.cast(t.Any, SimpleNamespace(is_authenticated=True, pk="1"))

    key = throttle_cls().get_cache_key(request)

    assert key is not None
    assert "203.0.113.7" in key


def _fill_bucket(throttle_cls: type[t.Any]) -> None:
    """Fill the throttle's bucket for the test client's IP up to its limit."""
    throttle = throttle_cls()
    key = throttle.cache_format % {"scope": throttle.scope, "ident": "127.0.0.1"}
    cache.set(key, [time.time()] * throttle.num_requests, throttle.duration)


@pytest.fixture
def session_client(user: RevelUser) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _post(client: Client, name: str, body: dict[str, t.Any]) -> int:
    return client.post(reverse(name), data=json.dumps(body), content_type="application/json").status_code


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("throttle_cls", "url_name", "body"),
    [
        (AuthThrottle, "api:token_obtain_pair", {"email": "nobody@example.com", "password": "wrong-pass-123"}),
        (UserRegistrationThrottle, "api:reset-password-request", {"email": "nobody@example.com"}),
        (
            ReferralApplicationThrottle,
            "api:referral-apply",
            {"email": "nobody@example.com", "code": "abc123", "note": "hello"},
        ),
    ],
    ids=["login", "password-reset-request", "referral-apply"],
)
def test_post_routes_limit_a_session_user(
    session_client: Client, throttle_cls: type[t.Any], url_name: str, body: dict[str, t.Any]
) -> None:
    _fill_bucket(throttle_cls)

    assert _post(session_client, url_name, body) == 429


@pytest.mark.django_db
def test_geo_cities_limits_a_session_user(session_client: Client) -> None:
    _fill_bucket(GeoThrottle)

    assert session_client.get(reverse("api:list_cities")).status_code == 429


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "url_name", "kwargs", "body"),
    [
        ("post", "api:preview_ownership_transfer_offer", {}, {"token": "not-a-real-token"}),
        ("get", "api:integration_callback", {"provider": "unknown"}, None),
    ],
    ids=["ownership-offer-preview", "integration-callback"],
)
def test_default_paired_public_routes_limit_a_session_user(
    user: RevelUser,
    session_client: Client,
    method: str,
    url_name: str,
    kwargs: dict[str, str],
    body: dict[str, t.Any] | None,
) -> None:
    """``auth=None`` routes pair the anonymous and the user throttle, so a session user is still limited."""
    throttle: t.Any = UserDefaultThrottle()
    key = throttle.cache_format % {"scope": throttle.scope, "ident": user.pk}
    cache.set(key, [time.time()] * throttle.num_requests, throttle.duration)
    url = reverse(url_name, kwargs=kwargs)

    if method == "post":
        response = session_client.post(url, data=json.dumps(body), content_type="application/json")
    else:
        response = session_client.get(url)

    assert response.status_code == 429
