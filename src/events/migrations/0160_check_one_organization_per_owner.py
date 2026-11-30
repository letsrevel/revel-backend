"""Refuse to continue while any user owns more than one organization (#1669).

The next migration adds a unique constraint on ``Organization.owner``. This check runs first so a failed deploy
names every offending owner, instead of the single key in the Postgres unique-index error. It never changes data.
"""

import typing as t

from django.db import migrations
from django.db.models import Count


def check_one_organization_per_owner(apps: t.Any, schema_editor: t.Any) -> None:
    """Raise listing the owner ids that own two or more organizations."""
    Organization = apps.get_model("events", "Organization")
    offending = list(
        Organization.objects.values("owner_id")
        .annotate(n=Count("id"))
        .filter(n__gt=1)
        .order_by("owner_id")
        .values_list("owner_id", flat=True)
    )
    if offending:
        ids = ", ".join(str(owner_id) for owner_id in offending)
        raise RuntimeError(
            f"Cannot add the one-organization-per-owner constraint: these user ids own more than one organization: "
            f"{ids}. Transfer or delete the extra organizations in the admin so each user owns at most one, "
            f"then run the migration again. No data was changed."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0159_alter_blacklist_user"),
    ]

    operations = [
        migrations.RunPython(check_one_organization_per_owner, migrations.RunPython.noop),
    ]
