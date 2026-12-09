import datetime

from django.db import migrations


def clamp_negative_cooldowns(apps, schema_editor):  # type: ignore[no-untyped-def]
    """Set a stored negative cooldown to zero (#1791).

    A negative value already meant "retake now". The new model validator makes a full save refuse it,
    so edits and duplication of such a questionnaire would fail. Zero keeps the old behaviour.
    """
    Questionnaire = apps.get_model("questionnaires", "Questionnaire")
    Questionnaire.objects.filter(can_retake_after__lt=datetime.timedelta(0)).update(
        can_retake_after=datetime.timedelta(0)
    )


class Migration(migrations.Migration):

    dependencies = [
        ("questionnaires", "0015_alter_questionnaire_can_retake_after"),
    ]

    operations = [
        migrations.RunPython(clamp_negative_cooldowns, migrations.RunPython.noop),
    ]
