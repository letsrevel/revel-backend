"""Pin each unpinned organization to its owner's referral (#1669), shared by migration 0161 and the command."""

import typing as t

from django.db.models import OuterRef, Subquery


def pin_unpinned_to_owner_referral(
    organization_model: t.Any, referral_model: t.Any, *, exclude_transferred: bool = False
) -> int:
    """Set ``Organization.referral`` from the owner's referral where it is not set; returns the rows updated.

    Takes the model classes so a migration can pass its historical models. Idempotent: it never moves an
    existing pin. Organizations whose owner has no referral keep a null pin (the UPDATE writes null again).
    With ``exclude_transferred``, organizations that changed owner (#1668) are skipped: their current owner is not
    the creator, so the owner's referral is not the right pin. Migration 0161 predates transfers and passes False.
    """
    owner_referral = referral_model.objects.filter(referred_user_id=OuterRef("owner_id")).values("id")[:1]
    unpinned = organization_model.objects.filter(
        referral__isnull=True, owner_id__in=referral_model.objects.values("referred_user_id")
    )
    if exclude_transferred:
        unpinned = unpinned.exclude(ownership_transfers__status="completed")
    updated: int = unpinned.update(referral_id=Subquery(owner_referral))
    return updated
