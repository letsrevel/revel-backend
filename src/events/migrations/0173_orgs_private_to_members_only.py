from django.db import migrations
from django.utils import timezone


def private_orgs_to_members_only(apps, schema_editor):  # type: ignore[no-untyped-def]
    """Move every ``private`` organization to ``members-only`` (#1882).

    For an organization both values give access to the same people (members and staff), so nobody gains or
    loses access. ``private`` is no longer accepted for organizations. The previous release reads
    ``members-only`` as before, so this is safe for a rolling deploy.
    """
    Organization = apps.get_model("events", "Organization")
    Organization.objects.filter(visibility="private").update(visibility="members-only", updated_at=timezone.now())


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0172_organization_requires_full_profile"),
    ]

    operations = [
        # Backwards is a no-op: the two values mean the same for an organization.
        migrations.RunPython(private_orgs_to_members_only, migrations.RunPython.noop),
    ]
