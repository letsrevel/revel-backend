"""The one-time import of the old env and SiteSettings ping config (webhooks/0003, #1680)."""

import importlib
import typing as t
from types import SimpleNamespace

import pytest
from django.apps.registry import Apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django_celery_beat.models import PeriodicTask

from common.models import SiteSettings
from webhooks.models import Destination

pytestmark = pytest.mark.django_db

migration = importlib.import_module("webhooks.migrations.0003_import_operator_config")

DISCORD_URL = "https://discord.com/api/webhooks/123456/tok_abcDEF-12"
APP_TOKEN = "a" * 29 + "1"
USER_KEY = "u" * 26 + "WXYZ"


def _historical_apps() -> Apps:
    """The app registry the migration sees when it runs: its historical models, not the live ones."""
    return MigrationExecutor(connection).loader.project_state(("webhooks", "0003_import_operator_config")).apps


def _run() -> None:
    migration.import_operator_config(_historical_apps(), None)


def _flags(user: bool, guest: bool, org: bool) -> None:
    """Store the old flags through the historical model, as a database that ran the old code holds them.

    ``common/0029`` drops the columns (#1705); the ``legacy_flag_columns`` fixture adds them back for the test.
    """
    SiteSettings.get_solo()  # make sure the singleton row exists
    historical: t.Any = _historical_apps().get_model("common", "SiteSettings")
    historical.objects.update(notify_user_joined=user, notify_guest_user_joined=guest, notify_organization_created=org)


@pytest.fixture(autouse=True)
def legacy_flag_columns(db: t.Any) -> None:
    """Recreate the flag columns that ``common/0029`` dropped, as a database at ``webhooks/0003`` holds them.

    The import reads them through historical models. Postgres DDL is transactional, so the test rollback removes them.
    """
    with connection.cursor() as cursor:
        for table in ("common_sitesettings", "common_historicalsitesettings"):
            for flag in ("notify_user_joined", "notify_guest_user_joined", "notify_organization_created"):
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {flag} boolean NOT NULL DEFAULT false")


@pytest.fixture
def configured(settings: t.Any) -> t.Any:
    settings.DISCORD_ADMIN_WEBHOOK_URL = DISCORD_URL
    settings.PUSHOVER_APP_TOKEN = APP_TOKEN
    settings.PUSHOVER_USER_KEY = USER_KEY
    return settings


def test_import_maps_the_flags_and_env_to_destinations(configured: t.Any) -> None:
    """Discord gets the flagged user/org pings; Pushover also gets guests and the referral ping; both get the recap."""
    _flags(user=True, guest=True, org=True)

    _run()

    discord = Destination.objects.get(provider=Destination.Provider.DISCORD)
    pushover = Destination.objects.get(provider=Destination.Provider.PUSHOVER)
    assert discord.scope == pushover.scope == Destination.Scope.OPERATOR
    assert discord.organization is None
    assert discord.event_types == ["user.registered", "organization.created"]
    assert pushover.event_types == [
        "user.registered",
        "user.guest_created",
        "organization.created",
        "referral.application_submitted",
    ]
    assert discord.get_credentials() == {"url": DISCORD_URL, "thread_id": None}
    assert pushover.get_credentials() == {"app_token": APP_TOKEN, "user_key": USER_KEY, "priority": 0}
    assert discord.target_hint == "discord.com …F-12"
    assert pushover.target_hint == "pushover …WXYZ"
    for dest in (discord, pushover):
        assert dest.include_pii is True
        assert dest.enabled is True
        assert (dest.summary_cadence, dest.summary_hour, dest.timezone) == ("daily", 9, "Europe/Vienna")
        assert dest.send_empty_summary is True


def test_import_with_flags_off_keeps_only_the_recap_and_the_referral_ping(configured: t.Any) -> None:
    """With every flag off, Discord keeps only the recap and Pushover the recap plus the unflagged referral ping."""
    _flags(user=False, guest=False, org=False)

    _run()

    assert Destination.objects.get(provider=Destination.Provider.DISCORD).event_types == []
    assert Destination.objects.get(provider=Destination.Provider.PUSHOVER).event_types == [
        "referral.application_submitted"
    ]


def test_running_the_import_twice_creates_no_duplicates(configured: t.Any) -> None:
    """A second run, even after the operator renamed a destination, creates nothing."""
    _flags(user=True, guest=False, org=False)
    _run()
    Destination.objects.filter(provider=Destination.Provider.DISCORD).update(name="renamed")

    _run()

    assert Destination.objects.count() == 2
    assert PeriodicTask.objects.filter(name="Webhooks summaries").count() == 1


@pytest.mark.parametrize(
    ("suffix", "thread_id"),
    [("?thread_id=456", "456"), ("?wait=true", None), ("/", None), ("/?wait=true&thread_id=7", "7")],
)
def test_discord_url_forms_the_old_sender_accepted(settings: t.Any, suffix: str, thread_id: str | None) -> None:
    """gen-4: the old sender posted to the URL as it was, so a query or a trailing slash worked."""
    settings.DISCORD_ADMIN_WEBHOOK_URL = DISCORD_URL + suffix
    settings.PUSHOVER_APP_TOKEN = None
    _run()
    dest = Destination.objects.get(provider="discord")
    assert dest.get_credentials() == {"url": DISCORD_URL, "thread_id": thread_id}


def test_import_reads_the_environment_when_the_settings_are_gone(
    settings: t.Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1685 removed the settings. A database that skipped the releases that defined them still imports."""
    for name in ("DISCORD_ADMIN_WEBHOOK_URL", "PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY"):
        if hasattr(settings, name):
            delattr(settings, name)
    monkeypatch.setenv("DISCORD_ADMIN_WEBHOOK_URL", DISCORD_URL)
    monkeypatch.setenv("PUSHOVER_APP_TOKEN", APP_TOKEN)
    monkeypatch.setenv("PUSHOVER_USER_KEY", USER_KEY)
    _flags(user=True, guest=False, org=False)

    _run()

    assert Destination.objects.get(provider="discord").get_credentials()["url"] == DISCORD_URL
    assert Destination.objects.get(provider="pushover").target_hint.endswith("WXYZ")


def test_each_flag_maps_to_its_own_event_type(configured: t.Any) -> None:
    """Only the user flag is on: it must not turn on the guest or organization event types."""
    _flags(user=True, guest=False, org=False)

    _run()

    assert Destination.objects.get(provider="discord").event_types == ["user.registered"]
    assert Destination.objects.get(provider="pushover").event_types == [
        "user.registered",
        "referral.application_submitted",
    ]


def _fake_apps(site: t.Any) -> t.Any:
    model = SimpleNamespace(objects=SimpleNamespace(first=lambda: site))
    return SimpleNamespace(get_model=lambda app, name: model)


def test_flag_reader_returns_the_columns_in_order() -> None:
    """Pin the tuple order of ``_flags`` with a fake historical model."""
    site = SimpleNamespace(notify_user_joined=True, notify_guest_user_joined=False, notify_organization_created=None)
    assert migration._flags(_fake_apps(site)) == (True, False, None)
    assert migration._flags(_fake_apps(None)) == (False, False, False)


def test_nothing_configured_creates_no_destination(settings: t.Any) -> None:
    """Without env values, the import creates no destination."""
    settings.DISCORD_ADMIN_WEBHOOK_URL = None
    settings.PUSHOVER_APP_TOKEN = None
    settings.PUSHOVER_USER_KEY = ""
    _flags(user=True, guest=True, org=True)

    _run()

    assert not Destination.objects.exists()


def test_pushover_needs_both_values(settings: t.Any) -> None:
    """A token without a user key (or the reverse) imports nothing, like the old pings that skipped."""
    settings.DISCORD_ADMIN_WEBHOOK_URL = None
    settings.PUSHOVER_APP_TOKEN = APP_TOKEN
    settings.PUSHOVER_USER_KEY = None

    _run()

    assert not Destination.objects.exists()


@pytest.mark.parametrize(
    "url",
    [
        "http://discord.com/api/webhooks/1/abc",
        "https://evil.example/api/webhooks/1/abc",
        "https://discord.com/not/a/webhook",
        "https://discord.com:8443/api/webhooks/1/abc",
        "https://discord.com/api/webhooks/1/abc?thread_id=x1",
        "https://discord.com/api/webhooks/1/abc?other=1",
    ],
)
def test_invalid_values_are_skipped_and_never_printed(
    settings: t.Any, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    """A value that fails validation is skipped. The output names the provider, never the value."""
    settings.DISCORD_ADMIN_WEBHOOK_URL = url
    settings.PUSHOVER_APP_TOKEN = "short-token"
    settings.PUSHOVER_USER_KEY = USER_KEY

    _run()

    assert not Destination.objects.exists()
    out = capsys.readouterr().out
    assert "skipped the Discord import" in out
    assert "skipped the Pushover import" in out
    assert url not in out and "short-token" not in out and USER_KEY not in out


def test_the_recap_beat_row_is_replaced_by_the_hourly_summary_task() -> None:
    """The migrated test database has the summaries row and no old recap row; the task names resolve."""
    from revel.celery import app

    assert not PeriodicTask.objects.filter(name="Send daily admin recap").exists()
    row = PeriodicTask.objects.get(name="Webhooks summaries")
    assert row.task == "webhooks.dispatch_due_summaries"
    assert row.enabled
    assert row.crontab is not None and (row.crontab.minute, row.crontab.hour) == ("1", "*")
    app.loader.import_default_modules()
    assert "webhooks.dispatch_due_summaries" in app.tasks


def test_reverse_restores_the_old_recap_row() -> None:
    """The reverse swaps the beat rows back."""
    migration.restore_recap_task(_historical_apps(), None)

    assert PeriodicTask.objects.get(name="Send daily admin recap").task == "events.tasks.send_daily_admin_recap"
    assert not PeriodicTask.objects.filter(name="Webhooks summaries").exists()
