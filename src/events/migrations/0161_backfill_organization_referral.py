"""Pin each organization to its current owner's referral (#1669).

Referral payouts used to follow the organization's current owner. From now on they follow the referral pinned to the
organization. This backfill pins the referral that the old rule used, so a payout recomputed after the deploy equals
the one computed before it. Organizations whose owner has no referral stay null. Stored payouts are not touched.
The UPDATE lives in ``events.utils.referral_pin``. A rolling deploy's old code still creates organizations without
a pin, so the post-deploy task ``pin-organization-referrals-1669`` runs the same UPDATE after the rollout
(``manage.py pin_organization_referrals`` runs it by hand).
"""

import typing as t

from django.db import migrations

from events.utils.referral_pin import pin_unpinned_to_owner_referral


def pin_owner_referral(apps: t.Any, schema_editor: t.Any) -> None:
    """Set ``Organization.referral`` from the owner's referral, where it is not set yet."""
    pin_unpinned_to_owner_referral(apps.get_model("events", "Organization"), apps.get_model("accounts", "Referral"))


def unpin_referral(apps: t.Any, schema_editor: t.Any) -> None:
    """Reverse: clear every pin (the column is dropped by the reverse of the schema migration)."""
    apps.get_model("events", "Organization").objects.update(referral=None)


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0160_organization_referral"),
    ]

    operations = [
        migrations.RunPython(pin_owner_referral, unpin_referral),
    ]
