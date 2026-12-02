"""Backfill the organization milestones for facts that already happened (#1681).

- ``first_event_published``: every organization that has an event that is not a draft.
- ``stripe_connected``: every organization whose Stripe account can take payments.

The backfill stops the operator "first" events from firing again for old organizations. The insert ignores
conflicts, so the migration can run twice. The rules live in ``events.utils.milestone_backfill``, which the
post-deploy task ``backfill-organization-milestones-1681`` runs again after the rollout. The reverse is a no-op:
a milestone is a fact, and 0162 drops the table.
"""

import typing as t

from django.db import migrations

from events.utils.milestone_backfill import backfill_organization_milestones


def backfill_milestones(apps: t.Any, schema_editor: t.Any) -> None:
    """Create the milestones that the current data already shows."""
    backfill_organization_milestones(
        apps.get_model("events", "Organization"),
        apps.get_model("events", "Event"),
        apps.get_model("events", "OrganizationMilestone"),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0162_organizationmilestone"),
    ]

    operations = [
        migrations.RunPython(backfill_milestones, migrations.RunPython.noop),
    ]
