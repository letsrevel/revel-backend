"""Pin each organization to its current owner's referral (#1669).

Referral payouts used to follow the organization's current owner. From now on they follow the referral pinned to the
organization. This backfill pins the referral that the old rule used, so a payout recomputed after the deploy equals
the one computed before it. Organizations whose owner has no referral stay null. Stored payouts are not touched.
"""

import typing as t

from django.db import migrations
from django.db.models import OuterRef, Subquery


def pin_owner_referral(apps: t.Any, schema_editor: t.Any) -> None:
    """Set ``Organization.referral`` from the owner's referral, where it is not set yet."""
    Organization = apps.get_model("events", "Organization")
    Referral = apps.get_model("accounts", "Referral")
    owner_referral = Referral.objects.filter(referred_user_id=OuterRef("owner_id")).values("id")[:1]
    Organization.objects.filter(referral__isnull=True).update(referral_id=Subquery(owner_referral))


def unpin_referral(apps: t.Any, schema_editor: t.Any) -> None:
    """Reverse: clear every pin (the column is dropped by the reverse of the schema migration)."""
    apps.get_model("events", "Organization").objects.update(referral=None)


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0161_organization_referral_unique_owner"),
    ]

    operations = [
        migrations.RunPython(pin_owner_referral, unpin_referral),
    ]
