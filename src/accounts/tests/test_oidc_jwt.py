"""Tests for the one-time OIDC login hand-off token."""

import time
import typing as t
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import jwt as pyjwt
import pytest
from django.conf import settings
from ninja_extra.exceptions import AuthenticationFailed

from accounts.jwt import (
    OIDC_CONFIRM_TOKEN_LIFETIME,
    create_oidc_confirm_tenant_token,
    create_oidc_login_tenant_token,
    create_oidc_login_token,
    validate_oidc_confirm_tenant_token,
    validate_oidc_exchange_token,
    validate_oidc_login_token,
)


def test_round_trip() -> None:
    user_id = str(uuid4())
    token = create_oidc_login_token(user_id=user_id, return_url="/events/x", jti="abc")
    payload = validate_oidc_login_token(token)
    assert str(payload.user_id) == user_id
    assert payload.return_url == "/events/x"
    assert payload.jti == "abc"
    assert payload.type == "oidc-login"


def test_expired_token_rejected(settings: t.Any) -> None:
    settings.OIDC_LOGIN_TOKEN_LIFETIME = timedelta(seconds=-1)
    token = create_oidc_login_token(user_id=str(uuid4()), return_url="/", jti="x")
    with pytest.raises(AuthenticationFailed, match="expired"):
        validate_oidc_login_token(token)


def test_wrong_type_rejected() -> None:
    now = int(time.time())
    forged = pyjwt.encode(
        {
            "iss": "https://api.letsrevel.io/",
            "aud": settings.JWT_AUDIENCE,
            "jti": "x",
            "exp": now + 60,
            "iat": now,
            "type": "impersonation-request",
            "user_id": str(uuid4()),
            "return_url": "/",
        },
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    with pytest.raises(AuthenticationFailed, match="type"):
        validate_oidc_login_token(forged)


def test_bad_signature_rejected() -> None:
    token = create_oidc_login_token(user_id=str(uuid4()), return_url="/", jti="x")
    with pytest.raises(AuthenticationFailed):
        validate_oidc_login_token(token[:-2] + "zz")


USER_ID = str(uuid4())


def test_confirm_tenant_round_trip() -> None:
    token = create_oidc_confirm_tenant_token(
        user_id=USER_ID, return_url="/x", tenant_host="events.example.com", binding="b", jti="j1"
    )
    payload = validate_oidc_confirm_tenant_token(token)
    assert (str(payload.user_id), payload.tenant_host, payload.binding, payload.jti) == (
        USER_ID,
        "events.example.com",
        "b",
        "j1",
    )
    assert payload.exp - payload.iat == OIDC_CONFIRM_TOKEN_LIFETIME


def test_confirm_tenant_rejects_login_token() -> None:
    with pytest.raises(AuthenticationFailed):
        validate_oidc_confirm_tenant_token(create_oidc_login_token(user_id=USER_ID, return_url="/", jti="j2"))


def test_confirm_tenant_rejects_expired_token() -> None:
    with patch("accounts.jwt.OIDC_CONFIRM_TOKEN_LIFETIME", timedelta(seconds=-1)):
        token = create_oidc_confirm_tenant_token(
            user_id=USER_ID, return_url="/", tenant_host="events.example.com", binding="b", jti="j3"
        )
    with pytest.raises(AuthenticationFailed):
        validate_oidc_confirm_tenant_token(token)


def test_exchange_binding_claim_only_when_given() -> None:
    plain = pyjwt.decode(
        create_oidc_login_token(user_id=str(uuid4()), return_url="/", jti="a"), options={"verify_signature": False}
    )
    bound = create_oidc_login_token(user_id=str(uuid4()), return_url="/", jti="b", exchange_binding="h" * 64)
    assert "exchange_binding" not in plain
    assert validate_oidc_login_token(bound).exchange_binding == "h" * 64


def test_exchange_binding_on_tenant_tokens() -> None:
    tenant = create_oidc_login_tenant_token(
        user_id=str(uuid4()),
        return_url="/",
        jti="c",
        tenant_host="a.example.com",
        tenant_session_iat=1,
        exchange_binding="h" * 64,
    )
    payload = validate_oidc_exchange_token(tenant)
    assert payload.exchange_binding == "h" * 64
    confirm = create_oidc_confirm_tenant_token(
        user_id=str(uuid4()),
        return_url="/",
        tenant_host="a.example.com",
        binding="b",
        jti="d",
        exchange_binding="h" * 64,
    )
    assert validate_oidc_confirm_tenant_token(confirm).exchange_binding == "h" * 64
    unbound = create_oidc_confirm_tenant_token(
        user_id=str(uuid4()), return_url="/", tenant_host="a.example.com", binding="b", jti="e"
    )
    assert validate_oidc_confirm_tenant_token(unbound).exchange_binding is None
