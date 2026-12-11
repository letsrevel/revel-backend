from django.db import migrations
from django.utils import timezone


def mark_pending_as_notified(apps, schema_editor):  # type: ignore[no-untyped-def]
    """Mark every PENDING application as already notified (#1818).

    The old code told staff at creation, so these rows were notified. A missed notice is better than a
    duplicate one, so rows that waited on the applicant are marked too.
    """
    OrganizationMembershipRequest = apps.get_model("events", "OrganizationMembershipRequest")
    OrganizationMembershipRequest.objects.filter(status="pending", staff_notified_at__isnull=True).update(
        staff_notified_at=timezone.now()
    )


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0170_omr_staff_notified_at"),
    ]

    operations = [
        migrations.RunPython(mark_pending_as_notified, migrations.RunPython.noop),
    ]
