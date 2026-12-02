"""Backfill the organization milestones for facts that already happened (#1681).

Shared by migration 0163 and the post-deploy task ``backfill-organization-milestones-1681``. Old containers keep
publishing events and connecting Stripe accounts without recording a milestone during a rolling deploy, so the task
runs the same pass again after the rollout.
"""

import typing as t

from django.conf import settings

BATCH_SIZE = 500


def _insert(milestone_model: t.Any, organization_ids: t.Iterable[t.Any], kind: str) -> int:
    attempted = 0
    batch: list[t.Any] = []
    for organization_id in organization_ids:
        batch.append(milestone_model(organization_id=organization_id, kind=kind))
        if len(batch) >= BATCH_SIZE:
            milestone_model.objects.bulk_create(batch, ignore_conflicts=True)
            attempted += len(batch)
            batch = []
    if batch:
        milestone_model.objects.bulk_create(batch, ignore_conflicts=True)
        attempted += len(batch)
    return attempted


def backfill_organization_milestones(organization_model: t.Any, event_model: t.Any, milestone_model: t.Any) -> int:
    """Create the milestones that the current data already shows; returns the number of rows attempted.

    The rows are attempted, not necessarily created: the insert ignores conflicts, so an existing milestone counts
    but is not changed. Takes the model classes so a migration can pass its historical models. Idempotent.

    - ``first_event_published``: every organization that has an event that is not a draft.
    - ``stripe_connected``: every organization whose Stripe account can take payments, except an organization
      bound to the platform's own account (that binding is plumbing and stays silent).
    """
    published = event_model.objects.exclude(status="draft").values_list("organization_id", flat=True).distinct()
    connected = (
        organization_model.objects.filter(
            stripe_account_id__isnull=False, stripe_charges_enabled=True, stripe_details_submitted=True
        )
        .exclude(stripe_account_id=settings.STRIPE_ACCOUNT)
        .values_list("id", flat=True)
    )
    return _insert(milestone_model, list(published), "first_event_published") + _insert(
        milestone_model, list(connected), "stripe_connected"
    )
