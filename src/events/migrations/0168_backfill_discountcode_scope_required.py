"""Mark every discount code that has a scope link as ``scope_required`` (#1812)."""

import typing as t

from django.db import migrations
from django.db.models import Q


def backfill_scope_required(apps: t.Any, schema_editor: t.Any) -> None:
    """Set ``scope_required`` for each code with an event, series or tier link, in one UPDATE."""
    DiscountCode = apps.get_model("events", "DiscountCode")
    scoped = DiscountCode.objects.filter(
        Q(events__isnull=False) | Q(series__isnull=False) | Q(tiers__isnull=False)
    ).values("pk")
    DiscountCode.objects.filter(pk__in=scoped).update(scope_required=True)


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0167_discountcode_scope_required"),
    ]

    operations = [
        migrations.RunPython(backfill_scope_required, migrations.RunPython.noop),
    ]
