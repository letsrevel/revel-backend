"""Every refused refresh logs one ``token_refresh_rejected`` line with a reason; nothing else changes."""

import json
import time
import typing as t
from datetime import timedelta
from unittest.mock import patch

import jwt
import pytest
from django.core.cache import cache
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from ninja_jwt.tokens import RefreshToken
from structlog.testing import capture_logs

from accounts.jwt import blacklist_user_tokens
from accounts.models import RevelUser
from events.models import Organization, OrganizationDomain
from events.service import custom_domain_service

pytestmark = pytest.mark.django_db

EVENT = "token_refresh_rejected"
HOST = "events.example.com"


@pytest.fixture(autouse=True)
def _grace(settings: t.Any) -> None:
    settings.REFRESH_TOKEN_REUSE_GRACE_SECONDS = 30


def _refresh(client: Client, refresh: str) -> t.Any:
    return client.post(
        reverse("api:token_refresh"), data=json.dumps({"refresh": refresh}), content_type="application/json"
    )


def _jti(raw: str) -> str:
    return str(jwt.decode(raw, options={"verify_signature": False})["jti"])


def _rejections(client: Client, refresh: str) -> list[t.MutableMapping[str, t.Any]]:
    with capture_logs() as logs:
        assert _refresh(client, refresh).status_code == 401
    return [e for e in logs if e["event"] == EVENT]


def _one(client: Client, refresh: str) -> t.MutableMapping[str, t.Any]:
    events = _rejections(client, refresh)
    assert len(events) == 1
    event = events[0]
    assert event["log_level"] == "warning"
    assert refresh not in str(event)
    return event


def test_success_logs_no_rejection(client: Client, user: RevelUser) -> None:
    with capture_logs() as logs:
        assert _refresh(client, str(RefreshToken.for_user(user))).status_code == 200
    assert not [e for e in logs if e["event"] == EVENT]


def test_invalid_token(client: Client) -> None:
    events = _rejections(client, "not-a-token")
    assert [e["reason"] for e in events] == ["invalid"]
    assert "user_id" not in events[0]


def test_expired_token(client: Client, user: RevelUser) -> None:
    token = RefreshToken.for_user(user)
    token.set_exp(from_time=timezone.now() - timedelta(days=60), lifetime=timedelta(days=1))
    events = _rejections(client, str(token))
    assert [e["reason"] for e in events] == ["expired"]


def test_user_missing(client: Client, user: RevelUser) -> None:
    raw = str(RefreshToken.for_user(user))
    RevelUser.objects.filter(pk=user.pk).delete()
    event = _one(client, raw)
    assert event["reason"] == "user_missing"
    assert BlacklistedToken.objects.filter(token__jti=_jti(raw)).exists()
    assert event["user_id"] == str(user.pk)


def test_session_not_allowed(client: Client, user: RevelUser) -> None:
    raw = str(RefreshToken.for_user(user))
    RevelUser.objects.filter(pk=user.pk).update(email_verified=False, guest=False)
    event = _one(client, raw)
    assert event["reason"] == "session_not_allowed"
    assert BlacklistedToken.objects.filter(token__jti=_jti(raw)).exists()
    assert event["user_id"] == str(user.pk)
    assert isinstance(event["token_age_s"], int)


def test_session_not_allowed_for_banned_account(client: Client, user: RevelUser) -> None:
    from accounts.models import GlobalBan

    raw = str(RefreshToken.for_user(user))
    GlobalBan.objects.bulk_create(
        [GlobalBan(ban_type=GlobalBan.BanType.EMAIL, value=user.email, normalized_value=user.email.lower())]
    )
    event = _one(client, raw)
    assert event["reason"] == "session_not_allowed"
    assert BlacklistedToken.objects.filter(token__jti=_jti(raw)).exists()


def test_tenant_invalid(client: Client, user: RevelUser) -> None:
    org = Organization.objects.create(name="Tenant Org", slug="tenant-org", owner=user, custom_domain_enabled=True)
    row = OrganizationDomain.objects.create(organization=org, hostname=HOST, cloudflare_hostname_id="cf-1")
    custom_domain_service.activate_domain(row)
    OrganizationDomain.objects.filter(pk=row.pk).update(verified_at=timezone.now() - timedelta(hours=1))
    cache.clear()
    token = RefreshToken.for_user(user)
    token.payload.update({"tenant_host": HOST, "tenant_session_iat": int(time.time()) - 1800})
    custom_domain_service.remove_domain(row)
    event = _one(client, str(token))
    assert event["reason"] == "tenant_invalid"
    assert BlacklistedToken.objects.filter(token__jti=_jti(str(token))).exists()


def test_reused_after_marker_expired(client: Client, user: RevelUser) -> None:
    r1 = str(RefreshToken.for_user(user))
    assert _refresh(client, r1).status_code == 200  # r1 rotated: a live successor exists
    cache.delete(f"refresh_rotated:{_jti(r1)}")
    event = _one(client, r1)
    assert event["reason"] == "reused"
    assert event["grace_reason"] == "no_rotation_marker"
    assert event["lineage_live_tokens"] == 1  # lost rotation: a newer token exists
    assert event["blacklisted_age_s"] >= 0
    assert event["user_id"] == str(user.pk)
    assert event["sid"]


def test_reused_after_grace_used(client: Client, user: RevelUser) -> None:
    r1 = str(RefreshToken.for_user(user))
    assert _refresh(client, r1).status_code == 200
    assert _refresh(client, r1).status_code == 200  # grace spent
    event = _one(client, r1)
    assert event["reason"] == "reused"
    assert event["grace_reason"] == "grace_used"


def test_reused_with_dead_lineage(client: Client, user: RevelUser) -> None:
    r1 = str(RefreshToken.for_user(user))
    assert _refresh(client, r1).status_code == 200
    blacklist_user_tokens(user)
    cache.set(f"refresh_rotated:{_jti(r1)}", 1, timeout=30)  # marker present, so only the lineage denies
    event = _one(client, r1)
    assert event["grace_reason"] == "lineage_dead"
    assert event["lineage_live_tokens"] == 0


def test_reused_with_grace_disabled(client: Client, user: RevelUser, settings: t.Any) -> None:
    settings.REFRESH_TOKEN_REUSE_GRACE_SECONDS = 0
    r1 = str(RefreshToken.for_user(user))
    assert _refresh(client, r1).status_code == 200
    assert _one(client, r1)["grace_reason"] == "grace_disabled"


def test_reused_by_inactive_user(client: Client, user: RevelUser) -> None:
    r1 = str(RefreshToken.for_user(user))
    assert _refresh(client, r1).status_code == 200
    RevelUser.objects.filter(pk=user.pk).update(is_active=False)
    event = _one(client, r1)
    assert event["reason"] == "reused"
    assert event["grace_reason"] == "user_inactive"


def test_reused_lost_race_has_the_diagnostic_fields(client: Client, user: RevelUser) -> None:
    """A concurrent blacklist of the same token (for example by an admin) still logs the reuse fields."""
    raw = str(RefreshToken.for_user(user))

    def _blacklist_then_lose(token: t.Any) -> bool:
        outstanding, _ = OutstandingToken.objects.get_or_create(
            jti=token["jti"], defaults={"token": str(token), "expires_at": timezone.now() + timedelta(days=1)}
        )
        BlacklistedToken.objects.get_or_create(token=outstanding)
        return False

    with patch("accounts.service.token_refresh._blacklist", side_effect=_blacklist_then_lose):
        event = _one(client, raw)
    assert event["grace_reason"] == "lost_race"
    assert event["blacklisted_age_s"] >= 0
    assert event["lineage_live_tokens"] == 0
