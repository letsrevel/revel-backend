import typing as t

from django.db import migrations

_TASK_NAME = "Remove due kept tickets of deleted accounts"


def create_removal_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Register the daily removal of kept tickets and passes after 120 days, switched off (#2100)."""
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    daily, _ = CrontabSchedule.objects.get_or_create(
        minute="50",
        hour="3",
        day_of_week="*",
        day_of_month="*",
        month_of_year="*",
        timezone="Europe/Vienna",
    )

    # Switched off: an operator checks the counts of the command first. get_or_create: re-applying changes nothing.
    PeriodicTask.objects.get_or_create(
        name=_TASK_NAME,
        defaults={"task": "events.remove_due_kept_holdings", "crontab": daily, "enabled": False},
    )


def delete_removal_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Remove the beat task."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name=_TASK_NAME).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0191_delete_expired_sale_records_periodic_task"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(create_removal_task, reverse_code=delete_removal_task),
    ]
