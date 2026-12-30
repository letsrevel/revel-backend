import typing as t

from django.db import migrations

_TASK_NAME = "Delete expired sale records"


def create_delete_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Register the daily deletion of sale records after 10 years (#2099)."""
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    daily, _ = CrontabSchedule.objects.get_or_create(
        minute="20",
        hour="3",
        day_of_week="*",
        day_of_month="*",
        month_of_year="*",
        timezone="Europe/Vienna",
    )

    # get_or_create, not update_or_create: re-applying must never re-enable a task an admin switched off.
    PeriodicTask.objects.get_or_create(
        name=_TASK_NAME,
        defaults={"task": "events.delete_expired_sale_records", "crontab": daily, "enabled": True},
    )


def delete_delete_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Remove the beat task."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name=_TASK_NAME).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0188_sale_records"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(create_delete_task, reverse_code=delete_delete_task),
    ]
