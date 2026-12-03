import typing as t

from django.db import migrations

_TASK_NAME = "Recover blacklist links"


def create_recovery_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Register the 15-minute sweep that links the blacklist entries a lost verification link missed (#1622)."""
    IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    every_15_minutes, _ = IntervalSchedule.objects.get_or_create(every=15, period="minutes")

    # get_or_create, not update_or_create: re-applying must never re-enable a task an admin switched off.
    PeriodicTask.objects.get_or_create(
        name=_TASK_NAME,
        defaults={
            "task": "events.recover_blacklist_links",
            "interval": every_15_minutes,
            "enabled": True,
        },
    )


def delete_recovery_task(apps: t.Any, schema_editor: t.Any) -> None:
    """Remove the blacklist link recovery beat task."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name=_TASK_NAME).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0163_backfill_organization_milestones"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(create_recovery_task, reverse_code=delete_recovery_task),
    ]
