"""Tests for the organization destination services, the exception handler and the test-send timeout."""

import json
import typing as t
from unittest.mock import patch

import pydantic
import pytest
from django.http import HttpRequest
from django.test import RequestFactory, override_settings

from events.models import Organization
from webhooks import catalog
from webhooks.exception_handlers import handle_webhook_error
from webhooks.exceptions import (
    CredentialsCheckUnavailableError,
    DestinationChangedError,
    DestinationLimitError,
    DisabledByOperatorError,
    InvalidEventTypesError,
    ProviderMismatchError,
)
from webhooks.models import Destination
from webhooks.service import destinations as destination_service
from webhooks.service import org_destinations
from webhooks.service.test_send import send_test
from webhooks.tests.helpers import make_destination, response
from webhooks.types import InvalidCredentialsError

pytestmark = pytest.mark.django_db

URL_A = "https://discord.com/api/webhooks/111/AAAAsecretAAAA"
URL_B = "https://discord.com/api/webhooks/222/BBBBsecretBBBB"
ORG_TYPE = "org.thing"


class _Payload(pydantic.BaseModel):
    pass


@pytest.fixture(autouse=True)
def org_event_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """Add one organization-scoped event type to the catalog."""
    spec = catalog.EventSpec(type=ORG_TYPE, scopes=frozenset({Destination.Scope.ORGANIZATION}), payload_schema=_Payload)
    monkeypatch.setitem(catalog.CATALOG, ORG_TYPE, spec)


def _create(organization: Organization, **kwargs: t.Any) -> Destination:
    fields: dict[str, t.Any] = {
        "name": "n",
        "provider": Destination.Provider.DISCORD,
        "event_types": [ORG_TYPE],
        "credentials": {"url": URL_A},
    }
    fields.update(kwargs)
    return org_destinations.create_destination(organization, **fields)


def test_create_ok(organization: Organization) -> None:
    dest = _create(organization, event_types=[ORG_TYPE, ORG_TYPE])
    dest.refresh_from_db()
    assert dest.scope == Destination.Scope.ORGANIZATION
    assert dest.organization == organization
    assert dest.event_types == [ORG_TYPE]
    assert dest.target_hint
    assert dest.get_credentials()["url"] == URL_A


def test_default_limit_is_ten(organization: Organization) -> None:
    for _ in range(10):
        _create(organization)
    with pytest.raises(DestinationLimitError) as exc:
        _create(organization)
    assert exc.value.code == "destination_limit_reached"
    assert organization.webhook_destinations.count() == 10


@override_settings(WEBHOOKS_MAX_DESTINATIONS_PER_ORG=1)
def test_limit_override(organization: Organization) -> None:
    _create(organization)
    with pytest.raises(DestinationLimitError):
        _create(organization)


@pytest.mark.parametrize("types", [["nope.unknown"], ["test.ping"], [ORG_TYPE, "test.ping"]])
def test_invalid_event_types(organization: Organization, types: list[str]) -> None:
    with pytest.raises(InvalidEventTypesError) as exc:
        _create(organization, event_types=types)
    assert exc.value.code == "invalid_event_types"
    assert not organization.webhook_destinations.exists()


def test_invalid_credentials_save_nothing(organization: Organization) -> None:
    with pytest.raises(InvalidCredentialsError):
        _create(organization, credentials={"url": "https://example.com/not-discord"})
    assert not organization.webhook_destinations.exists()


def test_update_target_changed(organization: Organization) -> None:
    dest = _create(organization)
    assert org_destinations.update_destination(dest, credentials={"url": URL_B}) is True
    dest.refresh_from_db()
    assert dest.get_credentials()["url"] == URL_B
    assert org_destinations.update_destination(dest, credentials={"url": URL_B}) is False
    assert org_destinations.update_destination(dest, name="renamed", event_types=[ORG_TYPE]) is False
    dest.refresh_from_db()
    assert dest.name == "renamed"
    assert dest.get_credentials()["url"] == URL_B


def test_update_invalid_credentials_keep_stored(organization: Organization) -> None:
    dest = _create(organization)
    with pytest.raises(InvalidCredentialsError):
        org_destinations.update_destination(dest, credentials={"url": "https://example.com/x"})
    fresh = Destination.objects.get(pk=dest.pk)
    assert fresh.get_credentials()["url"] == URL_A


def test_concurrent_credentials_update_does_not_restore_the_old_target(organization: Organization) -> None:
    dest = _create(organization)
    stale = Destination.objects.get(pk=dest.pk)  # read before the other update commits
    org_destinations.update_destination(dest, credentials={"url": URL_B})
    with pytest.raises(DestinationChangedError):
        org_destinations.update_destination(stale, name="renamed", credentials={"thread_id": "123"})
    fresh = Destination.objects.get(pk=dest.pk)
    assert fresh.get_credentials()["url"] == URL_B
    assert fresh.name == "n"


def test_update_provider_mismatch_saves_nothing(organization: Organization) -> None:
    dest = _create(organization)
    with pytest.raises(ProviderMismatchError):
        org_destinations.update_destination(
            dest, name="renamed", credentials={"url": URL_B}, provider=Destination.Provider.SLACK
        )
    fresh = Destination.objects.get(pk=dest.pk)
    assert fresh.name == "n"
    assert fresh.get_credentials()["url"] == URL_A


def test_update_rejects_invalid_event_types(organization: Organization) -> None:
    dest = _create(organization)
    with pytest.raises(InvalidEventTypesError):
        org_destinations.update_destination(dest, event_types=["test.ping"])


def test_history_never_holds_credentials(organization: Organization) -> None:
    dest = _create(organization)
    org_destinations.update_destination(dest, credentials={"url": URL_B}, name="x")
    rows = list(dest.history.all())
    assert len(rows) >= 2
    assert not hasattr(rows[0], "credentials")
    assert all("secret" not in str(vars(row)) for row in rows)


def test_delete(organization: Organization) -> None:
    dest = _create(organization)
    org_destinations.delete_destination(dest)
    assert not Destination.objects.filter(pk=dest.pk).exists()


def test_set_enabled_reason() -> None:
    dest = make_destination()
    destination_service.set_enabled(dest, False, reason=destination_service.DISABLED_BY_ORGANIZATION)
    dest.refresh_from_db()
    assert dest.disabled_reason == "disabled by the organization"
    destination_service.set_enabled(dest, False)
    dest.refresh_from_db()
    assert dest.disabled_reason == destination_service.DISABLED_BY_ADMIN


def _lock_behind(dest: Destination) -> None:
    """Simulate an admin disable that commits after ``dest`` was loaded: ``dest`` keeps the stale state."""
    Destination.objects.filter(pk=dest.pk).update(enabled=False, disabled_reason=destination_service.DISABLED_BY_ADMIN)


def test_enable_rechecks_the_admin_lock_on_the_row(organization: Organization) -> None:
    dest = _create(organization)
    _lock_behind(dest)
    with pytest.raises(DisabledByOperatorError):
        org_destinations.enable_destination(dest)
    dest.refresh_from_db()
    assert dest.enabled is False
    assert dest.disabled_reason == destination_service.DISABLED_BY_ADMIN


def test_disable_keeps_an_admin_lock_set_meanwhile(organization: Organization) -> None:
    dest = _create(organization)
    _lock_behind(dest)
    org_destinations.disable_destination(dest)
    dest.refresh_from_db()
    assert dest.disabled_reason == destination_service.DISABLED_BY_ADMIN


def test_update_rechecks_the_admin_lock_on_the_row(organization: Organization) -> None:
    dest = _create(organization)
    name = dest.name
    _lock_behind(dest)
    with pytest.raises(DisabledByOperatorError):
        org_destinations.update_destination(dest, name="renamed")
    dest.refresh_from_db()
    assert dest.name == name


def test_disable_by_admin_does_not_notify_twice_for_a_stale_copy(organization: Organization) -> None:
    dest = _create(organization)
    _lock_behind(dest)
    with patch("webhooks.service.destinations.notify_destination_disabled") as notify:
        destination_service.disable_by_admin(dest)
    notify.assert_not_called()


def test_enable_by_admin_keeps_an_org_disable_set_meanwhile(organization: Organization) -> None:
    dest = _create(organization)
    _lock_behind(dest)
    dest.refresh_from_db()
    # After the admin action read the row, the lock was lifted and the organization disabled it.
    Destination.objects.filter(pk=dest.pk).update(disabled_reason=destination_service.DISABLED_BY_ORGANIZATION)
    assert destination_service.enable_by_admin(dest) is False
    dest.refresh_from_db()
    assert dest.enabled is False
    assert dest.disabled_reason == destination_service.DISABLED_BY_ORGANIZATION


def test_enable_by_admin_lifts_the_admin_lock(organization: Organization) -> None:
    dest = _create(organization)
    _lock_behind(dest)
    dest.refresh_from_db()
    assert destination_service.enable_by_admin(dest) is True
    dest.refresh_from_db()
    assert dest.enabled is True
    assert dest.disabled_reason == ""


def test_send_test_passes_timeout_and_keeps_counters() -> None:
    dest = make_destination(consecutive_failures=3)
    with patch("webhooks.service.test_send.safe_request", return_value=response(500)) as request:
        result = send_test(dest, total_timeout=4.0)
    assert result.ok is False
    assert request.call_args.kwargs["total_timeout"] == 4.0
    dest.refresh_from_db()
    assert dest.consecutive_failures == 3


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (InvalidCredentialsError("Invalid Discord credentials: secret-ish"), "invalid_credentials"),
        (DestinationLimitError("limit"), "destination_limit_reached"),
        (InvalidEventTypesError("bad"), "invalid_event_types"),
    ],
)
def test_exception_handler(exc: Exception, code: str) -> None:
    request: HttpRequest = RequestFactory().post("/x")
    result = handle_webhook_error(request, exc)
    assert result.status_code == 400
    body = json.loads(result.content)
    assert body["code"] == code
    assert "secret-ish" not in body["detail"]


def test_destination_changed_is_409_with_code() -> None:
    result = handle_webhook_error(RequestFactory().patch("/x"), DestinationChangedError("changed"))
    assert result.status_code == 409
    assert json.loads(result.content)["code"] == "destination_changed"


def test_unreachable_pushover_check_is_503_with_code(organization: Organization) -> None:
    """A Pushover outage during the online check is a 503 with a stable code, and nothing is saved."""
    from common.safe_http import SafeNetworkError

    creds = {"app_token": "a" * 30, "user_key": "u" * 30, "priority": 0}
    with (
        patch("webhooks.providers.pushover.safe_request", side_effect=SafeNetworkError("down")),
        pytest.raises(CredentialsCheckUnavailableError) as info,
    ):
        _create(organization, provider=Destination.Provider.PUSHOVER, credentials=creds)
    assert not Destination.objects.filter(organization=organization).exists()
    rendered = handle_webhook_error(RequestFactory().post("/"), info.value)
    assert rendered.status_code == 503
    assert json.loads(rendered.content)["code"] == "credentials_check_unavailable"


PUSHOVER_CREDS = {"app_token": "a" * 30, "user_key": "u" * 30, "priority": 0}


def _create_pushover(organization: Organization) -> Destination:
    with patch("webhooks.service.destinations.validate_pushover_credentials"):
        return _create(organization, provider=Destination.Provider.PUSHOVER, credentials=dict(PUSHOVER_CREDS))


def test_pushover_priority_only_update_is_not_a_target_change(organization: Organization) -> None:
    """A priority-only change keeps the target, so the owner gets no alert. The priority is saved."""
    dest = _create_pushover(organization)
    with (
        patch("webhooks.service.destinations.validate_pushover_credentials"),
        patch("webhooks.service.org_destinations.notify_destination_changed") as notify,
    ):
        assert org_destinations.update_destination(dest, credentials={"priority": 1}) is False
    notify.assert_not_called()
    dest.refresh_from_db()
    assert dest.get_credentials()["priority"] == 1


def test_pushover_app_token_change_is_a_target_change(organization: Organization) -> None:
    dest = _create_pushover(organization)
    with (
        patch("webhooks.service.destinations.validate_pushover_credentials"),
        patch("webhooks.service.org_destinations.notify_destination_changed") as notify,
    ):
        assert org_destinations.update_destination(dest, credentials={"app_token": "b" * 30}) is True
    notify.assert_called_once()


def test_discord_thread_id_change_is_a_target_change(organization: Organization) -> None:
    dest = _create(organization)
    with patch("webhooks.service.org_destinations.notify_destination_changed") as notify:
        assert org_destinations.update_destination(dest, credentials={"thread_id": "12345"}) is True
    notify.assert_called_once()
