"""Organization membership concerns: membership requests, members, and staff."""

import typing as t
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Max, ProtectedError, Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.models import SiteSettings
from common.utils import get_or_create_with_race_protection, update_or_create_with_race_protection
from events import models
from events.exceptions import (
    AlreadyMemberError,
    MembershipApprovalRefusalCode,
    MembershipApprovalRefusedError,
    MembershipTierInUseError,
    PendingMembershipRequestExistsError,
    SubscriptionPlanChangeRefusalCode,
    SubscriptionPlanChangeRefusedError,
)
from events.models import (
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationStaff,
    PermissionsSchema,
    TicketTier,
)
from events.service.membership_manager.gates import require_full_profile_to_join
from events.service.membership_manager.notifications import notify_membership_request_created
from events.service.user_note_transfer import transfer_record_note
from events.utils.frontend_urls import frontend_base_url_for
from events.utils.membership_access import active_member_refused_plan, banned_memberships
from events.utils.subscription_payment import is_never_paid_offline

if t.TYPE_CHECKING:
    from events.schema import MembershipTierCreateSchema, MembershipTierUpdateSchema

# Intentional cross-module use of a private helper: the name is pinned by
# events/migrations/0001_initial.py (referenced as a field `default=`), so it
# cannot be renamed without breaking historical migrations.
from events.models.organization import _get_default_permissions
from events.service import blacklist_service, member_register_service, member_register_subscriptions
from events.service.subscription.offline import open_offline_subscription
from notifications.enums import NotificationType
from notifications.signals import notification_requested
from webhooks.service import org_events

# Tier-delete refusals (#804). Rendered by ``MembershipTierInUseError`` → 409.
TIER_HAS_APPLICATIONS_MESSAGE = _(
    "Cannot delete a tier that has membership applications. They are part of the organization's history."
)
TIER_HAS_SUBSCRIPTIONS_MESSAGE = _(
    "Cannot delete a tier whose plans still have subscriptions. Archive the plans instead."
)
# A ticket tier was linked to the membership tier while it was being deleted (#1823).
TIER_CHANGED_DURING_DELETE_MESSAGE = _("The ticket tiers of this membership tier changed during the delete. Try again.")


def create_membership_request(
    organization: Organization, user: RevelUser, message: str | None = None
) -> OrganizationMembershipRequest:
    """Create a membership request.

    Args:
        organization: The organization to request membership for.
        user: The user requesting membership.
        message: Optional message from the user.

    Returns:
        The created OrganizationMembershipRequest instance.

    Raises:
        HttpError: If the organization does not accept requests, or the user is blacklisted.
        AlreadyMemberError: If the user is already a member.
        PendingMembershipRequestExistsError: If a pending request already exists.
        MembershipApplicationIneligibleError: If the organization requires a full profile and the user lacks one.
    """
    if not organization.accept_membership_requests:
        raise HttpError(400, str(_("The organization does not accept new members.")))

    if blacklist_service.check_user_hard_blacklisted(user, organization):
        raise HttpError(403, str(_("You are not allowed to request membership for this organization.")))

    if models.OrganizationMember.objects.filter(organization=organization, user=user).exists():
        raise AlreadyMemberError

    # A duplicate pending request keeps its 400 (PendingMembershipRequestExistsError), so the profile check runs
    # only when none exists.
    if (
        organization.requires_full_profile
        and not OrganizationMembershipRequest.objects.filter(
            organization=organization,
            user=user,
            tier__isnull=True,
            status=OrganizationMembershipRequest.Status.PENDING,
        ).exists()
    ):
        require_full_profile_to_join(user, organization)

    # ``unique_pending_application_per_user_org_tier`` (partial, nulls_distinct=False)
    # turns a concurrent double-submit — double-click, or web + Telegram at once —
    # into an IntegrityError, so a plain exists()+create() would 500 instead of
    # returning the domain 409. The helper re-fetches the winner whether the race
    # surfaces as IntegrityError (INSERT) or ValidationError (full_clean's
    # validate_constraints, when the racing row is already committed).
    application, created = get_or_create_with_race_protection(
        OrganizationMembershipRequest,
        Q(
            organization=organization,
            user=user,
            tier__isnull=True,
            status=OrganizationMembershipRequest.Status.PENDING,
        ),
        {"organization": organization, "user": user, "message": message, "staff_notified_at": timezone.now()},
    )
    if not created:
        raise PendingMembershipRequestExistsError
    org_events.emit_membership_request_created(application)
    notify_membership_request_created(application)
    return application


def _assert_free_grant_allowed(membership_request: models.OrganizationMembershipRequest, *, force: bool) -> None:
    """Refuse a free grant that would clobber a paid or admin-imposed membership.

    Mirrors the guards ``membership_manager.service._complete_free_application``
    applies on the self-service path. The staff path needs them for the same
    reason and one extra: the per-tier partial unique constraint lets a stale
    tier-less PENDING application coexist with a tier-bearing one, so a queue row
    predating the user's subscription can still be approved months later.

    BANNED and hard-blacklisted users are refused **even with** ``force``: the
    free path's ``update_or_create(status=ACTIVE)`` would otherwise silently
    un-ban them, and lifting a ban has to stay a deliberate ``update_member`` /
    blacklist action rather than a side effect of clearing the application queue.
    The blacklist half mirrors ``subscription.stripe.sync._ensure_active_member``.

    Args:
        membership_request: The application being approved.
        force: Staff explicitly overrode the safety guards.

    Raises:
        HttpError: 403 when the user is BANNED or hard-blacklisted (regardless of
            ``force``).
        MembershipApprovalRefusedError: 400 (forceable) when the user holds a
            non-terminal subscription, or when their membership is PAUSED.
    """
    is_banned = (
        banned_memberships()
        .filter(organization_id=membership_request.organization_id, user_id=membership_request.user_id)
        .exists()
    )
    if is_banned:
        raise HttpError(
            403,
            str(
                _(
                    "This user is banned from the organization. Lift the ban from the members "
                    "list before approving an application."
                )
            ),
        )
    if blacklist_service.check_user_hard_blacklisted(membership_request.user, membership_request.organization):
        raise HttpError(
            403,
            str(
                _(
                    "This user is blacklisted from the organization. Remove them from the "
                    "blacklist before approving an application."
                )
            ),
        )

    if force:
        return

    has_subscription = (
        MembershipSubscription.objects.filter(
            organization_id=membership_request.organization_id,
            user_id=membership_request.user_id,
        )
        .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
        .exists()
    )
    if has_subscription:
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.SUBSCRIPTION_ACTIVE,
            str(
                _(
                    "This user has an active subscription; approving a free application would "
                    "overwrite their paid membership. Cancel the subscription first, or force the approval."
                )
            ),
        )
    is_paused = models.OrganizationMember.objects.filter(
        organization_id=membership_request.organization_id,
        user_id=membership_request.user_id,
        status=OrganizationMember.MembershipStatus.PAUSED,
    ).exists()
    if is_paused:
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.MEMBERSHIP_PAUSED,
            str(
                _(
                    "This membership is paused. Resume it instead of approving a free "
                    "application, or force the approval."
                )
            ),
        )


def _assert_link_fits_application(
    membership_request: models.OrganizationMembershipRequest, link_record: models.MembershipRecord | None
) -> None:
    if link_record is not None and membership_request.plan_id is not None:
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.LINK_PAID_APPLICATION,
            str(_("A paid application cannot be linked to a register entry yet.")),
        )


def _link_register_entry_to_applicant(
    record: models.MembershipRecord,
    membership_request: models.OrganizationMembershipRequest,
    effective_tier: MembershipTier | None = None,
    *,
    can_manage_subscriptions: bool = False,
) -> None:
    """Link ``record`` to the applicant; the access row written next makes the mirror see an open linked record.

    Moving a live account-less subscription to the applicant needs ``can_manage_subscriptions`` (403 otherwise).
    """
    applicant = membership_request.user
    # User -> subscriptions -> member -> record (#1874): the account first, as ``link_record`` does, so a subscribe
    # for the applicant (it holds this row while it inserts) is serialized with the transfer below.
    RevelUser.objects.select_for_update(no_key=True).filter(pk=applicant.pk).first()
    member_register_subscriptions.lock_register_transfer(record.organization_id, applicant.pk)
    first_subs = member_register_subscriptions.lock_record_subscriptions(record.pk, applicant.pk)
    list(
        OrganizationMember.objects.select_for_update(of=("self",)).filter(
            organization_id=membership_request.organization_id, user=applicant
        )
    )
    locked = (
        models.MembershipRecord.objects.select_for_update(of=("self",))
        .filter(pk=record.pk, organization_id=membership_request.organization_id)
        .first()
    )
    if locked is None:
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.LINK_UNAVAILABLE,
            str(_("This register entry does not belong to the organization.")),
        )
    if locked.user_id is not None or locked.merged_into_id is not None:
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.LINK_UNAVAILABLE, str(_("This register entry is already linked or merged."))
        )
    if locked.valid_until is not None or locked.kind != models.MembershipRecord.Kind.STANDARD:
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.LINK_UNAVAILABLE,
            str(_("Only an open standard register entry can be linked to an application.")),
        )
    if (
        models.MembershipRecord.objects.open()
        .filter(organization_id=locked.organization_id, user=applicant, kind=models.MembershipRecord.Kind.STANDARD)
        .exists()
    ):
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.APPLICANT_HAS_ENTRY,
            str(_("The applicant already has an open register entry.")),
        )
    if locked.valid_from > timezone.now():
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.LINK_FUTURE_DATED, str(_("This register entry starts in the future."))
        )
    if member_register_subscriptions.collides(locked, applicant):
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.APPLICANT_HAS_ENTRY,
            str(_("The register entry and the applicant each have a live subscription.")),
        )
    # A row committed since the first lock is not locked now (another transaction may hold it and wait for the record
    # lock we hold): the approval is refused and staff retry it.
    if member_register_subscriptions.new_accountless_since(first_subs, locked.pk):
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.LINK_UNAVAILABLE,
            str(_("This register entry changed while it was being updated; reload it and try again.")),
        )
    member_register_subscriptions.require_authority(
        member_register_subscriptions.accountless_rows_of(first_subs, locked.pk), can_manage_subscriptions
    )
    subs = first_subs
    tier_id = effective_tier.pk if effective_tier is not None else membership_request.tier_id
    if tier_id is not None and any(
        s.user_id is None and s.record_id == locked.pk and not s.is_terminal and s.plan.tier_id != tier_id for s in subs
    ):
        # The link makes the member ACTIVE on the approval tier; the first payment would reset it to the plan's tier.
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.LINK_UNAVAILABLE,
            str(_("The register entry's subscription is on another tier than the approval.")),
        )
    locked.user = applicant
    locked.invite_token = None
    locked.duplicate_claimant = None
    locked.linked_via = models.MembershipRecord.LinkMethod.APPROVAL
    locked.linked_at = timezone.now()
    update_fields = ["user", "invite_token", "duplicate_claimant", "linked_via", "linked_at", "updated_at"]
    submission = membership_request.questionnaire_submission
    if submission is not None and locked.questionnaire_submission_id is None:
        # Same evidence rule as an adopted record (member_register_service._settle_adopted).
        locked.questionnaire_submission = submission
        locked.accepted_at = submission.submitted_at or submission.created_at
        locked.questionnaire_name = submission.questionnaire.name
        update_fields += ["questionnaire_submission", "accepted_at", "questionnaire_name"]
    locked.save(update_fields=update_fields)
    transfer_record_note(locked, to_user_id=applicant.pk)
    member_register_subscriptions.transfer_to_account(locked, applicant, subs)


def _approve_paid_application(
    membership_request: models.OrganizationMembershipRequest,
    plan: models.MembershipSubscriptionPlan,
    effective_tier: MembershipTier,
) -> None:
    """Paid path: mark the application APPROVED.

    ONLINE awaits the member's /subscribe + checkout; OFFLINE opens the awaiting-payment subscription
    now (capacity/sales HttpErrors raise before any write).

    Raises:
        MembershipApprovalRefusedError: ``applicant_already_member``, not forceable. The applicant is an ACTIVE
            member with no live subscription and the plan is FREE: ``/subscribe`` would
            refuse it (#1518), so the application stays PENDING.
    """
    if active_member_refused_plan(membership_request.user, plan):
        raise MembershipApprovalRefusedError(
            MembershipApprovalRefusalCode.APPLICANT_ALREADY_MEMBER,
            str(_("The applicant is already an active member, so this plan cannot be approved for them.")),
        )
    if plan.payment_method == models.MembershipSubscriptionPlan.PaymentMethod.OFFLINE:
        open_offline_subscription(plan, membership_request.user, application=membership_request)
    membership_request.status = models.OrganizationMembershipRequest.Status.APPROVED
    update_fields = ["status", "decided_by"]
    if membership_request.tier_id is None:
        membership_request.tier = effective_tier
        update_fields.append("tier")
    membership_request.save(update_fields=update_fields)


@transaction.atomic
def approve_membership_request(
    membership_request: models.OrganizationMembershipRequest,
    decided_by: RevelUser,
    tier: MembershipTier | None = None,
    force: bool = False,
    link_record: models.MembershipRecord | None = None,
    can_manage_subscriptions: bool = False,
) -> None:
    """Approve a membership application.

    An explicitly passed ``tier`` wins over the application's pre-set one: the
    controller only forwards a tier when staff actually supplied ``tier_id``, so
    the applicant's self-selected tier still applies when they don't — but when
    staff disagree with that choice, their decision is what gets granted (and is
    written back onto the row, so the application doesn't advertise a tier the
    member never got). At least one of the two must be present.

    Behavior:
    - Application carries no plan → COMPLETED + OrganizationMember created at the chosen tier.
    - Application carries an ONLINE plan → APPROVED; the member then pays via
      ``POST /subscribe`` (which re-runs the gates), and the Stripe activation
      settles the row COMPLETED. No membership is granted here.
    - Application carries an OFFLINE plan → APPROVED and linked to a freshly opened PENDING
      subscription (the member is held as AWAITING_PAYMENT); the first recorded payment
      activates it. A capacity/sales refusal raises 400 and leaves the application PENDING.

    Args:
        membership_request: The application to approve.
        decided_by: The staff member approving it.
        tier: Tier to grant. Overrides the application's own tier when given.
        force: Bypass the free-path safety guards. Staff may legitimately want to
            comp a paying subscriber or correct a tier; without this the guards
            would make that impossible. Does not bypass the BANNED / blacklist
            refusals — see :func:`_assert_free_grant_allowed`.
        link_record: An unlinked open STANDARD register entry of the organization to link to the
            applicant instead of opening a new one (free path only).
        can_manage_subscriptions: Whether staff hold ``manage_subscriptions``. Linking an entry that has a live
            account-less subscription moves it to the applicant, which needs it (403 otherwise).
    """
    effective_tier = tier or membership_request.tier
    if effective_tier is None:
        raise HttpError(400, str(_("A tier must be specified to approve this application.")))
    if effective_tier.organization_id != membership_request.organization_id:
        raise HttpError(400, str(_("Tier must belong to the same organization.")))
    if membership_request.status != models.OrganizationMembershipRequest.Status.PENDING:
        raise HttpError(400, str(_("Only pending applications can be approved.")))

    _assert_link_fits_application(membership_request, link_record)

    membership_request.decided_by = decided_by
    plan = membership_request.plan

    if plan is None:
        _assert_free_grant_allowed(membership_request, force=force)
        if link_record is not None:
            _link_register_entry_to_applicant(
                link_record, membership_request, effective_tier, can_manage_subscriptions=can_manage_subscriptions
            )
        # Free path: complete now.
        membership_request.status = models.OrganizationMembershipRequest.Status.COMPLETED
        update_fields = ["status", "decided_by"]
        if membership_request.tier_id != effective_tier.pk:
            # Tier-less legacy row, or staff overrode the applicant's choice —
            # record the tier that was actually granted.
            membership_request.tier = effective_tier
            update_fields.append("tier")
        membership_request.save(update_fields=update_fields)

        with member_register_service.record_source(
            models.MembershipRecord.Source.APPLICATION,
            questionnaire_submission=membership_request.questionnaire_submission,
        ):
            member, _created = update_or_create_with_race_protection(
                models.OrganizationMember,
                {"organization": membership_request.organization, "user": membership_request.user},
                {"tier": effective_tier, "status": OrganizationMember.MembershipStatus.ACTIVE},
            )
        member.full_clean()
    else:
        _approve_paid_application(membership_request, plan, effective_tier)

    def send_approval_notification() -> None:
        frontend_base_url = frontend_base_url_for(membership_request.organization)
        path = "membership" if membership_request.plan_id is not None else ""
        notification_requested.send(
            sender=models.OrganizationMembershipRequest,
            user=membership_request.user,
            notification_type=NotificationType.MEMBERSHIP_REQUEST_APPROVED,
            context={
                "organization_id": str(membership_request.organization_id),
                "organization_name": membership_request.organization.name,
                "frontend_url": f"{frontend_base_url}/org/{membership_request.organization.slug}/{path}".rstrip("/"),
            },
        )

    # OFFLINE paid approvals are announced by MEMBERSHIP_PAYMENT_REQUESTED instead.
    offline = models.MembershipSubscriptionPlan.PaymentMethod.OFFLINE
    is_offline_paid = plan is not None and plan.payment_method == offline
    if not is_offline_paid:
        transaction.on_commit(send_approval_notification)


def reject_membership_request(request: models.OrganizationMembershipRequest, decided_by: RevelUser) -> None:
    """Reject a membership request.

    Only PENDING applications can be rejected, mirroring
    :func:`approve_membership_request`. Without the guard a COMPLETED row could
    be flipped to REJECTED while the member stays ACTIVE — the membership
    survives, but ``/me/applications`` and ``ApplicationStatusGate`` start
    telling the user they were rejected. The same holds for legacy APPROVED
    rows, which under the pre-#774 flow also carry a live member.
    """
    if request.status != models.OrganizationMembershipRequest.Status.PENDING:
        raise HttpError(400, str(_("Only pending applications can be rejected.")))

    request.status = models.OrganizationMembershipRequest.Status.REJECTED
    request.decided_by = decided_by
    request.save(update_fields=["status", "decided_by"])

    # Send rejection notification
    def send_rejection_notification() -> None:
        frontend_base_url = SiteSettings.get_solo().frontend_base_url
        notification_requested.send(
            sender=models.OrganizationMembershipRequest,
            user=request.user,
            notification_type=NotificationType.MEMBERSHIP_REQUEST_REJECTED,
            context={
                "organization_id": str(request.organization_id),
                "organization_name": request.organization.name,
                "frontend_url": f"{frontend_base_url}/organizations",
            },
        )

    transaction.on_commit(send_rejection_notification)


@transaction.atomic
def remove_member(organization: Organization, user: RevelUser) -> None:
    """Remove a member from an organization.

    Cancels any live subscription first: without it the next ``invoice.paid``
    re-creates the deleted member as ACTIVE, silently undoing the removal while
    Stripe keeps billing (see ``cancel_subscriptions_for_membership_loss``).
    """
    # Lock order: subscription -> member -> record (see "Lock order" in docs/engineering-notes.md).
    lock_live_subscriptions(user.pk, organization.pk)
    member = get_object_or_404(
        OrganizationMember.objects.select_for_update(of=("self",)), organization=organization, user=user
    )
    from events.service.subscription import lifecycle as subscription_lifecycle  # lazy: avoid cycle

    # Close first: the subscription cancel below would otherwise close the record as CANCELLED.
    member_register_service.close_standard_record(
        organization.pk, user.pk, reason=models.MembershipRecord.EndedReason.REMOVED
    )
    # A removed person is not barred: they may join or apply again.
    subscription_lifecycle.cancel_subscriptions_for_membership_loss(user, organization, rejoinable=True)
    member.delete()


def _mirror_status_to_subscriptions(member: OrganizationMember, status: OrganizationMember.MembershipStatus) -> None:
    """Mirror a staff-imposed membership status onto the member's live subscriptions.

    Without this the member row and the subscription disagree, and the
    subscription always wins: ``sync_member_from_subscription`` fires on *every*
    subscription save (renewals bump the period), so the next ``invoice.paid``
    flips the member back to ACTIVE — silently undoing the staff action while
    Stripe keeps charging for access the member no longer has.

    * BANNED / CANCELLED — both are revocations (``OrganizationQuerySet.for_user``
      treats CANCELLED as "not a member"), so they terminalize the subscription
      exactly like ``remove_member`` and the blacklist path.
    * PAUSED — pauses the subscription too (``pause_collection`` on Stripe for
      ONLINE plans), so nobody is charged while suspended. Subscriptions
      ``pause_subscription`` refuses are skipped rather than raising, because
      neither refusal leaves money on the table: a subscription already
      scheduled for cancellation stops billing at the period boundary, and an
      ONLINE row with no Stripe link has never billed anything.
    * ACTIVE — deliberately not mirrored. Resuming billing is an explicit act;
      staff use the subscription resume endpoint for it.
    """
    from events.service.subscription import lifecycle as subscription_lifecycle  # lazy: avoid cycle

    if status in (OrganizationMember.MembershipStatus.BANNED, OrganizationMember.MembershipStatus.CANCELLED):
        subscription_lifecycle.cancel_subscriptions_for_membership_loss(
            member.user, member.organization, rejoinable=status != OrganizationMember.MembershipStatus.BANNED
        )
        return

    if status != OrganizationMember.MembershipStatus.PAUSED:
        return

    subscriptions = (
        MembershipSubscription.objects.filter(user=member.user, organization=member.organization)
        .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
        .select_related("plan")
    )
    for subscription in subscriptions:
        if subscription.cancel_at_period_end or is_never_paid_offline(subscription):
            continue
        if (
            subscription.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.ONLINE
            and not subscription.stripe_subscription_id
        ):
            continue
        subscription_lifecycle.pause_subscription(subscription)


def _ensure_tier_not_locked_by_subscription(member: OrganizationMember, tier: MembershipTier | None) -> None:
    """Refuse a manual tier change that would diverge from a live subscription's plan tier.

    The tier follows the plan (``sync_member_from_subscription``), so staff change the
    subscription's plan instead. Setting the tier to exactly the plan's tier is allowed.

    Raises:
        SubscriptionPlanChangeRefusedError: (409) a live subscription's plan tier differs from ``tier``.
    """
    plan_tier_id = (
        MembershipSubscription.objects.filter(user_id=member.user_id, organization_id=member.organization_id)
        .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
        .values_list("plan__tier_id", flat=True)
        .first()
    )
    if plan_tier_id is not None and (tier is None or tier.pk != plan_tier_id):
        raise SubscriptionPlanChangeRefusedError(
            SubscriptionPlanChangeRefusalCode.TIER_FOLLOWS_SUBSCRIPTION,
            str(_("This member's tier follows their subscription plan. Change the subscription's plan instead.")),
        )


def lock_live_subscriptions(user_id: UUID, organization_id: UUID) -> None:
    """Lock the user's live subscriptions for the org, in pk order (two staff requests cannot cross).

    The branch-wide lock order is user -> subscription -> member -> (register / application), the same as
    ``record_payment``. Any caller that is going to reach :func:`update_member` must call this *before* it
    locks the member or register rows itself; ``update_member`` re-takes these locks, which is a no-op for
    a transaction that already holds them.
    """
    list(
        MembershipSubscription.objects.select_for_update(of=("self",))
        .filter(user_id=user_id, organization_id=organization_id)
        .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def _lock_member_for_update(member: OrganizationMember) -> None:
    """Lock the member's live subscriptions, then the member row, and reload ``member`` from it.

    Lock order is subscription -> member (see :func:`lock_live_subscriptions`): ``update_member`` goes on to
    cancel subscriptions, which locks them *after* the member; taking the member first would invert that order
    and could deadlock against a concurrent payment. The reload makes the status checks that follow see a
    concurrent change.
    """
    lock_live_subscriptions(member.user_id, member.organization_id)
    get_object_or_404(OrganizationMember.objects.select_for_update(of=("self",)), pk=member.pk)
    member.refresh_from_db()


@transaction.atomic
def update_member(
    member: OrganizationMember,
    *,
    status: OrganizationMember.MembershipStatus | None = None,
    tier: MembershipTier | None = None,
    clear_tier: bool = False,
) -> OrganizationMember:
    """Update a member's status and/or tier.

    A status that revokes or suspends membership is mirrored onto the member's
    subscriptions (see :func:`_mirror_status_to_subscriptions`) — otherwise the
    next renewal keeps billing and overwrites the staff decision. For a member
    awaiting their first offline payment, CANCELLED / BANNED therefore also close the
    never-paid subscription and its application (via the subscription signal); PAUSED
    is refused with 400, as there is nothing to pause yet (and ACTIVE, which only a recorded payment grants).

    ``@transaction.atomic`` makes the member write and the mirroring one unit.
    Without it, a Stripe failure during the mirror (``pause_online_subscription``
    raises ``HttpError(502)``) left the member PAUSED locally while Stripe kept
    collecting: ninja catches ``HttpError`` *inside* the view, so no exception
    reaches the ``ATOMIC_REQUESTS`` wrapper and the request commits anyway. The
    savepoint rolls the member row back instead, so a 502 means nothing changed.
    Post-commit Stripe calls are unaffected — an ``on_commit`` callback
    registered inside a savepoint that is released still fires on the outer
    commit (see ``cancel_subscriptions_for_membership_loss``).

    Args:
        member: The OrganizationMember instance to update
        status: New membership status (if provided)
        tier: New membership tier (if provided)
        clear_tier: If True, sets tier to None

    Returns:
        Updated OrganizationMember instance
    """
    if status == OrganizationMember.MembershipStatus.AWAITING_PAYMENT:
        raise HttpError(400, str(_("This status is set by the system.")))
    _lock_member_for_update(member)
    if member.status == OrganizationMember.MembershipStatus.AWAITING_PAYMENT and status not in (
        None,
        OrganizationMember.MembershipStatus.CANCELLED,
        OrganizationMember.MembershipStatus.BANNED,
    ):
        # The only staff exits from an unpaid hold are closing it (cancel / ban) or recording the payment.
        if status == OrganizationMember.MembershipStatus.PAUSED:
            raise HttpError(
                400, str(_("A member awaiting their first payment can't be paused. Cancel their request instead."))
            )
        raise HttpError(400, str(_("Record their first payment to activate this member.")))
    if clear_tier or tier is not None:
        _ensure_tier_not_locked_by_subscription(member, tier)

    updated_fields = []

    if status is not None:
        member.status = status
        updated_fields.append("status")

    if clear_tier:
        member.tier = None
        updated_fields.append("tier")
    elif tier is not None:
        member.tier = tier
        updated_fields.append("tier")

    if updated_fields:
        member.save(update_fields=updated_fields)

    if status is not None:
        _mirror_status_to_subscriptions(member, status)
        # The subscription saves above run ``sync_member_from_subscription``,
        # which may rewrite the member row (tier follows the plan) — re-read so
        # the response is not stale.
        member.refresh_from_db()

    return member


def validate_membership_questionnaire(organization: Organization, questionnaire_id: UUID) -> None:
    """Ensure ``questionnaire_id`` names a MEMBERSHIP questionnaire owned by ``organization``.

    Mirrors the model-level ``clean()`` rules (org-scoped, MEMBERSHIP type) but runs before
    ``save()`` so callers get a clean 400 for a cross-org, wrong-type, or non-existent id —
    the model ``clean()`` would 500 on the last case when it dereferences the FK.

    Args:
        organization: The organization the questionnaire must belong to.
        questionnaire_id: The candidate ``OrganizationQuestionnaire`` id.

    Raises:
        HttpError 400: If no matching MEMBERSHIP questionnaire exists for the organization.
    """
    # Lock the row so a concurrent retype (see ``_validate_membership_retype``) can't slip in
    # between this type check and the caller saving the reference.
    exists = (
        models.OrganizationQuestionnaire.objects.select_for_update()
        .filter(
            pk=questionnaire_id,
            organization=organization,
            questionnaire_type=models.OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
        )
        .exists()
    )
    if not exists:
        raise HttpError(
            400,
            str(_("The membership questionnaire must belong to this organization and be of type MEMBERSHIP.")),
        )


@transaction.atomic
def create_membership_tier(organization: Organization, payload: "MembershipTierCreateSchema") -> MembershipTier:
    """Create a membership tier, appending it at the bottom of the organization's ordering.

    Model ordering is ["organization", "display_order", "name"], so a new tier left at
    display_order 0 would sort to the top (see #514). We lock the organization row first so
    concurrent creates for the same org serialize and cannot read the same max; ATOMIC_REQUESTS
    keeps the lock until the request commits, after the tier is persisted below.

    Args:
        organization: The organization to create the tier for.
        payload: The validated ``MembershipTierCreateSchema`` payload.

    Returns:
        The created ``MembershipTier``, appended after any existing tiers.
    """
    if payload.membership_questionnaire_id:
        validate_membership_questionnaire(organization, payload.membership_questionnaire_id)
    Organization.objects.select_for_update().filter(pk=organization.pk).first()
    current_max = MembershipTier.objects.filter(organization=organization).aggregate(m=Max("display_order"))["m"]
    display_order = 0 if current_max is None else current_max + 1
    return MembershipTier.objects.create(organization=organization, display_order=display_order, **payload.model_dump())


@transaction.atomic
def update_membership_tier(tier: MembershipTier, payload: "MembershipTierUpdateSchema") -> MembershipTier:
    """Update a membership tier, validating any membership-questionnaire override first.

    The tier-level questionnaire (when set) must belong to the tier's organization and be of
    type MEMBERSHIP; a NULL override clears it (inherit the org default). Delegates the field
    write to ``update_db_instance`` (locked, ``exclude_unset`` so tri-state fields keep their
    "not provided vs explicit null" distinction).

    Eligibility gates and subscription plans coexist on a tier: ``/subscribe``
    runs the full gate stack before opening Checkout, so enabling a gate on a
    monetized tier is enforced, not inert.

    Args:
        tier: The tier to update.
        payload: The validated ``MembershipTierUpdateSchema`` payload.

    Returns:
        The updated ``MembershipTier``.

    Raises:
        HttpError 400: If ``membership_questionnaire_id`` is not a MEMBERSHIP questionnaire for the org.
    """
    from events.service import update_db_instance

    data = payload.model_dump(exclude_unset=True)
    if data.get("membership_questionnaire_id"):
        validate_membership_questionnaire(tier.organization, data["membership_questionnaire_id"])
    return update_db_instance(tier, payload)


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


@transaction.atomic
def reorder_membership_tiers(organization: Organization, tier_ids: list[UUID]) -> None:
    """Reorder an organization's membership tiers by setting display_order from list position.

    Args:
        organization: The organization whose tiers are being reordered.
        tier_ids: Ordered list of tier UUIDs representing the desired display order.

    Raises:
        HttpError 400: If tier_ids don't match the organization's tiers exactly.
    """
    existing_ids = set(MembershipTier.objects.filter(organization=organization).values_list("id", flat=True))

    if set(tier_ids) != existing_ids:
        raise HttpError(400, str(_("Tier IDs must match all tiers for this organization exactly.")))

    tiers_to_update = [MembershipTier(pk=tier_id, display_order=index) for index, tier_id in enumerate(tier_ids)]
    MembershipTier.objects.bulk_update(tiers_to_update, ["display_order"])


@transaction.atomic
def add_staff(
    organization: Organization, user: RevelUser, permissions: PermissionsSchema | None = None
) -> OrganizationStaff:
    """Add a staff member to an organization.

    Raises:
        AlreadyMemberError: If the user is already a staff member.
        HttpError: 400 if the user is hard-blacklisted in the organization (the owner is exempt, as for bans).
    """
    blacklist_service.lock_organization_for_staff_changes(organization)
    if OrganizationStaff.objects.filter(organization=organization, user=user).exists():
        raise AlreadyMemberError(str(_("User is already a staff member of this organization.")))
    if organization.owner_id != user.pk and blacklist_service.check_user_hard_blacklisted(user, organization):
        raise HttpError(400, str(_("A blacklisted person cannot be made staff.")))

    permission_data = permissions.model_dump(mode="json") if permissions else _get_default_permissions()

    # Snapshot invalidation (#884) now happens in the OrganizationStaff signal receivers (#886).
    return OrganizationStaff.objects.create(organization=organization, user=user, permissions=permission_data)


def remove_staff(organization: Organization, user: RevelUser) -> None:
    """Remove a staff member from an organization."""
    staff = get_object_or_404(OrganizationStaff, organization=organization, user=user)
    staff.delete()


def update_staff_permissions(staff_member: OrganizationStaff, permissions: PermissionsSchema) -> OrganizationStaff:
    """Update the permissions for a staff member."""
    staff_member.permissions = permissions.model_dump(mode="json")
    staff_member.save()
    return staff_member
