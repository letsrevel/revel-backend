"""Tests for the webhook destination admin and its services."""

import typing as t
from datetime import timedelta
from html import unescape as html_unescape
from unittest.mock import patch

import pytest
from django import forms
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import RequestFactory, override_settings
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from common.models import SiteSettings
from common.safe_http import SafeNetworkError
from events.models import Organization
from notifications.enums import NotificationType
from webhooks.admin import (
    CLEAR_THREAD_FIELD,
    CREDENTIAL_FIELDS,
    PROVIDER_FIELDS,
    DestinationAdmin,
    DestinationAdminForm,
)
from webhooks.models import Delivery, Destination
from webhooks.service import destinations as destination_service
from webhooks.service.test_send import send_test
from webhooks.tests.helpers import SECRET, URL, make_delivery, make_destination, response
from webhooks.types import InvalidCredentialsError

pytestmark = pytest.mark.django_db

NO_MANIFEST_STORAGE = override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
NEW_URL = "https://discord.com/api/webhooks/777/NEWSECRETtoken9"
SLACK_URL = "https://hooks.slack.com/services/T1/B2/SLACKsecret1"
NEW_SLACK_URL = "https://hooks.slack.com/services/T1/B2/NEWtoken9999"
APP_TOKEN = "a" * 30
USER_KEY = "u" * 30
OTHER_KEY = "v" * 30
CHANGELIST = "admin:webhooks_destination_changelist"
CHANGE = "admin:webhooks_destination_change"


def mk(**kwargs: t.Any) -> Destination:
    """A destination that subscribes to a type the admin form offers."""
    kwargs.setdefault("event_types", ["user.registered"])
    return make_destination(**kwargs)


@pytest.fixture
def admin_client(client: Client, superuser: RevelUser) -> Client:
    client.force_login(superuser)
    return client


def _staff(revel_user_factory: t.Any, *codenames: str) -> RevelUser:
    user = revel_user_factory(is_staff=True)
    user.user_permissions.set(Permission.objects.filter(content_type__app_label="webhooks", codename__in=codenames))
    return t.cast(RevelUser, user)


def _form(destination: Destination, **overrides: t.Any) -> dict[str, t.Any]:
    data: dict[str, t.Any] = {
        "name": destination.name,
        "provider": destination.provider,
        "enabled": "on" if destination.enabled else "",
        "event_types": list(destination.event_types),
        "summary_cadence": destination.summary_cadence,
        "summary_hour": destination.summary_hour,
        "timezone": destination.timezone,
        "send_empty_summary": "",
        "include_pii": "",
    }
    # The values of the GET, which the edit guard compares with the stored ones (EditGuardForm).
    initial = {
        f"initial-{name}": value
        for name, value in data.items()
        if name not in {"enabled", "send_empty_summary", "include_pii"}
    }
    for name in ("enabled", "send_empty_summary", "include_pii"):
        initial[f"initial-{name}"] = str(getattr(destination, name))
    data = {**initial, **data, **overrides}
    return {k: v for k, v in data.items() if v != ""}


def _post(client: Client, destination: Destination, **overrides: t.Any) -> t.Any:
    return client.post(reverse(CHANGE, args=[destination.pk]), _form(destination, **overrides))


class TestFormWidgets:
    def test_secret_widgets_never_render_a_value(self) -> None:
        fields = DestinationAdminForm().fields
        for name in ("discord_url", "pushover_app_token", "pushover_user_key", "slack_url"):
            widget = fields[name].widget
            assert widget.render_value is False, name
            assert SECRET not in widget.render(name, SECRET), name

    def test_conditional_fields_cover_every_credential_field(self) -> None:
        conditions = DestinationAdmin.conditional_fields
        assert set(conditions) == set(CREDENTIAL_FIELDS)
        for provider, names in PROVIDER_FIELDS.items():
            for name in names:
                assert conditions[name] == f"provider === '{provider.value}'", name
        assert conditions[CLEAR_THREAD_FIELD] == "provider === 'discord'"

    @NO_MANIFEST_STORAGE
    def test_add_page_shows_each_provider_condition(self, admin_client: Client) -> None:
        html = html_unescape(admin_client.get(reverse("admin:webhooks_destination_add")).content.decode())
        for provider in PROVIDER_FIELDS:
            assert f"provider === '{provider.value}'" in html

    def test_generic_is_not_an_admin_choice(self) -> None:
        """Generic is for organizations. The add form never offers it (and no credential field exists for it)."""
        form = DestinationAdminForm()
        choices = t.cast(t.Iterable[tuple[str, str]], t.cast(forms.ChoiceField, form.fields["provider"]).choices)
        assert Destination.Provider.GENERIC not in {value for value, _label in choices}
        assert Destination.Provider.GENERIC not in PROVIDER_FIELDS

    @NO_MANIFEST_STORAGE
    def test_provider_is_fixed_after_creation(self, admin_client: Client) -> None:
        dest = mk()
        assert DestinationAdminForm(instance=dest).fields["provider"].disabled
        assert _post(admin_client, dest, provider="pushover", name="renamed").status_code == 302
        dest.refresh_from_db()
        assert dest.provider == Destination.Provider.DISCORD
        assert dest.name == "renamed"


class TestPages:
    @NO_MANIFEST_STORAGE
    def test_pages_never_show_credentials(self, admin_client: Client) -> None:
        dest = mk(target_hint="discord.com …oken")
        dest.target_hint = "hint-shown-here"
        dest.save()
        add = admin_client.get(reverse("admin:webhooks_destination_add")).content.decode()
        change = admin_client.get(reverse(CHANGE, args=[dest.pk])).content.decode()
        listing = admin_client.get(reverse(CHANGELIST)).content.decode()
        for html in (add, change, listing):
            assert SECRET not in html
            assert URL not in html
        assert "hint-shown-here" in change
        assert "hint-shown-here" in listing

    @NO_MANIFEST_STORAGE
    def test_recent_deliveries_shown_without_payload(self, admin_client: Client) -> None:
        dest = mk()
        make_delivery(dest, message="PAYLOADTEXT", error_class="http_500", last_status=500)
        html = admin_client.get(reverse(CHANGE, args=[dest.pk])).content.decode()
        assert "test.ping" in html
        assert "http_500" in html
        assert "PAYLOADTEXT" not in html

    @NO_MANIFEST_STORAGE
    def test_site_settings_hides_notify_fields(self, admin_client: Client) -> None:
        SiteSettings.get_solo()
        html = admin_client.get(reverse("admin:common_sitesettings_change")).content.decode()
        assert "notify_user_joined" not in html
        assert "notify_guest_user_joined" not in html
        assert "notify_organization_created" not in html
        assert "live_emails" in html


class TestCredentialEditing:
    @NO_MANIFEST_STORAGE
    def test_blank_credentials_keep_stored(self, admin_client: Client) -> None:
        dest = mk(target_hint="keep")
        res = _post(admin_client, dest, name="renamed")
        assert res.status_code == 302
        dest.refresh_from_db()
        assert dest.name == "renamed"
        assert dest.get_credentials()["url"] == URL
        assert dest.target_hint == "keep"  # A name edit saves no credential field, so the hint stays as stored.

    @NO_MANIFEST_STORAGE
    def test_new_discord_url_replaces_and_updates_hint(self, admin_client: Client) -> None:
        dest = mk()
        res = _post(admin_client, dest, discord_url=NEW_URL)
        assert res.status_code == 302
        dest.refresh_from_db()
        assert dest.get_credentials()["url"] == NEW_URL
        assert dest.target_hint.endswith("ken9")

    @NO_MANIFEST_STORAGE
    def test_slack_url_round_trip(self, admin_client: Client) -> None:
        dest = make_destination(provider=Destination.Provider.SLACK, event_types=["user.registered"], name="slack-dest")
        dest.set_credentials({"url": SLACK_URL})
        dest.save()
        html = admin_client.get(reverse(CHANGE, args=[dest.pk])).content.decode()
        assert "SLACKsecret" not in html
        assert _post(admin_client, dest, name="renamed").status_code == 302  # blank keeps the stored URL
        dest.refresh_from_db()
        assert dest.get_credentials()["url"] == SLACK_URL
        assert _post(admin_client, dest, slack_url=NEW_SLACK_URL).status_code == 302
        dest.refresh_from_db()
        assert dest.get_credentials()["url"] == NEW_SLACK_URL
        assert dest.target_hint == "hooks.slack.com …9999"

    @NO_MANIFEST_STORAGE
    def test_invalid_discord_url_is_form_error_and_stores_nothing(self, admin_client: Client) -> None:
        dest = mk()
        res = _post(admin_client, dest, discord_url="https://evil.example/api/webhooks/1/abc")
        assert res.status_code == 200
        assert "Invalid Discord credentials" in res.content.decode()
        assert "evil.example" not in res.content.decode()
        dest.refresh_from_db()
        assert dest.get_credentials()["url"] == URL

    @NO_MANIFEST_STORAGE
    def test_invalid_timezone_is_form_error(self, admin_client: Client) -> None:
        """gen-3: a bad time zone would make every summary run fail for the destination."""
        dest = mk()
        res = _post(admin_client, dest, timezone="Mars/Olympus")
        assert res.status_code == 200
        assert "Enter a valid IANA time zone" in res.content.decode()
        dest.refresh_from_db()
        assert dest.timezone != "Mars/Olympus"

    @NO_MANIFEST_STORAGE
    def test_clear_thread_id(self, admin_client: Client) -> None:
        """gen-10: an empty thread id keeps the stored one, so the checkbox is the only way to clear it."""
        dest = mk()
        dest.set_credentials({"url": URL, "thread_id": "99"})
        dest.save()
        assert _post(admin_client, dest).status_code == 302
        dest.refresh_from_db()
        assert dest.get_credentials()["thread_id"] == "99"

        assert _post(admin_client, dest, discord_clear_thread_id="on").status_code == 302
        dest.refresh_from_db()
        assert dest.get_credentials() == {"url": URL, "thread_id": None}

    @NO_MANIFEST_STORAGE
    def test_clear_thread_id_and_a_new_one_is_form_error(self, admin_client: Client) -> None:
        """A new thread id with the clear box ticked is ambiguous: refuse it, do not drop the new id silently."""
        dest = mk()
        dest.set_credentials({"url": URL, "thread_id": "99"})
        dest.save()
        res = _post(admin_client, dest, discord_clear_thread_id="on", discord_thread_id="123")
        assert res.status_code == 200
        assert "Enter a new thread id or clear it, not both." in res.content.decode()
        dest.refresh_from_db()
        assert dest.get_credentials()["thread_id"] == "99"

    @NO_MANIFEST_STORAGE
    def test_create_requires_credentials(self, admin_client: Client) -> None:
        data = {"name": "n", "provider": "discord", "summary_cadence": "off", "summary_hour": 8, "timezone": "UTC"}
        res = admin_client.post(reverse("admin:webhooks_destination_add"), data)
        assert res.status_code == 200
        assert not Destination.objects.exists()

    @NO_MANIFEST_STORAGE
    def test_create_forces_operator_scope(self, admin_client: Client) -> None:
        data = {
            "name": "n",
            "provider": "discord",
            "discord_url": NEW_URL,
            "event_types": ["user.registered"],
            "summary_cadence": "off",
            "summary_hour": 8,
            "timezone": "UTC",
            "enabled": "on",
        }
        res = admin_client.post(reverse("admin:webhooks_destination_add"), data)
        assert res.status_code == 302
        dest = Destination.objects.get()
        assert dest.scope == Destination.Scope.OPERATOR
        assert dest.organization is None
        assert dest.event_types == ["user.registered"]

    @NO_MANIFEST_STORAGE
    def test_pushover_online_check_only_when_tokens_change(self, admin_client: Client) -> None:
        dest = mk(provider="pushover")
        dest.set_credentials({"app_token": APP_TOKEN, "user_key": USER_KEY, "priority": 0})
        dest.save()
        with patch("webhooks.service.destinations.validate_pushover_credentials") as check:
            res = _post(admin_client, dest, pushover_priority="1")
            assert res.status_code == 302
            check.assert_not_called()
            res = _post(admin_client, dest, pushover_user_key=OTHER_KEY)
            assert res.status_code == 302
            check.assert_called_once()
        dest.refresh_from_db()
        assert dest.get_credentials() == {"app_token": APP_TOKEN, "user_key": OTHER_KEY, "priority": 1}
        assert dest.target_hint.endswith("vvvv")

    @NO_MANIFEST_STORAGE
    def test_pushover_unreachable_is_form_error(self, admin_client: Client) -> None:
        dest = mk(provider="pushover")
        dest.set_credentials({"app_token": APP_TOKEN, "user_key": USER_KEY, "priority": 0})
        dest.save()
        with patch("webhooks.service.destinations.validate_pushover_credentials", side_effect=SafeNetworkError("x")):
            res = _post(admin_client, dest, pushover_user_key=OTHER_KEY)
        assert res.status_code == 200
        assert "Could not reach Pushover to validate the credentials (SafeNetworkError)" in res.content.decode()
        dest.refresh_from_db()
        assert dest.get_credentials()["user_key"] == USER_KEY


class TestEnableDisable:
    def test_set_enabled_service(self) -> None:
        dest = mk()
        pending = make_delivery(dest)
        done = make_delivery(dest, message="b", status=Delivery.Status.SUCCEEDED)
        destination_service.set_enabled(dest, False)
        dest.refresh_from_db()
        pending.refresh_from_db()
        done.refresh_from_db()
        assert not dest.enabled
        assert dest.disabled_reason == "disabled by an admin"
        assert pending.status == Delivery.Status.SKIPPED
        assert done.status == Delivery.Status.SUCCEEDED
        dest.consecutive_failures = 4
        dest.first_failure_at = timezone.now()
        dest.paused_until = timezone.now()
        dest.save()
        destination_service.set_enabled(dest, True)
        dest = Destination.objects.get(pk=dest.pk)  # a fresh object resets mypy's narrowing
        assert dest.enabled
        assert (dest.consecutive_failures, dest.first_failure_at, dest.paused_until) == (0, None, None)
        assert dest.disabled_reason == ""
        pending.refresh_from_db()
        assert pending.status == Delivery.Status.SKIPPED  # no replay
        assert dest.history.count() >= 3

    @NO_MANIFEST_STORAGE
    def test_actions(self, admin_client: Client) -> None:
        dest = mk()
        pending = make_delivery(dest)
        url = reverse(CHANGELIST)
        res = admin_client.post(
            url, {"action": "disable_destinations", "_selected_action": [str(dest.pk)]}, follow=True
        )
        assert "1 destinations disabled." in res.content.decode()
        dest.refresh_from_db()
        pending.refresh_from_db()
        assert not dest.enabled
        assert pending.status == Delivery.Status.SKIPPED
        Destination.objects.filter(pk=dest.pk).update(consecutive_failures=5)
        admin_client.post(url, {"action": "enable_destinations", "_selected_action": [str(dest.pk)]})
        dest = Destination.objects.get(pk=dest.pk)  # a fresh object resets mypy's narrowing
        assert dest.enabled
        assert dest.consecutive_failures == 0

    @NO_MANIFEST_STORAGE
    def test_superuser_disable_action_on_org_destination(
        self, admin_client: Client, organization: Organization
    ) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization)
        pending = make_delivery(org)
        res = admin_client.post(
            reverse(CHANGELIST), {"action": "disable_destinations", "_selected_action": [str(org.pk)]}, follow=True
        )
        assert "1 destinations disabled." in res.content.decode()
        org.refresh_from_db()
        pending.refresh_from_db()
        assert not org.enabled
        assert pending.status == Delivery.Status.SKIPPED

    @NO_MANIFEST_STORAGE
    def test_disable_action_notifies_the_owner_once(
        self, admin_client: Client, organization: Organization, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization)
        operator = mk()
        data = {"action": "disable_destinations", "_selected_action": [str(org.pk), str(operator.pk)]}
        with patch("notifications.service.notification_helpers.notify_org_staff") as notify:
            with django_capture_on_commit_callbacks(execute=True):
                admin_client.post(reverse(CHANGELIST), data)
            # Already locked by an admin: no second notice. The operator destination never notifies.
            with django_capture_on_commit_callbacks(execute=True):
                admin_client.post(reverse(CHANGELIST), data)
        org.refresh_from_db()
        assert org.disabled_reason == destination_service.DISABLED_BY_ADMIN
        assert notify.call_count == 1
        kwargs = notify.call_args.kwargs
        assert kwargs["notification_type"] == NotificationType.WEBHOOK_DESTINATION_DISABLED
        assert kwargs["recipients"] == [organization.owner]
        assert kwargs["context"]["reason_code"] == "other"

    @NO_MANIFEST_STORAGE
    def test_enable_action_lifts_only_the_admin_lock_on_org_destinations(
        self, admin_client: Client, organization: Organization
    ) -> None:
        by_admin = mk(
            scope=Destination.Scope.ORGANIZATION,
            organization=organization,
            enabled=False,
            disabled_reason=destination_service.DISABLED_BY_ADMIN,
        )
        by_org = mk(
            scope=Destination.Scope.ORGANIZATION,
            organization=organization,
            enabled=False,
            disabled_reason=destination_service.DISABLED_BY_ORGANIZATION,
        )
        selected = [str(by_admin.pk), str(by_org.pk)]
        admin_client.post(reverse(CHANGELIST), {"action": "enable_destinations", "_selected_action": selected})
        by_admin.refresh_from_db()
        by_org.refresh_from_db()
        assert by_admin.enabled
        assert not by_org.enabled

    @NO_MANIFEST_STORAGE
    def test_enable_action_ignores_org_destination(self, admin_client: Client, organization: Organization) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization, enabled=False)
        admin_client.post(reverse(CHANGELIST), {"action": "enable_destinations", "_selected_action": [str(org.pk)]})
        org.refresh_from_db()
        assert not org.enabled

    @NO_MANIFEST_STORAGE
    def test_toggle_in_change_form(self, admin_client: Client) -> None:
        dest = mk(consecutive_failures=3)
        pending = make_delivery(dest)
        _post(admin_client, dest, enabled="")
        dest.refresh_from_db()
        pending.refresh_from_db()
        assert not dest.enabled
        assert pending.status == Delivery.Status.SKIPPED
        _post(admin_client, dest, enabled="on")
        dest = Destination.objects.get(pk=dest.pk)  # a fresh object resets mypy's narrowing
        assert dest.enabled
        assert dest.consecutive_failures == 0

    @NO_MANIFEST_STORAGE
    def test_stale_enabled_does_not_undo_an_engine_disable(self, admin_client: Client) -> None:
        """The page shows the destination enabled; the engine disables it before the save posts."""
        dest = mk(consecutive_failures=0)
        page = _form(dest, name="renamed")  # built from the GET: enabled=on, initial-enabled=True
        Destination.objects.filter(pk=dest.pk).update(enabled=False, disabled_reason="gone", consecutive_failures=15)
        res = admin_client.post(reverse(CHANGE, args=[dest.pk]), page)
        assert res.status_code == 200  # the form comes back with an error
        dest.refresh_from_db()
        assert (dest.enabled, dest.disabled_reason, dest.consecutive_failures, dest.name) == (
            False,
            "gone",
            15,
            "d",
        )


class TestSendTest:
    def test_success_service(self) -> None:
        dest = mk(consecutive_failures=2)
        with patch("webhooks.service.test_send.safe_request", return_value=response(204)) as sr:
            result = send_test(dest)
        assert result.ok
        assert sr.call_args.kwargs["path_pattern"] is not None
        assert not Delivery.objects.exists()
        dest.refresh_from_db()
        assert dest.consecutive_failures == 2

    def test_http_failure_service(self) -> None:
        dest = mk()
        with patch("webhooks.service.test_send.safe_request", return_value=response(500)):
            result = send_test(dest)
        assert (result.ok, result.error_class, result.status) == (False, "http_500", 500)

    def test_bad_credentials_service(self) -> None:
        dest = mk()
        dest.credentials = '{"nope": 1}'
        with patch("webhooks.service.test_send.safe_request") as sr:
            result = send_test(dest)
        assert not result.ok
        assert result.error_class == "KeyError"
        sr.assert_not_called()

    @NO_MANIFEST_STORAGE
    def test_action_success_message(self, admin_client: Client) -> None:
        dest = mk(name="Ops")
        with patch("webhooks.service.test_send.safe_request", return_value=response(204)):
            res = admin_client.post(
                reverse(CHANGELIST), {"action": "send_test_selected", "_selected_action": [str(dest.pk)]}, follow=True
            )
        assert "Test sent to Ops." in res.content.decode()

    @NO_MANIFEST_STORAGE
    def test_detail_action_get_only_confirms(self, admin_client: Client) -> None:
        dest = mk(name="Ops")
        with patch("webhooks.admin.send_test") as send:
            res = admin_client.get(reverse("admin:webhooks_destination_send_test_detail", args=[dest.pk]))
        assert res.status_code == 200
        html = res.content.decode()
        assert 'method="post"' in html
        assert "csrfmiddlewaretoken" in html
        assert "Ops" in html
        send.assert_not_called()

    @NO_MANIFEST_STORAGE
    def test_action_failure_message_has_class_not_url(self, admin_client: Client) -> None:
        dest = mk(name="Ops")
        with patch("webhooks.service.test_send.safe_request", side_effect=SafeNetworkError(URL)):
            res = admin_client.post(
                reverse(CHANGELIST), {"action": "send_test_selected", "_selected_action": [str(dest.pk)]}, follow=True
            )
        html = res.content.decode()
        assert "Test to Ops failed: SafeNetworkError" in html
        assert SECRET not in html
        assert not Delivery.objects.exists()

    @NO_MANIFEST_STORAGE
    def test_detail_action(self, admin_client: Client) -> None:
        dest = mk(name="Ops")
        with patch("webhooks.service.test_send.safe_request", return_value=response(204)) as sr:
            res = admin_client.post(reverse("admin:webhooks_destination_send_test_detail", args=[dest.pk]), follow=True)
        assert sr.called
        assert "Test sent to Ops." in res.content.decode()


class TestApplyCredentials:
    def test_merge_keeps_stored_thread_id(self) -> None:
        dest = mk()
        dest.set_credentials({"url": URL, "thread_id": "99"})
        destination_service.apply_credentials(dest, {"url": NEW_URL, "thread_id": ""})
        assert dest.get_credentials() == {"url": NEW_URL, "thread_id": "99"}

    def test_invalid_raises_and_leaves_destination(self) -> None:
        dest = mk()
        before = dest.credentials
        with pytest.raises(InvalidCredentialsError):
            destination_service.apply_credentials(dest, {"url": "http://discord.com/x"})
        assert dest.credentials == before

    def test_new_destination_pushover_validates_online(self) -> None:
        dest = Destination(provider="pushover", scope="operator", name="p")
        with patch("webhooks.service.destinations.validate_pushover_credentials") as check:
            destination_service.apply_credentials(dest, {"app_token": APP_TOKEN, "user_key": USER_KEY, "priority": 0})
        check.assert_called_once()
        assert dest.get_credentials()["priority"] == 0
        assert dest.target_hint == "pushover …uuuu"


class TestPermissions:
    @NO_MANIFEST_STORAGE
    def test_staff_without_perms_gets_403(self, client: Client, revel_user_factory: t.Any) -> None:
        dest = mk()
        client.force_login(revel_user_factory(is_staff=True))
        assert client.get(reverse(CHANGELIST)).status_code == 403
        assert client.get(reverse(CHANGE, args=[dest.pk])).status_code == 403

    @NO_MANIFEST_STORAGE
    def test_staff_with_perms_sees_operator_only(
        self, client: Client, revel_user_factory: t.Any, organization: Organization
    ) -> None:
        op = mk(name="operator-dest")
        org = mk(name="org-dest", scope=Destination.Scope.ORGANIZATION, organization=organization)
        client.force_login(_staff(revel_user_factory, "view_destination", "change_destination"))
        html = client.get(reverse(CHANGELIST)).content.decode()
        assert "operator-dest" in html
        assert "org-dest" not in html
        assert client.get(reverse(CHANGE, args=[op.pk])).status_code == 200
        assert client.get(reverse(CHANGE, args=[org.pk])).status_code == 302
        res = _post(client, org, name="hacked")
        assert res.status_code == 302
        org.refresh_from_db()
        assert org.name == "org-dest"

    @NO_MANIFEST_STORAGE
    def test_view_only_staff_cannot_change(self, client: Client, revel_user_factory: t.Any) -> None:
        dest = mk()
        client.force_login(_staff(revel_user_factory, "view_destination"))
        assert client.get(reverse(CHANGE, args=[dest.pk])).status_code == 200
        _post(client, dest, name="hacked")
        dest.refresh_from_db()
        assert dest.name == "d"

    @NO_MANIFEST_STORAGE
    def test_view_only_staff_cannot_run_actions(self, client: Client, revel_user_factory: t.Any) -> None:
        dest = mk()
        pending = make_delivery(dest)
        client.force_login(_staff(revel_user_factory, "view_destination"))
        with patch("webhooks.admin.send_test") as send:
            for name in ("disable_destinations", "send_test_selected"):
                client.post(reverse(CHANGELIST), {"action": name, "_selected_action": [str(dest.pk)]})
            client.post(reverse("admin:webhooks_destination_send_test_detail", args=[dest.pk]))
        dest.refresh_from_db()
        pending.refresh_from_db()
        assert dest.enabled
        assert pending.status == Delivery.Status.PENDING
        send.assert_not_called()

    @NO_MANIFEST_STORAGE
    def test_change_staff_cannot_disable_org_destination(
        self, client: Client, revel_user_factory: t.Any, organization: Organization
    ) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization)
        client.force_login(_staff(revel_user_factory, "view_destination", "change_destination"))
        client.post(reverse(CHANGELIST), {"action": "disable_destinations", "_selected_action": [str(org.pk)]})
        org.refresh_from_db()
        assert org.enabled

    @NO_MANIFEST_STORAGE
    def test_superuser_org_destination_is_read_only(self, admin_client: Client, organization: Organization) -> None:
        org = mk(name="org-dest", scope=Destination.Scope.ORGANIZATION, organization=organization)
        html = admin_client.get(reverse(CHANGE, args=[org.pk])).content.decode()
        assert "org-dest" in html
        assert SECRET not in html
        assert 'name="name"' not in html
        assert 'name="discord_url"' not in html
        res = _post(admin_client, org, name="renamed", enabled="on")
        assert res.status_code == 302
        org.refresh_from_db()
        assert org.name == "org-dest"
        assert org.scope == Destination.Scope.ORGANIZATION
        assert org.organization == organization

    @NO_MANIFEST_STORAGE
    def test_unchanged_post_on_org_destination_saves_nothing(
        self, admin_client: Client, organization: Organization
    ) -> None:
        """A POST with no changed field must not write the row, or it could revert a concurrent engine write."""
        org = mk(name="org-dest", scope=Destination.Scope.ORGANIZATION, organization=organization)
        with patch.object(Destination, "save") as save:
            res = _post(admin_client, org)
        assert res.status_code == 302
        save.assert_not_called()

    @NO_MANIFEST_STORAGE
    def test_superuser_can_disable_org_destination_but_not_delete(
        self, admin_client: Client, organization: Organization
    ) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization)
        pending = make_delivery(org)
        admin_client.post(reverse(CHANGELIST), {"action": "disable_destinations", "_selected_action": [str(org.pk)]})
        org.refresh_from_db()
        pending.refresh_from_db()
        assert not org.enabled
        assert pending.status == Delivery.Status.SKIPPED
        assert admin_client.get(reverse("admin:webhooks_destination_delete", args=[org.pk])).status_code == 403

    @NO_MANIFEST_STORAGE
    def test_superuser_cannot_enable_or_test_org_destination(
        self, admin_client: Client, organization: Organization
    ) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization, enabled=False)
        with patch("webhooks.admin.send_test") as send:
            for name in ("enable_destinations", "send_test_selected"):
                admin_client.post(reverse(CHANGELIST), {"action": name, "_selected_action": [str(org.pk)]})
            admin_client.post(reverse("admin:webhooks_destination_send_test_detail", args=[org.pk]))
        org.refresh_from_db()
        assert not org.enabled
        send.assert_not_called()

    @NO_MANIFEST_STORAGE
    def test_change_page_hides_delete_link_of_org_destination_only(
        self, admin_client: Client, organization: Organization
    ) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization)
        op = mk(name="ops")
        org_delete = reverse("admin:webhooks_destination_delete", args=[org.pk])
        op_delete = reverse("admin:webhooks_destination_delete", args=[op.pk])
        assert org_delete not in admin_client.get(reverse(CHANGE, args=[org.pk])).content.decode()
        assert op_delete in admin_client.get(reverse(CHANGE, args=[op.pk])).content.decode()

    @NO_MANIFEST_STORAGE
    def test_superuser_cannot_bulk_delete_org_destination(
        self, admin_client: Client, organization: Organization
    ) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization)
        op = mk(name="ops")
        res = admin_client.post(
            reverse(CHANGELIST),
            {"action": "delete_selected", "_selected_action": [str(org.pk), str(op.pk)], "post": "yes"},
        )
        assert res.status_code == 403
        assert Destination.objects.filter(pk__in=[org.pk, op.pk]).count() == 2

    @NO_MANIFEST_STORAGE
    def test_superuser_can_delete_operator_destination(self, admin_client: Client) -> None:
        op = mk(name="ops")
        admin_client.post(reverse("admin:webhooks_destination_delete", args=[op.pk]), {"post": "yes"})
        assert not Destination.objects.filter(pk=op.pk).exists()

    @NO_MANIFEST_STORAGE
    def test_superuser_can_delete_organization_with_destination(
        self, admin_client: Client, organization: Organization
    ) -> None:
        """The cascade check of ``get_deleted_objects`` must not refuse the organization delete."""
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization)
        res = admin_client.post(reverse("admin:events_organization_delete", args=[organization.pk]), {"post": "yes"})
        assert res.status_code == 302
        assert not Organization.objects.filter(pk=organization.pk).exists()
        assert not Destination.objects.filter(pk=org.pk).exists()


class TestDeleteLockOrder:
    """#1753: the admin delete locks the destination row before the cascade deletes its deliveries.

    The delete view refuses a destination that has deliveries (``DeliveryAdmin`` denies delete), so the cascade is
    reached only when a delivery is queued after that check. The tests call the delete hooks with that state.
    """

    @staticmethod
    def _request(superuser: RevelUser) -> t.Any:
        request = RequestFactory().post("/")
        request.user = superuser
        return request

    @staticmethod
    def _sql(action: t.Callable[[], object]) -> list[str]:
        with CaptureQueriesContext(connection) as ctx:
            action()
        return [q["sql"] for q in ctx.captured_queries]

    @staticmethod
    def _locks(sql: list[str]) -> list[int]:
        return [i for i, q in enumerate(sql) if "FOR NO KEY UPDATE" in q and '"webhooks_destination"' in q]

    @staticmethod
    def _delivery_deletes(sql: list[str]) -> list[int]:
        return [i for i, q in enumerate(sql) if q.startswith("DELETE") and '"webhooks_delivery"' in q[:60]]

    def test_single_delete_locks_before_the_cascade(self, superuser: RevelUser) -> None:
        op = mk(name="ops")
        make_delivery(op)
        model_admin = DestinationAdmin(Destination, admin.site)

        sql = self._sql(lambda: model_admin.delete_model(self._request(superuser), op))

        locks, deletes = self._locks(sql), self._delivery_deletes(sql)
        assert locks and deletes
        assert locks[0] < deletes[0]
        assert not Destination.objects.filter(pk=op.pk).exists()

    def test_bulk_delete_locks_each_row_before_its_cascade_in_pk_order(self, superuser: RevelUser) -> None:
        ops = [mk(name=f"ops{i}") for i in range(3)]
        for op in ops:
            make_delivery(op)
        model_admin = DestinationAdmin(Destination, admin.site)

        sql = self._sql(
            lambda: model_admin.delete_queryset(
                self._request(superuser), Destination.objects.filter(pk__in=[o.pk for o in ops])
            )
        )

        lock_ids = [next(str(o.pk) for o in ops if o.pk.hex in sql[i].replace("-", "")) for i in self._locks(sql)]
        assert lock_ids == [str(o.pk) for o in sorted(ops, key=lambda o: str(o.pk))]
        # One lock, then that destination's cascade, before the next lock.
        locks, deletes = self._locks(sql), self._delivery_deletes(sql)
        assert len(locks) == len(deletes) == 3
        assert all(lock < delete for lock, delete in zip(locks, deletes))
        assert all(delete < next_lock for delete, next_lock in zip(deletes, locks[1:]))
        assert not Destination.objects.filter(pk__in=[o.pk for o in ops]).exists()

    def test_delete_of_a_destination_gone_meanwhile_is_a_no_op(self, superuser: RevelUser) -> None:
        op = mk(name="ops")
        Destination.objects.filter(pk=op.pk).delete()

        DestinationAdmin(Destination, admin.site).delete_model(self._request(superuser), op)

        assert not Destination.objects.filter(pk=op.pk).exists()

    def test_bulk_delete_still_refuses_an_organization_destination(
        self, superuser: RevelUser, organization: Organization
    ) -> None:
        org = mk(scope=Destination.Scope.ORGANIZATION, organization=organization)
        model_admin = DestinationAdmin(Destination, admin.site)

        with pytest.raises(PermissionDenied):
            model_admin.delete_queryset(self._request(superuser), Destination.objects.filter(pk=org.pk))

        assert Destination.objects.filter(pk=org.pk).exists()


class TestEnableDisableConcurrency:
    """#1696: a disable keeps counters written meanwhile, locks skip KEY SHARE waits, bulk actions lock in pk order."""

    def test_disable_keeps_failure_counters_written_meanwhile(self) -> None:
        dest = mk()
        stale = Destination.objects.get(pk=dest.pk)
        failed_at = timezone.now()
        Destination.objects.filter(pk=dest.pk).update(consecutive_failures=7, first_failure_at=failed_at)
        destination_service.set_enabled(stale, False)
        fresh = Destination.objects.get(pk=dest.pk)
        assert not fresh.enabled
        assert (fresh.consecutive_failures, fresh.first_failure_at) == (7, failed_at)

    def test_lock_enabled_state_takes_a_no_key_lock(self) -> None:
        from django.db import connection, transaction
        from django.test.utils import CaptureQueriesContext

        dest = mk()
        with transaction.atomic(), CaptureQueriesContext(connection) as ctx:
            destination_service.lock_enabled_state(dest)
        assert any("FOR NO KEY UPDATE" in q["sql"] for q in ctx.captured_queries)

    @NO_MANIFEST_STORAGE
    @pytest.mark.parametrize(
        ("action", "service_name"),
        [("disable_destinations", "disable_by_admin"), ("enable_destinations", "enable_by_admin")],
    )
    def test_bulk_actions_visit_rows_in_pk_order(self, admin_client: Client, action: str, service_name: str) -> None:
        dests = [mk(name=f"d{i}", enabled=False) for i in range(8)]
        seen: list[t.Any] = []

        def record(destination: Destination) -> bool:
            seen.append(destination.pk)
            return True

        with patch.object(destination_service, service_name, side_effect=record):
            admin_client.post(
                reverse(CHANGELIST), {"action": action, "_selected_action": [str(d.pk) for d in reversed(dests)]}
            )
        assert len(seen) == 8
        assert seen == sorted(seen)


class TestSaveModelChangedFieldsOnly:
    """#1718: an edit saves only its changed fields, so a concurrent write to other columns survives."""

    @staticmethod
    def _save_from_stale_object(dest: Destination, data: dict[str, t.Any]) -> None:
        """Validate the form against the object loaded before a concurrent write, then save as the admin does."""
        form = DestinationAdminForm(data=data, instance=dest)
        assert form.is_valid(), form.errors
        admin_site = DestinationAdmin(Destination, admin.site)
        admin_site.save_model(RequestFactory().post("/"), dest, form, change=True)

    def test_name_edit_keeps_counters_written_meanwhile(self) -> None:
        dest = mk(name="old")
        paused = timezone.now() + timedelta(hours=1)
        data = _form(dest, name="renamed")
        Destination.objects.filter(pk=dest.pk).update(consecutive_failures=7, paused_until=paused)
        self._save_from_stale_object(dest, data)
        dest.refresh_from_db()
        assert dest.name == "renamed"
        assert (dest.consecutive_failures, dest.paused_until) == (7, paused)

    def test_name_edit_keeps_credentials_written_meanwhile(self) -> None:
        dest = mk(name="old")
        data = _form(dest, name="renamed")
        writer = Destination.objects.get(pk=dest.pk)
        writer.set_credentials({"url": NEW_URL})
        writer.save(update_fields=["credentials"])
        self._save_from_stale_object(dest, data)
        dest.refresh_from_db()
        assert dest.name == "renamed"
        assert dest.get_credentials()["url"] == NEW_URL

    @NO_MANIFEST_STORAGE
    def test_credential_change_saves_credentials_and_hint(self) -> None:
        dest = mk(name="kept")
        self._save_from_stale_object(dest, _form(dest, discord_url=NEW_URL))
        dest.refresh_from_db()
        assert dest.name == "kept"
        assert dest.get_credentials()["url"] == NEW_URL
        assert dest.target_hint.endswith("ken9")
