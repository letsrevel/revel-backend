"""Backfill the organization milestones for facts that already happened (#1681).

- ``first_event_published``: every organization that has an event that is not a draft.
- ``stripe_connected``: every organization whose Stripe account can take payments.

The backfill stops the operator "first" events from firing again for old organizations. The insert ignores
conflicts, so the migration can run twice. The reverse is a no-op: a milestone is a fact, and 0162 drops the table.
"""

import typing as t

from django.db import migrations

BATCH_SIZE = 500


def _backfill(OrganizationMilestone: t.Any, organization_ids: t.Iterable[t.Any], kind: str) -> None:
    batch: list[t.Any] = []
    for organization_id in organization_ids:
        batch.append(OrganizationMilestone(organization_id=organization_id, kind=kind))
        if len(batch) >= BATCH_SIZE:
            OrganizationMilestone.objects.bulk_create(batch, ignore_conflicts=True)
            batch = []
    if batch:
        OrganizationMilestone.objects.bulk_create(batch, ignore_conflicts=True)


def backfill_milestones(apps: t.Any, schema_editor: t.Any) -> None:
    """Create the milestones that the current data already shows."""
    Event = apps.get_model("events", "Event")
    Organization = apps.get_model("events", "Organization")
    OrganizationMilestone = apps.get_model("events", "OrganizationMilestone")

    published = Event.objects.exclude(status="draft").values_list("organization_id", flat=True).distinct()
    _backfill(OrganizationMilestone, list(published), "first_event_published")

    connected = Organization.objects.filter(
        stripe_account_id__isnull=False, stripe_charges_enabled=True, stripe_details_submitted=True
    ).values_list("id", flat=True)
    _backfill(OrganizationMilestone, list(connected), "stripe_connected")


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0162_organizationmilestone"),
    ]

    operations = [
        migrations.RunPython(backfill_milestones, migrations.RunPython.noop),
    ]
