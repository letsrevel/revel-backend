import typing as t

from django.db import migrations

_TASK_NAME = "Erase unconfirmed day members"


def create_erase_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Register the hourly clean-up of the data of people who did not check in (#2072)."""
    IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    hourly, _ = IntervalSchedule.objects.get_or_create(every=1, period="hours")

    # get_or_create, not update_or_create: re-applying must never re-enable a task an admin switched off.
    PeriodicTask.objects.get_or_create(
        name=_TASK_NAME,
        defaults={"task": "events.erase_unconfirmed_day_members", "interval": hourly, "enabled": True},
    )


def delete_erase_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Remove the clean-up beat task."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name=_TASK_NAME).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0186_ticket_day_members"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(create_erase_task, reverse_code=delete_erase_task),
    ]
