"""Membership tier delete (#804, #1823): the delete, its lock order and the rows it narrows."""

from django.db import transaction
from django.db.models import Count, ProtectedError, QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from events import models
from events.exceptions import MembershipTierInUseError
from events.models import MembershipTier, OrganizationMember, OrganizationMembershipRequest, TicketTier
from events.service import member_register_service

# Tier-delete refusals (#804). Rendered by ``MembershipTierInUseError`` → 409.
TIER_HAS_APPLICATIONS_MESSAGE = _(
    "Cannot delete a tier that has membership applications. They are part of the organization's history."
)
TIER_HAS_SUBSCRIPTIONS_MESSAGE = _(
    "Cannot delete a tier whose plans still have subscriptions. Archive the plans instead."
)
# A ticket tier was linked to the membership tier while it was being deleted (#1823).
TIER_CHANGED_DURING_DELETE_MESSAGE = _("The ticket tiers of this membership tier changed during the delete. Try again.")


def lock_membership_tiers_for_bulk_delete(tiers: QuerySet[MembershipTier]) -> None:
    """Lock the rows of several membership tier deletes at once, before a loop runs them in one transaction.

    For the admin bulk delete. Each ``delete_membership_tier`` run locks its ticket tiers, members and records and then
    holds its tier row ``FOR UPDATE``. In one transaction, the next run would lock its own rows while it holds the
    earlier tier row, and a writer that holds such a row and links the earlier tier deadlocks with it (#1823). This
    takes, for the whole selection, the linked ticket tiers (``FOR NO KEY UPDATE``, pk order), then the members, then
    their open STANDARD records (pk order): the order of ``delete_membership_tier``. Each run then normally locks
    again only rows that it already holds. A ticket tier linked after this gives the 409 retry. These locks do not
    serialize member joins or tier changes that happen during the delete. This was already so before #1823: the
    outcome is a deadlock that Postgres detects, a foreign-key error at the writer's commit, or a member whose tier
    the cascade sets to NULL without a register close and reopen. It is accepted here; the register gap is #1841.

    Args:
        tiers: The membership tiers that the loop deletes. Call it inside the transaction that also runs the
            deletes, or the locks are gone before them.
    """
    tier_pks = tiers.values("pk")
    list(
        TicketTier.objects.select_for_update(no_key=True, of=("self",))
        .filter(restricted_to_membership_tiers__in=tier_pks)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    list(
        OrganizationMember.objects.select_for_update(of=("self",))
        .filter(tier__in=tier_pks)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    list(
        models.MembershipRecord.objects.open()
        .unmerged()
        .filter(tier__in=tier_pks, kind=models.MembershipRecord.Kind.STANDARD)
        .select_for_update()
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def delete_membership_tier(tier: MembershipTier) -> list[TicketTier]:
    """Delete a membership tier, refusing when protected rows still reference it.

    Members are detached (``OrganizationMember.tier`` is SET_NULL) and the tier's
    subscription plans cascade away — deleting a plan nobody subscribed to is
    already allowed by ``subscription.plans.delete_plan``. Two relations PROTECT
    instead, and before #804 the cascade surfaced as a 500:

    * ``OrganizationMembershipRequest.tier`` / ``.plan`` — applications are the
      organization's join history.
    * ``MembershipSubscription.plan`` / ``.pending_plan`` — subscriptions carry real
      money, terminal ones included.

    Rather than pre-querying each protected relation, the delete is attempted and the
    ``ProtectedError`` translated. Django's collector raises it before issuing any
    DELETE, so nothing is half-deleted, and this also closes the race with a
    concurrent subscribe.

    A ticket tier that only this tier restricts would become open to everyone once the
    link row cascades away (#1823). Those ticket tiers get ``sales_paused=True`` instead.
    A ticket tier with another restricting tier stays as it is.

    Lock order, inside one transaction:

    1. ``TicketTier`` rows linked to the tier (``FOR NO KEY UPDATE``, by pk). This is the
       mode ``update_ticket_tier`` uses.
    2. Member and record rows, in ``reopen_for_tier_deletion``.
    3. The ``MembershipTier`` row (``FOR UPDATE``), last. Link writers hold the ticket tier
       and member locks, then take ``KEY SHARE`` on the membership tier at commit. This
       order cannot deadlock with them.

    The link set is read before the locks and read again after the tier lock. A link
    added in between gives a 409, not a missed pause. A ticket tier unlinked in
    between is not paused.

    Args:
        tier: The tier to delete.

    Returns:
        The ticket tiers that were restricted only to this tier, paused ones included.
        They are paused now and no longer restricted.

    Raises:
        MembershipTierInUseError: 409 — a protected application or subscription still
            references the tier or one of its plans, or the ticket tiers linked to the
            tier changed during the delete.
    """
    try:
        with transaction.atomic():
            linked = tier.restricted_ticket_tiers
            locked_pks = set(
                TicketTier.objects.select_for_update(no_key=True, of=("self",))
                .filter(pk__in=list(linked.values_list("pk", flat=True)))
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            # SET_NULL on OrganizationMember.tier is a bulk UPDATE with no signals, so re-point
            # the register ourselves; a ProtectedError below rolls this back.
            member_register_service.reopen_for_tier_deletion(tier)
            MembershipTier.objects.select_for_update().filter(pk=tier.pk).first()
            # The links as they are now, under the tier lock: a ticket tier unlinked meanwhile is not paused.
            current_pks = set(linked.values_list("pk", flat=True))
            if not current_pks <= locked_pks:
                raise MembershipTierInUseError(str(TIER_CHANGED_DURING_DELETE_MESSAGE))
            sole_pks = list(
                TicketTier.objects.filter(pk__in=current_pks)
                .annotate(restricting_count=Count("restricted_to_membership_tiers"))
                .filter(restricting_count=1)
                .values_list("pk", flat=True)
            )
            # QuerySet.update on purpose: save() runs full_clean, and an old invalid tier could block the delete.
            TicketTier.objects.filter(pk__in=sole_pks, sales_paused=False).update(
                sales_paused=True, updated_at=timezone.now()
            )
            tier.delete()
    except ProtectedError as exc:
        if any(isinstance(obj, OrganizationMembershipRequest) for obj in exc.protected_objects):
            raise MembershipTierInUseError(str(TIER_HAS_APPLICATIONS_MESSAGE)) from exc
        raise MembershipTierInUseError(str(TIER_HAS_SUBSCRIPTIONS_MESSAGE)) from exc
    return list(TicketTier.objects.filter(pk__in=sole_pks).select_related("event").order_by("event__name", "name"))
