"""Subscribe the operator destinations to ``platform.fee_collected`` (#1681).

The type is new. Without this step, an existing operator destination would not get the fee pings that the old
setup never had. The reverse removes the type again.
"""

import typing as t

from django.db import migrations

FEE_TYPE = "platform.fee_collected"


def add_fee_type(apps: t.Any, schema_editor: t.Any) -> None:
    """Append the type to every operator destination that does not have it."""
    Destination = apps.get_model("webhooks", "Destination")
    for dest in Destination.objects.filter(scope="operator").exclude(event_types__contains=[FEE_TYPE]):
        dest.event_types = [*dest.event_types, FEE_TYPE]
        dest.save(update_fields=["event_types"])


def remove_fee_type(apps: t.Any, schema_editor: t.Any) -> None:
    """Remove the type from every operator destination."""
    Destination = apps.get_model("webhooks", "Destination")
    for dest in Destination.objects.filter(scope="operator", event_types__contains=[FEE_TYPE]):
        dest.event_types = [name for name in dest.event_types if name != FEE_TYPE]
        dest.save(update_fields=["event_types"])


class Migration(migrations.Migration):
    dependencies = [
        ("webhooks", "0003_import_operator_config"),
    ]

    operations = [
        migrations.RunPython(add_fee_type, remove_fee_type),
    ]
