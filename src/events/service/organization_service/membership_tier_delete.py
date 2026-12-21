"""Membership tier delete (#804, #1823): the delete, its lock order and the rows it narrows."""

import typing as t
from dataclasses import dataclass
from uuid import UUID

from django.db import OperationalError, transaction
from django.db.models import Count, ProtectedError, Q, QuerySet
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
# A ticket tier or a poll was linked to the membership tier, or a row the delete needs was busy, during the delete.
TIER_CHANGED_DURING_DELETE_MESSAGE = _("This membership tier changed during the delete. Try again.")


@dataclass(frozen=True)
class NarrowedRow:
    """A row that a participant narrowed, so that the delete does not open it to every member."""

    kind: str
    id: UUID
    name: str
    detail: str


class TierDeleteParticipant(t.NamedTuple):
    """Another app's rows that link membership tiers (#1838). ``events`` never imports those apps.

    ``lock(tier_pks, nowait=...)`` locks the rows linked to the tiers and returns their pks. The delete calls it
    after the ticket tiers and before the members. ``narrow(tier, locked_pks)`` runs under the tier row lock: it
    raises ``MembershipTierInUseError`` when a row was linked after the lock, and otherwise narrows the rows that
    only this tier limits and returns them.
    """

    lock: t.Callable[..., set[UUID]]
    narrow: t.Callable[[MembershipTier, set[UUID]], list[NarrowedRow]]


_PARTICIPANTS: list[TierDeleteParticipant] = []


def register_tier_delete_participant(participant: TierDeleteParticipant) -> None:
    """Register an app's participant, from its ``AppConfig.ready``. Registering twice is a no-op."""
    if participant not in _PARTICIPANTS:
        _PARTICIPANTS.append(participant)


def lock_membership_tiers_for_bulk_delete(tiers: QuerySet[MembershipTier]) -> None:
    """Lock the rows of several membership tier deletes at once, before a loop runs them in one transaction.

    For the admin bulk delete. Each ``delete_membership_tier`` run holds its tier row ``FOR UPDATE`` until the end
    of the transaction, so the later runs of the loop must not wait for a lock (see ``delete_membership_tier``).
    This takes, for the whole selection and in the order of ``delete_membership_tier``: the linked ticket tiers
    (``FOR NO KEY UPDATE``), the linked rows of each participant (polls), the ticket tiers that grant the tiers and
    the tiers' tokens, the members, then every record at the tiers, each in pk order. The loop then runs each
    delete with ``nowait=True``: it locks again only rows that it already holds, and a row linked or locked by
    someone else after this gives the 409 retry.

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
    for participant in _PARTICIPANTS:
        participant.lock(tier_pks, nowait=False)
    _lock_cascade_rows(tier_pks, nowait=False)
    list(
        OrganizationMember.objects.select_for_update(of=("self",))
        .filter(tier__in=tier_pks)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    list(
        models.MembershipRecord.objects.select_for_update()
        .filter(tier__in=tier_pks)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


@dataclass(frozen=True)
class TierDeleteResult:
    """What a membership tier delete changed so that nothing opens to every member."""

    paused_ticket_tiers: list[TicketTier]
    narrowed: list[NarrowedRow]


def _is_lock_conflict(exc: OperationalError) -> bool:
    """True for a NOWAIT lock that another transaction holds (55P03) or a deadlock Postgres broke (40P01)."""
    return getattr(exc.__cause__, "sqlstate", None) in ("55P03", "40P01")


def _lock_cascade_rows(tier_pks: QuerySet[MembershipTier, t.Any], *, nowait: bool) -> None:
    """Lock the rows the cascade writes besides the links: granting ticket tiers, then tokens (pk order each)."""
    list(
        TicketTier.objects.select_for_update(no_key=True, nowait=nowait, of=("self",))
        .filter(grants_membership_tier__in=tier_pks)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    list(
        models.OrganizationToken.objects.select_for_update(nowait=nowait)
        .filter(membership_tier__in=tier_pks)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def delete_membership_tier(tier: MembershipTier, *, nowait: bool = False) -> TierDeleteResult:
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
    link row cascades away (#1823). Those ticket tiers get ``sales_paused=True`` instead, and
    ``paused_by_tier_delete=True`` so that a copy of the tier stays paused (#1837).
    A ticket tier with another restricting tier stays as it is. The participants (polls)
    narrow their rows the same way (#1838).

    Lock order, inside one transaction:

    1. ``TicketTier`` rows linked to the tier (``FOR NO KEY UPDATE``, by pk). This is the
       mode ``update_ticket_tier`` uses.
    2. The participants' rows (``Poll``, ``FOR NO KEY UPDATE``, by pk), then the other rows the cascade writes:
       the ticket tiers that grant this tier (``FOR NO KEY UPDATE``) and its tokens (``FOR UPDATE``), ``NOWAIT``.
    3. Member and record rows, in ``reopen_for_tier_deletion``.
    4. The ``MembershipTier`` row (``FOR UPDATE``). Link writers hold the ticket tier, poll
       and member locks, then take ``KEY SHARE`` on the membership tier at commit. This
       order cannot deadlock with them.
    5. With ``NOWAIT`` only: the granting ticket tiers and tokens again, the members and records again
       (#1841), then the tier's plans.

    After the tier lock, no new link to the tier can commit, so the second register pass
    finds every member and record that reached the tier after the first one. From the tier
    lock on, the delete never waits for a lock: a busy row gives the 409 retry. The admin
    bulk delete holds earlier tier rows, so it passes ``nowait=True`` for every step.

    The link sets are read before the locks and read again after the tier lock. A link
    added in between gives a 409, not a missed pause. A ticket tier unlinked in
    between is not paused.

    Args:
        tier: The tier to delete.
        nowait: Never wait for a lock. For a caller that already holds another tier row.

    Returns:
        The ticket tiers that were restricted only to this tier, paused ones included (they are paused now and no
        longer restricted), and the rows the participants narrowed.

    Raises:
        MembershipTierInUseError: 409 — a protected application or subscription still
            references the tier or one of its plans, or the rows linked to the tier
            changed or were busy during the delete.
    """
    try:
        with transaction.atomic():
            linked = tier.restricted_ticket_tiers
            locked_pks = set(
                TicketTier.objects.select_for_update(no_key=True, nowait=nowait, of=("self",))
                .filter(pk__in=list(linked.values_list("pk", flat=True)))
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            tier_pks = MembershipTier.objects.filter(pk=tier.pk).values("pk")
            participant_locks = [(p, p.lock(tier_pks, nowait=nowait)) for p in _PARTICIPANTS]
            # The cascade also updates the ticket tiers that grant this tier and deletes its tokens. Their writers
            # (a free checkout, a token claim) hold that row and need the tier row at commit: lock them now, without
            # waiting, so the delete never waits for them while it holds the tier row.
            _lock_cascade_rows(tier_pks, nowait=True)
            # SET_NULL on OrganizationMember.tier is a bulk UPDATE with no signals, so re-point
            # the register ourselves; a ProtectedError below rolls this back.
            member_register_service.reopen_for_tier_deletion(tier, nowait=nowait)
            if MembershipTier.objects.select_for_update(nowait=nowait).filter(pk=tier.pk).first() is None:
                raise MembershipTierInUseError(str(TIER_CHANGED_DURING_DELETE_MESSAGE))  # deleted meanwhile
            # A token or granting ticket tier committed after the lock above; none can link the tier from now on.
            _lock_cascade_rows(tier_pks, nowait=True)
            # Members and records that reached the tier after the first pass (#1841). NOWAIT: holding the tier
            # row, a wait could close a cycle with a writer that holds such a row and needs the tier at commit.
            member_register_service.reopen_for_tier_deletion(tier, nowait=True)
            # The cascade deletes the plans; a checkout that holds a plan row needs the tier at commit.
            list(
                models.MembershipSubscriptionPlan.objects.select_for_update(nowait=True)
                .filter(tier=tier)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            # The links as they are now, under the tier lock: a ticket tier unlinked meanwhile is not paused.
            current_pks = set(linked.values_list("pk", flat=True))
            if not current_pks <= locked_pks:
                raise MembershipTierInUseError(str(TIER_CHANGED_DURING_DELETE_MESSAGE))
            narrowed = [row for p, locked in participant_locks for row in p.narrow(tier, locked)]
            sole_pks = list(
                TicketTier.objects.filter(pk__in=current_pks)
                .annotate(restricting_count=Count("restricted_to_membership_tiers"))
                .filter(restricting_count=1)
                .values_list("pk", flat=True)
            )
            # QuerySet.update on purpose: save() runs full_clean, and an old invalid tier could block the delete.
            TicketTier.objects.filter(pk__in=sole_pks).update(
                sales_paused=True, paused_by_tier_delete=True, updated_at=timezone.now()
            )
            tier.delete()
    except ProtectedError as exc:
        if any(isinstance(obj, OrganizationMembershipRequest) for obj in exc.protected_objects):
            raise MembershipTierInUseError(str(TIER_HAS_APPLICATIONS_MESSAGE)) from exc
        raise MembershipTierInUseError(str(TIER_HAS_SUBSCRIPTIONS_MESSAGE)) from exc
    except OperationalError as exc:
        if not _is_lock_conflict(exc):
            raise
        raise MembershipTierInUseError(str(TIER_CHANGED_DURING_DELETE_MESSAGE)) from exc
    paused = list(TicketTier.objects.filter(pk__in=sole_pks).select_related("event").order_by("event__name", "name"))
    return TierDeleteResult(paused_ticket_tiers=paused, narrowed=narrowed)


def refused_membership_tiers(tiers: QuerySet[MembershipTier] | list[MembershipTier]) -> dict[MembershipTier, str]:
    """Find the tiers that ``delete_membership_tier`` would refuse, with the refusal message of each (#1840).

    The admin lists them as protected on its delete page, so the bulk action and the delete view refuse them before
    Django writes a log entry. It reads the same relations that PROTECT: an application on the tier or on one of its
    plans, then a subscription on one of its plans (``plan`` or ``pending_plan``). Applications win, as in the delete.
    It runs two queries, whatever the number of tiers.

    Args:
        tiers: The membership tiers that the admin is about to delete.

    Returns:
        The refused tiers, each with the text that ``delete_membership_tier`` gives in its 409.
    """
    by_pk = {tier.pk: tier for tier in tiers}
    applications = OrganizationMembershipRequest.objects.filter(
        Q(tier_id__in=by_pk) | Q(plan__tier_id__in=by_pk)
    ).values_list("tier_id", "plan__tier_id")
    application_tier_pks = {pk for pair in applications for pk in pair if pk in by_pk}
    subscribed = models.MembershipSubscription.objects.filter(
        Q(plan__tier_id__in=by_pk) | Q(pending_plan__tier_id__in=by_pk)
    ).values_list("plan__tier_id", "pending_plan__tier_id")
    subscription_tier_pks = {pk for pair in subscribed for pk in pair if pk in by_pk}
    refused: dict[MembershipTier, str] = {}
    for pk, tier in by_pk.items():
        if pk in application_tier_pks:
            refused[tier] = str(TIER_HAS_APPLICATIONS_MESSAGE)
        elif pk in subscription_tier_pks:
            refused[tier] = str(TIER_HAS_SUBSCRIPTIONS_MESSAGE)
    return refused
