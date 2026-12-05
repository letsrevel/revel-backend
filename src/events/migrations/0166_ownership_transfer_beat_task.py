import typing as t

from django.db import migrations

_NAME = "Complete due ownership transfers"


def create_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Register the ownership transfer completion sweep, every 5 minutes (#1668)."""
    IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    every_five_minutes, _ = IntervalSchedule.objects.get_or_create(every=5, period="minutes")
    # get_or_create, not update_or_create: re-applying must never re-enable a task an admin switched off.
    PeriodicTask.objects.get_or_create(
        name=_NAME,
        defaults={
            "task": "events.complete_due_ownership_transfers",
            "interval": every_five_minutes,
            "enabled": True,
        },
    )


def delete_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Remove the ownership transfer beat task."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name=_NAME).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0165_ownership_transfer"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(create_task, reverse_code=delete_task),
    ]
