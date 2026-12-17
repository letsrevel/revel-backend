"""Admin Google sign-in admits existing active staff only; it never creates accounts."""

import typing as t

import pytest
from django.conf import settings
from django.http import HttpRequest
from django.test import RequestFactory

from accounts.models import RevelUser
from accounts.utils.google_sso import staff_only

pytestmark = pytest.mark.django_db


@pytest.fixture
def request_obj() -> HttpRequest:
    return RequestFactory().get("/")


def _info(email: str, verified: bool = True) -> dict[str, t.Any]:
    return {"email": email, "verified_email": verified, "email_verified": verified}


def _make(email: str, **flags: bool) -> RevelUser:
    return RevelUser.objects.create_user(username=email, email=email, password="pw-Strong-123!", **flags)


def test_settings_disable_auto_create_and_use_the_staff_callback() -> None:
    assert settings.GOOGLE_SSO_AUTO_CREATE_USERS is False
    assert settings.GOOGLE_SSO_PRE_VALIDATE_CALLBACK == "accounts.utils.google_sso.staff_only"


def test_non_staff_active_user_is_refused(request_obj: HttpRequest) -> None:
    _make("plain@example.com")
    assert staff_only(_info("plain@example.com"), request_obj) is False


def test_unknown_email_is_refused(request_obj: HttpRequest) -> None:
    assert staff_only(_info("nobody@example.com"), request_obj) is False


def test_staff_user_is_allowed(request_obj: HttpRequest) -> None:
    _make("staff@example.com", is_staff=True)
    assert staff_only(_info("staff@example.com"), request_obj) is True


def test_superuser_is_allowed(request_obj: HttpRequest) -> None:
    _make("root@example.com", is_superuser=True)
    assert staff_only(_info("root@example.com"), request_obj) is True


def test_inactive_staff_is_refused(request_obj: HttpRequest) -> None:
    _make("off@example.com", is_staff=True, is_active=False)
    assert staff_only(_info("off@example.com"), request_obj) is False


def test_unverified_google_email_is_refused(request_obj: HttpRequest) -> None:
    _make("staff@example.com", is_staff=True)
    assert staff_only(_info("staff@example.com", verified=False), request_obj) is False


def test_email_match_is_case_insensitive(request_obj: HttpRequest) -> None:
    _make("staff@example.com", is_staff=True)
    assert staff_only(_info("STAFF@Example.COM"), request_obj) is True


def test_the_userinfo_v2_key_verified_email_is_honoured(request_obj: HttpRequest) -> None:
    """Google's v2 userinfo endpoint (the one the library calls) names the flag ``verified_email``."""
    _make("staff@example.com", is_staff=True)
    assert staff_only({"email": "staff@example.com", "verified_email": True}, request_obj) is True
    assert staff_only({"email": "staff@example.com", "verified_email": False}, request_obj) is False
    assert staff_only({"email": "staff@example.com"}, request_obj) is False
