from django.db import migrations
from django.utils import timezone


def private_orgs_to_members_only(apps, schema_editor):  # type: ignore[no-untyped-def]
    """Repeat 0173: move any ``private`` organization still left to ``members-only`` (#1886).

    A release that still accepted ``private`` for organizations could write the value after 0173 ran.
    This is a no-op when no such row exists. Copied from 0173, not imported, so both migrations stay frozen.
    """
    Organization = apps.get_model("events", "Organization")
    Organization.objects.filter(visibility="private").update(visibility="members-only", updated_at=timezone.now())


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0174_organization_visibility_no_private"),
    ]

    operations = [
        # Backwards is a no-op: the two values mean the same for an organization.
        migrations.RunPython(private_orgs_to_members_only, migrations.RunPython.noop),
    ]
