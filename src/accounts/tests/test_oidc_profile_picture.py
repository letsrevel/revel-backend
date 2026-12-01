"""Tests for pulling the IdP ``picture`` claim into ``RevelUser.profile_picture`` on account creation."""

import socket
import typing as t
import uuid
from unittest.mock import patch

import httpcore
import pytest
from django.core.files.base import ContentFile
from structlog.testing import capture_logs

from accounts.models import ExternalIdentity, RevelUser
from accounts.service import oidc
from accounts.service.oidc import OIDCClaims
from accounts.tasks import fetch_oidc_profile_picture
from common import safe_http
from common.tests.fake_http import FakeBackend, http_response
from revel.oidc_config import OIDCProviderConfig

pytestmark = pytest.mark.django_db

GOOGLE = OIDCProviderConfig(
    key="google", name="Google", issuer="https://accounts.google.com", client_id="c", client_secret="s"
)
PICTURE_URL = "https://lh3.googleusercontent.com/a/ACg8ocK=s96-c"
PUBLIC_IP = "142.250.74.46"


def claims(**overrides: t.Any) -> OIDCClaims:
    base: dict[str, t.Any] = {
        "sub": "sub-1",
        "email": "alice@example.com",
        "email_verified": True,
        "picture": PICTURE_URL,
    }
    return OIDCClaims(**{**base, **overrides})


def _install(monkeypatch: pytest.MonkeyPatch, backend: FakeBackend, addresses: list[str] | None = None) -> FakeBackend:
    """Route ``common.safe_http`` to the fake backend and a fake resolver."""
    answer = [PUBLIC_IP] if addresses is None else addresses
    monkeypatch.setattr(safe_http, "_resolve", lambda host, port: answer)
    monkeypatch.setattr(safe_http, "_network_backend", lambda: backend)
    return backend


@pytest.fixture
def image_server(monkeypatch: pytest.MonkeyPatch, png_bytes: bytes) -> FakeBackend:
    """Serve ``png_bytes`` for any https URL; records the connections and requests made."""
    return _install(monkeypatch, FakeBackend([http_response(200, png_bytes, {"Content-Type": "image/png"})]))


def _serve(monkeypatch: pytest.MonkeyPatch, response: bytes) -> FakeBackend:
    return _install(monkeypatch, FakeBackend([response]))


# --- dispatch from _resolve_user ---


def test_new_account_schedules_picture_fetch(django_capture_on_commit_callbacks: t.Any) -> None:
    with (
        patch("accounts.tasks.profile_picture.fetch_oidc_profile_picture.delay") as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        user = oidc._resolve_user(GOOGLE, claims())
    delay.assert_called_once_with(user_id=str(user.id), url=PICTURE_URL)


def test_new_account_without_picture_claim_does_not_fetch(django_capture_on_commit_callbacks: t.Any) -> None:
    with (
        patch("accounts.tasks.profile_picture.fetch_oidc_profile_picture.delay") as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        oidc._resolve_user(GOOGLE, claims(picture=None))
    delay.assert_not_called()


def test_linking_existing_account_does_not_fetch(user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
    """Only a freshly created account gets the IdP picture; an existing one keeps whatever it has (or hasn't)."""
    with (
        patch("accounts.tasks.profile_picture.fetch_oidc_profile_picture.delay") as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        oidc._resolve_user(GOOGLE, claims(email=user.email))
    delay.assert_not_called()


def test_returning_identity_does_not_fetch(user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
    ExternalIdentity.objects.create(user=user, provider="google", subject="sub-1")
    with (
        patch("accounts.tasks.profile_picture.fetch_oidc_profile_picture.delay") as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        oidc._resolve_user(GOOGLE, claims())
    delay.assert_not_called()


# --- fetch_profile_picture (service) ---


def test_fetch_saves_image_as_profile_picture(user: RevelUser, image_server: FakeBackend) -> None:
    oidc.fetch_profile_picture(user, PICTURE_URL)
    user.refresh_from_db()
    assert user.profile_picture.name
    assert user.profile_picture.name.endswith(".png")


def test_fetch_requests_google_picture_at_preview_size(user: RevelUser, image_server: FakeBackend) -> None:
    """Google's claim URL is a 96px square; ask for 400px so the preview thumbnail isn't upscaled."""
    oidc.fetch_profile_picture(user, PICTURE_URL)
    assert image_server.request_lines == ["GET /a/ACg8ocK=s400-c HTTP/1.1"]
    assert image_server.hosts == ["lh3.googleusercontent.com"]


def test_fetch_leaves_non_google_url_untouched(user: RevelUser, image_server: FakeBackend) -> None:
    oidc.fetch_profile_picture(user, "https://idp.example.test/avatars/alice.png?size=96")
    assert image_server.request_lines == ["GET /avatars/alice.png?size=96 HTTP/1.1"]
    assert image_server.hosts == ["idp.example.test"]


def test_fetch_refuses_non_https_url(user: RevelUser, image_server: FakeBackend) -> None:
    oidc.fetch_profile_picture(user, "http://idp.example.test/avatars/alice.png")
    assert image_server.dialed == []
    user.refresh_from_db()
    assert not user.profile_picture


def test_fetch_skips_when_user_already_has_picture(
    user: RevelUser, png_bytes: bytes, image_server: FakeBackend
) -> None:
    """The user uploaded a picture between account creation and the task running: never overwrite it."""
    user.profile_picture.save("mine.png", ContentFile(png_bytes), save=True)
    before = user.profile_picture.name
    oidc.fetch_profile_picture(user, PICTURE_URL)
    assert image_server.dialed == []
    user.refresh_from_db()
    assert user.profile_picture.name == before


def test_fetch_skips_non_2xx(user: RevelUser, monkeypatch: pytest.MonkeyPatch, png_bytes: bytes) -> None:
    """A valid image body with an image Content-Type: only the status check can stop it."""
    _serve(monkeypatch, http_response(404, png_bytes, {"Content-Type": "image/png"}))
    with capture_logs() as logs:
        oidc.fetch_profile_picture(user, PICTURE_URL)
    user.refresh_from_db()
    assert not user.profile_picture
    assert "oidc_picture_fetch_failed" in [log["event"] for log in logs]


def test_fetch_skips_non_image_content_type(user: RevelUser, monkeypatch: pytest.MonkeyPatch, png_bytes: bytes) -> None:
    _serve(monkeypatch, http_response(200, png_bytes, {"Content-Type": "text/html"}))
    oidc.fetch_profile_picture(user, PICTURE_URL)
    user.refresh_from_db()
    assert not user.profile_picture


def test_fetch_skips_oversized_body(user: RevelUser, monkeypatch: pytest.MonkeyPatch, png_bytes: bytes) -> None:
    monkeypatch.setattr(oidc, "PICTURE_MAX_BYTES", len(png_bytes) - 1)
    _serve(monkeypatch, http_response(200, png_bytes, {"Content-Type": "image/png"}))
    with capture_logs() as logs:
        oidc.fetch_profile_picture(user, PICTURE_URL)
    user.refresh_from_db()
    assert not user.profile_picture
    assert "oidc_picture_too_large" in [log["event"] for log in logs]


def test_fetch_skips_bytes_that_are_not_an_image(user: RevelUser, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lying Content-Type must not get garbage into an ImageField."""
    _serve(monkeypatch, http_response(200, b"not a png", {"Content-Type": "image/png"}))
    oidc.fetch_profile_picture(user, PICTURE_URL)
    user.refresh_from_db()
    assert not user.profile_picture


def test_fetch_transport_error_is_swallowed(user: RevelUser, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, FakeBackend([], connect_error=httpcore.ConnectError("boom")))
    oidc.fetch_profile_picture(user, PICTURE_URL)
    user.refresh_from_db()
    assert not user.profile_picture


def test_fetch_malformed_url_is_dropped(user: RevelUser, image_server: FakeBackend) -> None:
    """``urlsplit`` raises ValueError on ``https://[``; best effort means log and drop, not crash the task."""
    oidc.fetch_profile_picture(user, "https://[")
    assert image_server.dialed == []
    user.refresh_from_db()
    assert not user.profile_picture


@pytest.mark.parametrize(
    "url",
    [
        "https://10.0.0.5/a.png",
        "https://127.0.0.1/a.png",
        "https://[::1]/a.png",
        "https://169.254.169.254/latest/meta-data",
        "https://[::ffff:10.0.0.5]/a.png",
    ],
)
def test_fetch_refuses_literal_non_public_address(user: RevelUser, image_server: FakeBackend, url: str) -> None:
    """A self-hosted IdP may let users edit ``picture``; the worker must not be a proxy into the network."""
    oidc.fetch_profile_picture(user, url)
    assert image_server.dialed == []


def test_fetch_refuses_host_resolving_to_private_address(
    user: RevelUser, image_server: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(safe_http, "_resolve", lambda host, port: [PUBLIC_IP, "10.0.0.5"])
    oidc.fetch_profile_picture(user, "https://internal.example.test/a.png")
    assert image_server.dialed == []


def test_fetch_unresolvable_host_is_dropped(
    user: RevelUser, image_server: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(host: str, port: int) -> list[str]:
        raise socket.gaierror("nope")

    monkeypatch.setattr(safe_http, "_resolve", fail)
    oidc.fetch_profile_picture(user, "https://nope.example.test/a.png")
    assert image_server.dialed == []


def test_fetch_does_not_overwrite_upload_that_landed_during_download(
    user: RevelUser, png_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pre-download check saw no picture; the save must recheck the row, not trust the stale instance."""

    uploaded: list[str] = []

    def upload_now() -> None:
        fresh = RevelUser.objects.get(pk=user.pk)
        fresh.profile_picture.save("mine.png", ContentFile(png_bytes), save=True)
        uploaded.append(str(fresh.profile_picture.name))  # a random name (#1547): compare with the stored one

    backend = FakeBackend([http_response(200, png_bytes, {"Content-Type": "image/png"})], on_connect=upload_now)
    _install(monkeypatch, backend)
    oidc.fetch_profile_picture(user, PICTURE_URL)
    user.refresh_from_db()
    assert user.profile_picture.name
    assert user.profile_picture.name == uploaded[0]


# --- task ---


def test_task_fetches_for_user(user: RevelUser, image_server: FakeBackend) -> None:
    fetch_oidc_profile_picture.delay(user_id=str(user.id), url=PICTURE_URL)
    user.refresh_from_db()
    assert user.profile_picture


def test_task_unknown_user_is_noop(image_server: FakeBackend) -> None:
    fetch_oidc_profile_picture.delay(user_id=str(uuid.uuid4()), url=PICTURE_URL)
    assert image_server.dialed == []
