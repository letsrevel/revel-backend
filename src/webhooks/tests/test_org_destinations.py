"""Tests for the organization destination services, the exception handler and the test-send timeout."""

import base64
import datetime
import json
import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.http import Http404, HttpRequest
from django.test import RequestFactory, override_settings
from django.utils import timezone
from freezegun import freeze_time

from accounts.models import RevelUser
from common.safe_http import BlockedTargetError, UnresolvableHostError
from events.models import Organization
from webhooks.attendee_names import may_share_attendee_name
from webhooks.exception_handlers import handle_webhook_error
from webhooks.exceptions import (
    CredentialsCheckUnavailableError,
    DestinationChangedError,
    DestinationLimitError,
    DisabledByOperatorError,
    InvalidEventTypesError,
    OwnerReviewRequiredError,
    ProviderMismatchError,
)
from webhooks.models import Delivery, Destination
from webhooks.service import destinations as destination_service
from webhooks.service import org_destinations
from webhooks.service.test_send import send_test
from webhooks.tests.helpers import make_delivery, make_destination, response
from webhooks.types import InvalidCredentialsError

pytestmark = pytest.mark.django_db

URL_A = "https://discord.com/api/webhooks/111/AAAAsecretAAAA"
URL_B = "https://discord.com/api/webhooks/222/BBBBsecretBBBB"
ORG_TYPE = "ticket.sold"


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
    assert destination_service.enable_by_admin(dest) is destination_service.AdminEnableResult.UNCHANGED
    dest.refresh_from_db()
    assert dest.enabled is False
    assert dest.disabled_reason == destination_service.DISABLED_BY_ORGANIZATION


def test_enable_by_admin_lifts_the_admin_lock(organization: Organization) -> None:
    dest = _create(organization)
    _lock_behind(dest)
    dest.refresh_from_db()
    assert destination_service.enable_by_admin(dest) is destination_service.AdminEnableResult.ENABLED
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


# --- attendee names: the window restarts when the destination starts to count for the notice (gen-5) ---------

NAMES_TERMS = "2026-12"
NOT_NAME_BEARING = "payment.disputed"


@pytest.fixture
def names_settings(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
    settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
    settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION = NAMES_TERMS


def _payload_for(destination: Destination, registered_at: datetime.datetime) -> dict[str, t.Any]:
    return {"registered_at": registered_at.isoformat(), "user_id": "11111111-1111-1111-1111-111111111111"}


@pytest.mark.usefixtures("names_settings")
def test_adding_a_name_bearing_type_later_does_not_back_fill(organization: Organization) -> None:
    dest = _create(
        organization,
        event_types=[NOT_NAME_BEARING],
        include_attendee_names=True,
        accept_attendee_names_terms_version=NAMES_TERMS,
    )
    opted_in_at = dest.attendee_names_enabled_at
    assert opted_in_at is not None
    registered = timezone.now()  # after the opt-in, while the destination did not count for the notice
    assert may_share_attendee_name(dest, _payload_for(dest, registered)) is True  # the old gate alone would pass
    org_destinations.update_destination(dest, event_types=[ORG_TYPE, NOT_NAME_BEARING])
    dest.refresh_from_db()
    assert dest.attendee_names_enabled_at is not None and dest.attendee_names_enabled_at > registered
    assert may_share_attendee_name(dest, _payload_for(dest, registered)) is False
    assert may_share_attendee_name(dest, _payload_for(dest, timezone.now())) is True


@pytest.mark.usefixtures("names_settings")
def test_re_enabling_does_not_back_fill(organization: Organization) -> None:
    dest = _create(
        organization,
        include_attendee_names=True,
        accept_attendee_names_terms_version=NAMES_TERMS,
    )
    org_destinations.disable_destination(dest)
    registered = timezone.now()  # the notice was hidden while the destination was disabled
    org_destinations.enable_destination(dest)
    dest.refresh_from_db()
    assert dest.enabled is True
    assert may_share_attendee_name(dest, _payload_for(dest, registered)) is False


@pytest.mark.usefixtures("names_settings")
def test_no_restamp_when_the_destination_counted_before(organization: Organization) -> None:
    dest = _create(organization, include_attendee_names=True, accept_attendee_names_terms_version=NAMES_TERMS)
    stamp = dest.attendee_names_enabled_at
    org_destinations.update_destination(dest, name="renamed", event_types=[ORG_TYPE, "ticket.refunded"])
    dest.refresh_from_db()
    assert dest.attendee_names_enabled_at == stamp


@pytest.mark.usefixtures("names_settings")
def test_enable_by_admin_does_not_back_fill(organization: Organization) -> None:
    dest = _create(organization, include_attendee_names=True, accept_attendee_names_terms_version=NAMES_TERMS)
    destination_service.disable_by_admin(dest)
    registered = timezone.now()  # a ticket is created while the admin lock hides the notice
    assert destination_service.enable_by_admin(dest) is destination_service.AdminEnableResult.ENABLED
    dest.refresh_from_db()
    assert dest.enabled is True
    assert may_share_attendee_name(dest, _payload_for(dest, registered)) is False
    assert may_share_attendee_name(dest, _payload_for(dest, timezone.now())) is True


@pytest.mark.usefixtures("names_settings")
def test_enable_restamping_keeps_the_stamp_of_a_destination_that_counted(organization: Organization) -> None:
    dest = _create(organization, include_attendee_names=True, accept_attendee_names_terms_version=NAMES_TERMS)
    stamp = dest.attendee_names_enabled_at
    destination_service.enable_restamping(dest)
    dest.refresh_from_db()
    assert dest.attendee_names_enabled_at == stamp


@pytest.mark.usefixtures("names_settings")
def test_the_opt_in_stamp_is_not_earlier_than_the_credential_check(organization: Organization) -> None:
    checked: list[datetime.datetime] = []
    with patch(
        "webhooks.service.destinations.validate_pushover_credentials",
        side_effect=lambda *_a, **_k: checked.append(timezone.now()),
    ):
        dest = org_destinations.create_destination(
            organization,
            name="p",
            provider=Destination.Provider.PUSHOVER,
            event_types=[ORG_TYPE],
            credentials=dict(PUSHOVER_CREDS),
            include_attendee_names=True,
            accept_attendee_names_terms_version=NAMES_TERMS,
        )
        created_stamp = dest.attendee_names_enabled_at
        checked.clear()
        org_destinations.update_destination(
            dest,
            credentials={"app_token": "b" * 30},
            include_attendee_names=True,
            accept_attendee_names_terms_version=NAMES_TERMS,
        )
    assert created_stamp is not None and checked
    assert dest.attendee_names_enabled_at is not None and dest.attendee_names_enabled_at >= checked[0]


@pytest.mark.usefixtures("names_settings")
def test_update_restamps_when_the_in_memory_copy_is_stale(organization: Organization) -> None:
    dest = _create(organization, include_attendee_names=True, accept_attendee_names_terms_version=NAMES_TERMS)
    stale = Destination.objects.get(pk=dest.pk)  # counts for the notice
    Destination.objects.filter(pk=dest.pk).update(event_types=[NOT_NAME_BEARING])  # no longer counts
    registered = timezone.now()

    org_destinations.update_destination(stale, event_types=[ORG_TYPE])

    stale.refresh_from_db()
    assert stale.attendee_names_enabled_at is not None and stale.attendee_names_enabled_at > registered
    assert may_share_attendee_name(stale, _payload_for(stale, registered)) is False


# --- generic provider: secret, rotation, target check, flag ---------------------------------------------------

GENERIC_URL = "https://hooks.example.com/in/abc"
GENERIC_URL_2 = "https://hooks.example.com/in/def"


@pytest.fixture
def generic_on(settings: t.Any) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True


@pytest.fixture(autouse=True)
def _resolve_ok() -> t.Iterator[MagicMock]:
    """Do not touch DNS: the save-time target check is a mock unless a test sets its own."""
    with patch("webhooks.service.destinations.resolve_target") as mock:
        yield mock


def _create_generic(organization: Organization, **kwargs: t.Any) -> Destination:
    fields: dict[str, t.Any] = {"provider": Destination.Provider.GENERIC, "credentials": {"url": GENERIC_URL}}
    fields.update(kwargs)
    return _create(organization, **fields)


@pytest.mark.usefixtures("generic_on")
def test_create_generic_makes_the_secret_on_the_server(organization: Organization) -> None:
    supplied = "whsec_" + base64.b64encode(b"u" * 32).decode()

    dest = _create_generic(organization, credentials={"url": GENERIC_URL, "secret": supplied})

    stored = dest.get_credentials()
    assert stored["secret"] != supplied
    assert org_destinations.created_secret(dest) == stored["secret"]
    assert (stored["previous_secret"], stored["previous_valid_until"]) == (None, None)
    assert dest.target_hint == "hooks.example.com"
    assert org_destinations.created_secret(_create(organization)) is None


def test_create_generic_is_404_while_the_flag_is_off(organization: Organization) -> None:
    with pytest.raises(Http404):
        _create_generic(organization)
    assert not organization.webhook_destinations.exists()


@pytest.mark.usefixtures("generic_on")
def test_create_generic_refuses_a_private_or_unresolvable_target(
    organization: Organization, _resolve_ok: MagicMock
) -> None:
    for error in (BlockedTargetError("x"), UnresolvableHostError("y")):
        _resolve_ok.side_effect = error
        with pytest.raises(InvalidCredentialsError) as exc:
            _create_generic(organization)
        assert "hooks.example.com" not in str(exc.value)
    assert not organization.webhook_destinations.exists()


@pytest.mark.usefixtures("generic_on")
def test_save_time_target_check_uses_the_default_policy(organization: Organization, _resolve_ok: MagicMock) -> None:
    _create_generic(organization)
    _resolve_ok.assert_called_once_with(GENERIC_URL)  # allow_private stays False


@pytest.mark.usefixtures("generic_on")
def test_save_time_target_check_runs_for_real_on_loopback(organization: Organization) -> None:
    from common.safe_http import resolve_target as real_resolve  # noqa: PLC0415

    with patch("webhooks.service.destinations.resolve_target", side_effect=real_resolve):
        with pytest.raises(InvalidCredentialsError):
            _create_generic(organization, credentials={"url": "https://127.0.0.1/x"})


@pytest.mark.usefixtures("generic_on")
def test_update_keeps_the_secret_and_ignores_server_keys(organization: Organization, _resolve_ok: MagicMock) -> None:
    dest = _create_generic(organization)
    before = dest.get_credentials()["secret"]
    forged = "whsec_" + base64.b64encode(b"f" * 32).decode()

    changed = org_destinations.update_destination(
        dest,
        credentials={
            "url": GENERIC_URL_2,
            "secret": forged,
            "previous_secret": forged,
            "previous_valid_until": (timezone.now() + datetime.timedelta(days=1)).isoformat(),
        },
        provider="generic",
    )

    dest.refresh_from_db()
    stored = dest.get_credentials()
    assert changed is True
    assert (stored["url"], stored["secret"]) == (GENERIC_URL_2, before)
    assert (stored["previous_secret"], stored["previous_valid_until"]) == (None, None)
    assert _resolve_ok.call_args.args == (GENERIC_URL_2,)


@pytest.mark.usefixtures("generic_on")
def test_update_without_url_change_skips_the_dns_check(organization: Organization, _resolve_ok: MagicMock) -> None:
    dest = _create_generic(organization)
    _resolve_ok.reset_mock()
    assert org_destinations.update_destination(dest, credentials={"url": GENERIC_URL}, provider="generic") is False
    _resolve_ok.assert_not_called()


@pytest.mark.usefixtures("generic_on")
def test_rotate_secret(organization: Organization, django_user_model: t.Any) -> None:
    dest = _create_generic(organization)
    old = dest.get_credentials()["secret"]
    actor = organization.owner
    with freeze_time("2026-12-04T12:00:00+00:00"):
        new = org_destinations.rotate_secret(dest, actor)

    stored = Destination.objects.get(pk=dest.pk).get_credentials()
    assert new == stored["secret"] != old
    assert stored["previous_secret"] == old
    assert stored["previous_valid_until"] == "2026-12-05T12:00:00+00:00"
    latest = Destination.history.filter(id=dest.id).order_by("-history_id").first()  # history_date is frozen
    assert latest is not None
    assert latest.history_change_reason == "secret rotated"
    dump = " ".join(str(row.__dict__) for row in Destination.history.filter(id=dest.id))
    assert old not in dump
    assert new not in dump


@pytest.mark.usefixtures("generic_on")
def test_second_rotation_keeps_only_one_previous_secret(organization: Organization) -> None:
    dest = _create_generic(organization)
    first = dest.get_credentials()["secret"]
    second = org_destinations.rotate_secret(dest, None)
    third = org_destinations.rotate_secret(dest, None)

    stored = Destination.objects.get(pk=dest.pk).get_credentials()
    assert (stored["secret"], stored["previous_secret"]) == (third, second)
    assert first not in json.dumps(stored)


@pytest.mark.usefixtures("generic_on")
def test_rotate_reads_the_locked_row(organization: Organization) -> None:
    """A stale in-memory instance cannot undo a change that was saved in between."""
    dest = _create_generic(organization)
    stale = Destination.objects.get(pk=dest.pk)
    mid = org_destinations.rotate_secret(Destination.objects.get(pk=dest.pk), None)

    final = org_destinations.rotate_secret(stale, None)

    stored = Destination.objects.get(pk=dest.pk).get_credentials()
    assert (stored["secret"], stored["previous_secret"]) == (final, mid)


def test_rotate_refuses_another_provider(organization: Organization) -> None:
    with pytest.raises(ProviderMismatchError):
        org_destinations.rotate_secret(_create(organization), None)


@pytest.mark.usefixtures("generic_on")
def test_rotate_refuses_an_admin_disabled_destination(organization: Organization) -> None:
    dest = _create_generic(organization)
    destination_service.disable_by_admin(dest)
    before = Destination.objects.get(pk=dest.pk).get_credentials()
    with pytest.raises(DisabledByOperatorError):
        org_destinations.rotate_secret(dest, None)
    assert Destination.objects.get(pk=dest.pk).get_credentials() == before


@pytest.mark.usefixtures("generic_on")
def test_url_patch_racing_a_rotation_cannot_bring_the_old_secret_back(organization: Organization) -> None:
    """The PATCH merges over a snapshot. A rotation commits before the locked comparison: 409, secret survives."""
    dest = _create_generic(organization)
    rotated: list[str] = []
    real_apply = org_destinations._apply_credentials

    def apply_then_rotate(destination: Destination, credentials: dict[str, t.Any], **kwargs: t.Any) -> None:
        real_apply(destination, credentials, **kwargs)  # The merge is done on the old secret.
        rotated.append(org_destinations.rotate_secret(Destination.objects.get(pk=dest.pk), None))

    with patch.object(org_destinations, "_apply_credentials", apply_then_rotate):
        with pytest.raises(DestinationChangedError):
            org_destinations.update_destination(dest, credentials={"url": GENERIC_URL_2}, provider="generic")

    stored = Destination.objects.get(pk=dest.pk).get_credentials()
    assert stored["secret"] == rotated[0]
    assert stored["url"] == GENERIC_URL


@pytest.mark.usefixtures("generic_on")
def test_expired_previous_secret_is_dropped_on_the_next_write(organization: Organization) -> None:
    dest = _create_generic(organization)
    org_destinations.rotate_secret(dest, None)
    with freeze_time(timezone.now() + datetime.timedelta(days=2)):
        dest = Destination.objects.get(pk=dest.pk)
        org_destinations.update_destination(dest, credentials={"url": GENERIC_URL_2}, provider="generic")
    stored = Destination.objects.get(pk=dest.pk).get_credentials()
    assert (stored["previous_secret"], stored["previous_valid_until"]) == (None, None)


@pytest.mark.usefixtures("generic_on")
def test_credential_edit_inside_the_window_keeps_the_previous_secret(organization: Organization) -> None:
    dest = _create_generic(organization)
    org_destinations.rotate_secret(dest, None)
    dest = Destination.objects.get(pk=dest.pk)
    org_destinations.update_destination(dest, credentials={"url": GENERIC_URL_2}, provider="generic")
    assert Destination.objects.get(pk=dest.pk).get_credentials()["previous_secret"] is not None


@pytest.mark.usefixtures("generic_on")
def test_rotation_tells_the_owner_without_the_secret(organization: Organization) -> None:
    dest = _create_generic(organization)
    with patch("webhooks.service.org_destinations.notify_destination_changed") as notify:
        secret = org_destinations.rotate_secret(dest, None)
    notify.assert_called_once_with(dest, "secret_rotated")
    assert secret not in str(notify.mock_calls)


@pytest.mark.usefixtures("generic_on")
def test_rotation_log_has_ids_only(organization: Organization) -> None:
    dest = _create_generic(organization)
    with patch("webhooks.service.org_destinations.logger") as log:
        secret = org_destinations.rotate_secret(dest, organization.owner)
    log.info.assert_called_once_with(
        "webhooks_secret_rotated", destination_id=str(dest.pk), actor_id=str(organization.owner.pk)
    )
    assert secret not in str(log.mock_calls)


def _org_destination(organization: Organization, **kwargs: t.Any) -> Destination:
    return make_destination(scope=Destination.Scope.ORGANIZATION, organization=organization, **kwargs)


def test_disable_for_ownership_transfer_disables_and_skips_open_deliveries(organization: Organization) -> None:
    first = _org_destination(organization, name="one")
    second = _org_destination(organization, name="two")
    delivery = make_delivery(first)

    assert org_destinations.disable_for_ownership_transfer(organization) == 2

    for dest in (first, second):
        dest.refresh_from_db()
        assert dest.enabled is False
        assert dest.disabled_reason == destination_service.DISABLED_BY_OWNERSHIP_TRANSFER
    delivery.refresh_from_db()
    assert delivery.status == Delivery.Status.SKIPPED


def test_disable_for_ownership_transfer_marks_disabled_ones_keeps_reasons_and_is_idempotent(
    organization: Organization,
) -> None:
    by_admin = _org_destination(organization, name="admin")
    by_org = _org_destination(organization, name="org")
    live = _org_destination(organization, name="live")
    destination_service.set_enabled(by_admin, False, reason=destination_service.DISABLED_BY_ADMIN)
    destination_service.set_enabled(by_org, False, reason=destination_service.DISABLED_BY_ORGANIZATION)

    assert org_destinations.disable_for_ownership_transfer(organization) == 1
    assert org_destinations.disable_for_ownership_transfer(organization) == 0

    by_admin.refresh_from_db()
    by_org.refresh_from_db()
    live.refresh_from_db()
    assert by_admin.disabled_reason == destination_service.DISABLED_BY_ADMIN
    assert by_org.disabled_reason == destination_service.DISABLED_BY_ORGANIZATION  # Reason kept, marker set, no notice.
    assert by_org.owner_review_required is True
    assert by_admin.owner_review_required is True
    assert by_org.enabled is False
    assert live.disabled_reason == destination_service.DISABLED_BY_OWNERSHIP_TRANSFER


def test_disable_for_ownership_transfer_leaves_operator_and_other_org_destinations(organization: Organization) -> None:
    operator = make_destination()
    other_org = Organization.objects.create(name="Other", slug="other", owner=organization.owner)
    other = _org_destination(other_org)

    assert org_destinations.disable_for_ownership_transfer(organization) == 0

    for dest in (operator, other):
        dest.refresh_from_db()
        assert dest.enabled is True


def test_update_generic_is_404_while_the_flag_is_off(organization: Organization, settings: t.Any) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True
    dest = _create_generic(organization)
    settings.WEBHOOKS_GENERIC_ENABLED = False

    with pytest.raises(Http404):
        org_destinations.update_destination(dest, name="Renamed")
    assert Destination.objects.get(pk=dest.pk).name == "n"


def test_rotate_secret_is_404_while_the_flag_is_off(organization: Organization, settings: t.Any) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True
    dest = _create_generic(organization)
    before = Destination.objects.get(pk=dest.pk).get_credentials()
    settings.WEBHOOKS_GENERIC_ENABLED = False

    with pytest.raises(Http404):
        org_destinations.rotate_secret(dest, organization.owner)
    assert Destination.objects.get(pk=dest.pk).get_credentials() == before


@pytest.mark.parametrize("call", ["enable", "test"])
def test_enable_and_test_generic_are_404_while_the_flag_is_off(
    organization: Organization, settings: t.Any, call: str
) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True
    dest = _create_generic(organization)
    org_destinations.disable_destination(dest)
    settings.WEBHOOKS_GENERIC_ENABLED = False

    with patch.object(org_destinations, "send_test") as send:
        with pytest.raises(Http404):
            if call == "enable":
                org_destinations.enable_destination(dest)
            else:
                org_destinations.test_destination(dest)
    send.assert_not_called()
    assert Destination.objects.get(pk=dest.pk).enabled is False


def test_transfer_disables_a_hidden_generic_destination_without_a_notice(
    organization: Organization, settings: t.Any
) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True
    dest = _create_generic(organization)
    settings.WEBHOOKS_GENERIC_ENABLED = False

    with patch.object(org_destinations, "notify_destination_disabled") as notify:
        assert org_destinations.disable_for_ownership_transfer(organization) == 1
    notify.assert_not_called()
    assert Destination.objects.get(pk=dest.pk).enabled is False


def test_create_tells_the_current_owner_when_the_owner_changed_meanwhile(
    organization: Organization, django_user_model: type[RevelUser]
) -> None:
    """A create that read the organization before a transfer committed notifies the new owner, not the old one."""
    stale = Organization.objects.get(pk=organization.pk)
    new_owner = django_user_model.objects.create_user(username="new_owner", email="new@example.com", password="x")
    Organization.objects.filter(pk=organization.pk).update(owner=new_owner)

    with patch("webhooks.service.org_destinations.notify_destination_changed") as notify:
        dest = _create(stale)
    notify.assert_called_once()
    assert notify.call_args.args[0].organization.owner_id == new_owner.pk
    assert dest.organization_id == organization.pk


def test_after_a_transfer_only_the_owner_can_enable(
    organization: Organization, django_user_model: type[RevelUser]
) -> None:
    dest = _org_destination(organization)
    org_destinations.disable_for_ownership_transfer(organization)
    staff = django_user_model.objects.create_user(username="wh_staff2", email="s2@example.com", password="x")

    for actor in (staff, None):
        with pytest.raises(OwnerReviewRequiredError):
            org_destinations.enable_destination(Destination.objects.get(pk=dest.pk), actor)
        assert Destination.objects.get(pk=dest.pk).enabled is False

    org_destinations.enable_destination(Destination.objects.get(pk=dest.pk), organization.owner)
    dest.refresh_from_db()
    assert dest.enabled is True
    assert dest.disabled_reason == ""
    # After the owner's review the usual staff rules apply again.
    org_destinations.disable_destination(dest)
    org_destinations.enable_destination(Destination.objects.get(pk=dest.pk), staff)
    assert Destination.objects.get(pk=dest.pk).enabled is True


@pytest.mark.usefixtures("generic_on")
def test_rotate_under_owner_review_is_for_the_owner_only(
    organization: Organization, django_user_model: type[RevelUser]
) -> None:
    dest = _create_generic(organization)
    org_destinations.disable_for_ownership_transfer(organization)
    staff = django_user_model.objects.create_user(username="wh_staff3", email="s3@example.com", password="x")
    before = Destination.objects.get(pk=dest.pk).get_credentials()["secret"]

    with pytest.raises(OwnerReviewRequiredError):
        org_destinations.rotate_secret(Destination.objects.get(pk=dest.pk), staff)
    assert Destination.objects.get(pk=dest.pk).get_credentials()["secret"] == before

    new = org_destinations.rotate_secret(Destination.objects.get(pk=dest.pk), organization.owner)
    assert Destination.objects.get(pk=dest.pk).get_credentials()["secret"] == new


def test_update_rechecks_the_owner_review_on_the_locked_row(
    organization: Organization, django_user_model: type[RevelUser]
) -> None:
    """A transfer that commits after the caller read the row still stops a staff change (no credentials)."""
    dest = _org_destination(organization, name="before")
    stale = Destination.objects.get(pk=dest.pk)
    org_destinations.disable_for_ownership_transfer(organization)
    staff = django_user_model.objects.create_user(username="wh_staff4", email="s4@example.com", password="x")

    with pytest.raises(OwnerReviewRequiredError):
        org_destinations.update_destination(stale, name="after", actor=staff)
    assert Destination.objects.get(pk=dest.pk).name == "before"


def test_staff_patch_under_owner_review_is_403_before_validation(
    organization: Organization, django_user_model: type[RevelUser]
) -> None:
    dest = _org_destination(organization)
    org_destinations.disable_for_ownership_transfer(organization)
    staff = django_user_model.objects.create_user(username="wh_staff5", email="s5@example.com", password="x")

    with pytest.raises(OwnerReviewRequiredError):
        org_destinations.update_destination(Destination.objects.get(pk=dest.pk), event_types=["bogus"], actor=staff)


def test_a_destination_deleted_meanwhile_is_404(organization: Organization) -> None:
    stale = _org_destination(organization)
    Destination.objects.filter(pk=stale.pk).delete()

    with pytest.raises(Http404):
        org_destinations.enable_destination(stale, organization.owner)


@pytest.mark.usefixtures("generic_on")
@pytest.mark.parametrize("call", ["update", "rotate", "disable"])
def test_writes_to_a_destination_deleted_meanwhile_are_404(organization: Organization, call: str) -> None:
    stale = _create_generic(organization)
    Destination.objects.filter(pk=stale.pk).delete()

    with pytest.raises(Http404):
        if call == "update":
            org_destinations.update_destination(stale, name="x", actor=organization.owner)
        elif call == "rotate":
            org_destinations.rotate_secret(stale, organization.owner)
        else:
            org_destinations.disable_destination(stale)
