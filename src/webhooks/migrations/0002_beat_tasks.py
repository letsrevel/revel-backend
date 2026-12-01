import typing as t

from django.db import migrations

_RELAY = "Webhooks relay"
_RETENTION = "Webhooks retention"


def create_tasks(apps: t.Any, schema_editor: t.Any) -> None:
    """Register the webhooks relay (every minute) and the daily retention sweep (#1679)."""
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    every_minute, _ = IntervalSchedule.objects.get_or_create(every=1, period="minutes")
    nightly, _ = CrontabSchedule.objects.get_or_create(
        minute="30",
        hour="3",
        day_of_week="*",
        day_of_month="*",
        month_of_year="*",
        timezone="Europe/Vienna",
    )
    PeriodicTask.objects.update_or_create(
        name=_RELAY,
        defaults={"task": "webhooks.relay", "interval": every_minute, "crontab": None, "enabled": True},
    )
    PeriodicTask.objects.update_or_create(
        name=_RETENTION,
        defaults={"task": "webhooks.retention", "crontab": nightly, "interval": None, "enabled": True},
    )


def delete_tasks(apps: t.Any, schema_editor: t.Any) -> None:
    """Remove the webhooks beat tasks."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name__in=[_RELAY, _RETENTION]).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("webhooks", "0001_initial"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(create_tasks, reverse_code=delete_tasks),
    ]
