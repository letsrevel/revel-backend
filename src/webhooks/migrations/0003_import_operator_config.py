"""Import the old operator pings into webhook destinations, once (#1680).

Before the webhooks engine, the operator pings were configured by ``DISCORD_ADMIN_WEBHOOK_URL``, ``PUSHOVER_APP_TOKEN``
and ``PUSHOVER_USER_KEY`` (environment) and by the ``SiteSettings.notify_*`` flags. This migration reads them at
migrate time and creates operator destinations that behave the same, so an upgrade needs no manual setup.

- Idempotent: a provider is skipped when an operator destination of that provider already exists.
- A value that fails validation is skipped. The output names the provider, never the value.
- The daily recap beat row of ``events/0143`` is replaced by the hourly ``webhooks.dispatch_due_summaries``.

The validation rules are copied from ``webhooks/providers`` on purpose: a migration must not change when the
provider code changes later.
"""

import json
import re
import typing as t
from urllib.parse import parse_qs, urlsplit

from decouple import config
from django.conf import settings
from django.db import migrations

_OLD_RECAP_TASK = "Send daily admin recap"
_SUMMARIES_TASK = "Webhooks summaries"

_DISCORD_HOSTS = frozenset(
    {
        "discord.com",
        "discordapp.com",
        "ptb.discord.com",
        "canary.discord.com",
        "ptb.discordapp.com",
        "canary.discordapp.com",
    }
)
_DISCORD_PATH = re.compile(r"/api(/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9_-]+")
_THREAD_ID = re.compile(r"[0-9]+")
_PUSHOVER_TOKEN = re.compile(r"[A-Za-z0-9]{30}")

# The old recap ran at 09:00 Europe/Vienna and was sent every day, even with nothing to report.
_SUMMARY = {"summary_cadence": "daily", "summary_hour": 9, "timezone": "Europe/Vienna", "send_empty_summary": True}


def _discord_credentials(url: str) -> dict[str, t.Any] | None:
    """Return the normalised Discord credentials, or None when the URL is not a Discord webhook URL.

    The old sender posted to the URL as it was, so ``?thread_id=`` (digits) and ``?wait=`` are accepted, and
    one trailing ``/`` is removed. The thread id moves into the credentials. Any other query is refused.
    """
    try:
        parts = urlsplit(url.strip())
        port = parts.port
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=bool(parts.query))
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    thread_ids = query.get("thread_id", [])
    if (
        parts.scheme.lower() != "https"
        or "@" in parts.netloc
        or port not in (None, 443)
        or not set(query) <= {"thread_id", "wait"}
        or any(len(values) != 1 for values in query.values())
        or (thread_ids and not _THREAD_ID.fullmatch(thread_ids[0]))
        or parts.fragment
        or host not in _DISCORD_HOSTS
        or not _DISCORD_PATH.fullmatch(path)
    ):
        return None
    return {"url": f"https://{host}{path}", "thread_id": thread_ids[0] if thread_ids else None}


def _setting(name: str) -> str | None:
    """Read an old operator setting, falling back to the environment (or ``.env``) when it is not defined.

    The settings were removed in #1685. A database that skipped the releases that still defined them
    imports from the environment instead.
    """
    if hasattr(settings, name):
        return t.cast("str | None", getattr(settings, name))
    return t.cast("str | None", config(name, default=None))


def _flags(apps: t.Any) -> tuple[bool, bool, bool]:
    """Return (notify_user_joined, notify_guest_user_joined, notify_organization_created)."""
    SiteSettings = apps.get_model("common", "SiteSettings")
    site = SiteSettings.objects.first()
    if site is None:
        return False, False, False
    return site.notify_user_joined, site.notify_guest_user_joined, site.notify_organization_created


def _create(
    Destination: t.Any, provider: str, name: str, creds: dict[str, t.Any], hint: str, event_types: list[str]
) -> None:
    Destination.objects.create(
        scope="operator",
        provider=provider,
        name=name,
        credentials=json.dumps(creds),
        target_hint=hint[:64],
        event_types=event_types,
        include_pii=True,  # The old pings carried emails; the user.* Discord renderers never show them.
        **_SUMMARY,
    )


def import_operator_config(apps: t.Any, schema_editor: t.Any) -> None:
    """Create the operator destinations from the old settings and swap the recap beat row."""
    Destination = apps.get_model("webhooks", "Destination")
    user_joined, guest_joined, org_created = _flags(apps)

    discord_url = _setting("DISCORD_ADMIN_WEBHOOK_URL")
    if discord_url and not Destination.objects.filter(scope="operator", provider="discord").exists():
        creds = _discord_credentials(str(discord_url))
        if creds is None:
            print("\n  webhooks: skipped the Discord import: the configured value is not a Discord webhook URL.")  # noqa: T201 - operator output
        else:
            token = creds["url"].rsplit("/", 1)[-1]
            hint = f"{urlsplit(creds['url']).hostname} …{token[-4:]}"
            types = [
                name for name, on in (("user.registered", user_joined), ("organization.created", org_created)) if on
            ]
            _create(Destination, "discord", "Admin Discord (imported)", creds, hint, types)

    app_token = _setting("PUSHOVER_APP_TOKEN")
    user_key = _setting("PUSHOVER_USER_KEY")
    if app_token and user_key and not Destination.objects.filter(scope="operator", provider="pushover").exists():
        app_token, user_key = str(app_token).strip(), str(user_key).strip()
        if not (_PUSHOVER_TOKEN.fullmatch(app_token) and _PUSHOVER_TOKEN.fullmatch(user_key)):
            print("\n  webhooks: skipped the Pushover import: the configured token or user key is malformed.")  # noqa: T201 - operator output
        else:
            creds = {"app_token": app_token, "user_key": user_key, "priority": 0}
            flagged = (
                ("user.registered", user_joined),
                ("user.guest_created", guest_joined),
                ("organization.created", org_created),
                ("referral.application_submitted", True),  # The referral ping had no flag.
            )
            types = [name for name, on in flagged if on]
            _create(Destination, "pushover", "Admin Pushover (imported)", creds, f"pushover …{user_key[-4:]}", types)

    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask.objects.filter(name=_OLD_RECAP_TASK).delete()
    hourly, _ = CrontabSchedule.objects.get_or_create(
        minute="1", hour="*", day_of_week="*", day_of_month="*", month_of_year="*", timezone="UTC"
    )
    PeriodicTask.objects.update_or_create(
        name=_SUMMARIES_TASK,
        defaults={"task": "webhooks.dispatch_due_summaries", "crontab": hourly, "interval": None, "enabled": True},
    )


def restore_recap_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Swap the beat rows back. Imported destinations stay: they hold no state the old code needs."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask.objects.filter(name=_SUMMARIES_TASK).delete()
    nine, _ = CrontabSchedule.objects.get_or_create(
        minute="0", hour="9", day_of_week="*", day_of_month="*", month_of_year="*", timezone="Europe/Vienna"
    )
    PeriodicTask.objects.update_or_create(
        name=_OLD_RECAP_TASK,
        defaults={"task": "events.tasks.send_daily_admin_recap", "crontab": nine, "enabled": True},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("webhooks", "0002_beat_tasks"),
        ("common", "0021_sitesettings_notify_guest_user_joined"),
        ("events", "0161_backfill_organization_referral"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(import_operator_config, reverse_code=restore_recap_task),
    ]
