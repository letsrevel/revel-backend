"""2FA changes need the password; every token-issuing sign-in honours 2FA; identity recency (#1667)."""

import time
import typing as t
from datetime import timedelta
from unittest.mock import patch

import orjson
import pyotp
import pytest
from django.core.cache import cache
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja.errors import HttpError

from accounts.jwt import create_oidc_login_token
from accounts.models import ExternalIdentity, RevelUser
from accounts.service import oidc, totp_settings
from accounts.service import totp as totp_service
from accounts.tests.test_oidc_resolve_user import GOOGLE, claims

pytestmark = pytest.mark.django_db

PASSWORD = "strong-password-123!"
WRONG = "000000"


@pytest.fixture(autouse=True)
def _clean_cache(settings: t.Any) -> t.Generator[None]:
    settings.DISABLE_THROTTLING = True
    cache.clear()
    yield
    cache.clear()


def _post(client: Client, name: str, data: dict[str, str]) -> t.Any:
    return client.post(reverse(f"api:{name}"), data=orjson.dumps(data), content_type="application/json")


def _good(user: RevelUser) -> str:
    return pyotp.TOTP(user.totp_secret).now()


# --- enable ---


def test_enable_requires_password_field(auth_client: Client, user: RevelUser) -> None:
    assert _post(auth_client, "enable-otp", {"otp": _good(user)}).status_code == 422


def test_enable_wrong_password_400_and_spends_no_totp_attempt(auth_client: Client, user: RevelUser) -> None:
    response = _post(auth_client, "enable-otp", {"otp": _good(user), "password": "nope"})

    assert response.status_code == 400
    assert response.json()["detail"] == "Incorrect password."
    assert cache.get(f"totp:fail:{user.pk}") is None
    user.refresh_from_db()
    assert not user.totp_active


def test_enable_without_usable_password_400(auth_client: Client, user: RevelUser) -> None:
    user.set_unusable_password()
    user.save(update_fields=["password"])

    response = _post(auth_client, "enable-otp", {"otp": _good(user), "password": PASSWORD})

    assert response.status_code == 400
    assert "Set a password" in response.json()["detail"]


def test_enable_locks_after_five_wrong_passwords(auth_client: Client, user: RevelUser) -> None:
    for _ in range(totp_settings.PASSWORD_FAILURE_THRESHOLD - 1):
        assert _post(auth_client, "enable-otp", {"otp": _good(user), "password": "nope"}).status_code == 400

    response = _post(auth_client, "enable-otp", {"otp": _good(user), "password": "nope"})
    right = _post(auth_client, "enable-otp", {"otp": _good(user), "password": PASSWORD})

    assert response.status_code == 429
    assert response.json()["code"] == "password_locked"
    assert int(response["Retry-After"]) > 0
    assert right.status_code == 429
    user.refresh_from_db()
    assert not user.totp_active


def test_enable_refuses_when_the_password_lock_appears_after_the_first_read(
    auth_client: Client, user: RevelUser
) -> None:
    from accounts.service import totp as totp_service

    def reserve_and_lock(fail_key: str) -> int:
        # A concurrent request's fifth failure sets the lock between our first read and our reservation.
        cache.set(f"totp:pwlock:{user.pk}", time.time() + 600, timeout=600)
        return 1

    with (
        patch.object(totp_service, "reserve_attempt", side_effect=reserve_and_lock),
        patch.object(RevelUser, "check_password") as check,
    ):
        response = _post(auth_client, "enable-otp", {"otp": _good(user), "password": PASSWORD})

    assert response.status_code == 429
    assert response.json()["code"] == "password_locked"
    check.assert_not_called()


def test_enable_refused_when_two_factor_is_already_on(auth_client: Client, totp_auth_user: RevelUser) -> None:
    before = totp_auth_user.totp_changed_at

    response = _post(auth_client, "enable-otp", {"otp": _good(totp_auth_user), "password": PASSWORD})

    assert response.status_code == 400
    totp_auth_user.refresh_from_db()
    assert totp_auth_user.totp_changed_at == before


def test_enable_success_sets_totp_and_timestamp_and_resets_password_budget(
    auth_client: Client, user: RevelUser
) -> None:
    _post(auth_client, "enable-otp", {"otp": _good(user), "password": "nope"})
    assert cache.get(f"totp:pwfail:{user.pk}") == 1

    response = _post(auth_client, "enable-otp", {"otp": _good(user), "password": PASSWORD})

    assert response.status_code == 200
    user.refresh_from_db()
    assert user.totp_active is True
    assert user.totp_changed_at is not None
    assert cache.get(f"totp:pwfail:{user.pk}") is None


def test_enable_refused_when_a_setup_call_replaces_the_secret_during_the_check(
    auth_client: Client, user: RevelUser
) -> None:
    """A parallel GET /otp/setup must not leave 2FA on with a secret the user never scanned."""
    code = _good(user)
    real_verify = totp_service.verify_totp

    def verify_then_parallel_setup(*args: t.Any, **kwargs: t.Any) -> bool:
        ok: bool = real_verify(*args, **kwargs)
        assert ok is True  # the refusal below must come from the secret check, not from a wrong code
        RevelUser.objects.filter(pk=user.pk).update(totp_secret=pyotp.random_base32())
        return ok

    with patch.object(totp_service, "verify_totp", side_effect=verify_then_parallel_setup):
        response = _post(auth_client, "enable-otp", {"otp": code, "password": PASSWORD})

    assert response.status_code == 403
    user.refresh_from_db()
    assert user.totp_active is False
    assert user.totp_changed_at is None


def test_setup_with_a_stale_user_does_not_replace_the_secret_of_enabled_2fa(user: RevelUser) -> None:
    """A setup call that loaded the user before a parallel enable committed must not rotate the secret."""
    secret = user.totp_secret
    RevelUser.objects.filter(pk=user.pk).update(totp_active=True)  # the parallel enable committed
    assert user.totp_active is False  # the setup call still holds the stale row

    with pytest.raises(HttpError) as exc:
        totp_settings.rotate_totp_secret(user)

    assert exc.value.status_code == 400
    user.refresh_from_db()
    assert user.totp_secret == secret


def test_enable_wrong_code_with_right_password_is_403(auth_client: Client, user: RevelUser) -> None:
    assert _post(auth_client, "enable-otp", {"otp": WRONG, "password": PASSWORD}).status_code == 403


# --- disable ---


@pytest.fixture
def totp_auth_user(user: RevelUser) -> RevelUser:
    RevelUser.objects.filter(pk=user.pk).update(totp_active=True)
    user.refresh_from_db()
    return user


def test_disable_wrong_otp_is_403_before_password_is_checked(auth_client: Client, totp_auth_user: RevelUser) -> None:
    with patch.object(RevelUser, "check_password") as check:
        response = _post(auth_client, "disable-otp", {"otp": WRONG, "password": "nope"})

    assert response.status_code == 403
    check.assert_not_called()


def test_disable_right_otp_wrong_password_400(auth_client: Client, totp_auth_user: RevelUser) -> None:
    response = _post(auth_client, "disable-otp", {"otp": _good(totp_auth_user), "password": "nope"})

    assert response.status_code == 400
    totp_auth_user.refresh_from_db()
    assert totp_auth_user.totp_active is True


def test_disable_locks_after_five_wrong_passwords(auth_client: Client, totp_auth_user: RevelUser) -> None:
    user = totp_auth_user
    for _ in range(totp_settings.PASSWORD_FAILURE_THRESHOLD - 1):
        assert _post(auth_client, "disable-otp", {"otp": _good(user), "password": "nope"}).status_code == 400

    response = _post(auth_client, "disable-otp", {"otp": _good(user), "password": "nope"})
    right = _post(auth_client, "disable-otp", {"otp": _good(user), "password": PASSWORD})

    assert response.status_code == 429
    assert response.json()["code"] == "password_locked"
    assert right.status_code == 429
    user.refresh_from_db()
    assert user.totp_active


def test_disable_without_usable_password_400(auth_client: Client, totp_auth_user: RevelUser) -> None:
    totp_auth_user.set_unusable_password()
    totp_auth_user.save(update_fields=["password"])

    response = _post(auth_client, "disable-otp", {"otp": _good(totp_auth_user), "password": PASSWORD})

    assert response.status_code == 400
    assert "Set a password" in response.json()["detail"]


def test_disable_success(auth_client: Client, totp_auth_user: RevelUser) -> None:
    response = _post(auth_client, "disable-otp", {"otp": _good(totp_auth_user), "password": PASSWORD})

    assert response.status_code == 200
    totp_auth_user.refresh_from_db()
    assert totp_auth_user.totp_active is False
    assert totp_auth_user.totp_changed_at is not None


def test_disable_requires_password_field(auth_client: Client, totp_auth_user: RevelUser) -> None:
    assert _post(auth_client, "disable-otp", {"otp": _good(totp_auth_user)}).status_code == 422


# --- OIDC exchange ---


def _exchange(client: Client, user: RevelUser, jti: str) -> tuple[t.Any, str]:
    token = create_oidc_login_token(user_id=str(user.id), return_url="/events/1", jti=jti)
    return _post(client, "oidc_exchange", {"token": token}), token


def test_oidc_exchange_for_totp_user_returns_challenge(client: Client, user: RevelUser) -> None:
    RevelUser.objects.filter(pk=user.pk).update(totp_active=True)
    user.refresh_from_db()
    response, token = _exchange(client, user, "j-otp")

    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"token", "type", "return_url"}
    assert data["type"] == "otp"
    assert data["return_url"] == "/events/1"

    final = _post(client, "token_obtain_pair_otp", {"token": data["token"], "otp": _good(user)})
    assert final.status_code == 200
    assert {"access", "refresh"} <= set(final.json())

    assert _post(client, "oidc_exchange", {"token": token}).status_code == 401


def test_oidc_exchange_refuses_a_hand_off_minted_before_a_credential_change(client: Client, user: RevelUser) -> None:
    """An email-change undo (or a password reset) must void a sign-in hand-off minted before it."""
    token = create_oidc_login_token(user_id=str(user.id), return_url="/events/1", jti="j-stale")
    RevelUser.objects.filter(pk=user.pk).update(credentials_changed_at=timezone.now() + timedelta(seconds=2))

    refused = _post(client, "oidc_exchange", {"token": token})
    assert refused.status_code == 401

    RevelUser.objects.filter(pk=user.pk).update(credentials_changed_at=None)
    assert _post(client, "oidc_exchange", {"token": token}).status_code == 401  # the refused token stays burned
    assert _exchange(client, user, "j-fresh")[0].status_code == 200  # a fresh hand-off still works


def test_oidc_exchange_for_plain_user_still_returns_pair(client: Client, user: RevelUser) -> None:
    response, _token = _exchange(client, user, "j-plain")

    assert response.status_code == 200
    assert {"username", "access", "refresh", "return_url"} == set(response.json())


# --- verify_email / email_change_confirm ---

_MAILBOX_ROUTES = [
    ("verify-email", "accounts.service.account.verify_email"),
    ("email-change-confirm", "accounts.service.account.confirm_email_change"),
]


@pytest.mark.parametrize(("url_name", "service_target"), _MAILBOX_ROUTES)
def test_mailbox_link_sign_in_returns_otp_challenge_for_totp_user(
    client: Client, user: RevelUser, url_name: str, service_target: str
) -> None:
    RevelUser.objects.filter(pk=user.pk).update(totp_active=True)
    user.refresh_from_db()
    with patch(service_target, return_value=user):
        response = _post(client, url_name, {"token": "x"})

    assert response.status_code == 200
    token = response.json()["token"]
    assert token["type"] == "otp"
    assert "access" not in token
    assert _post(client, "token_obtain_pair_otp", {"token": token["token"], "otp": _good(user)}).status_code == 200


@pytest.mark.parametrize(("url_name", "service_target"), _MAILBOX_ROUTES)
def test_mailbox_link_sign_in_returns_pair_for_plain_user(
    client: Client, user: RevelUser, url_name: str, service_target: str
) -> None:
    with patch(service_target, return_value=user):
        response = _post(client, url_name, {"token": "x"})

    assert response.status_code == 200
    assert {"access", "refresh"} <= set(response.json()["token"])


# --- identities_changed_at ---


def test_identities_changed_at_on_first_link_rotation_and_unlink(user: RevelUser) -> None:
    assert oidc._resolve_user(GOOGLE, claims(sub="sub-1", email=user.email)) == user
    user.refresh_from_db()
    linked_at = user.identities_changed_at
    assert linked_at is not None

    oidc._resolve_user(GOOGLE, claims(sub="sub-1", email=user.email))  # plain login
    user.refresh_from_db()
    assert user.identities_changed_at == linked_at

    oidc._resolve_user(GOOGLE, claims(sub="sub-2", email=user.email))  # rotation
    user.refresh_from_db()
    rotated_at = user.identities_changed_at
    assert rotated_at is not None and rotated_at > linked_at

    oidc.unlink_identity(user, "google")
    user.refresh_from_db()
    assert user.identities_changed_at is not None and user.identities_changed_at > rotated_at
    assert not ExternalIdentity.objects.filter(user=user).exists()
