"""Create an OFFLINE subscription on a register entry that has no account (#1874)."""

from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from common.utils import get_or_create_with_race_protection
from events.models import MembershipRecord, MembershipSubscription, MembershipSubscriptionPlan
from events.service.blacklist_service import is_email_hard_blacklisted
from events.service.subscription.core import InitialPayment, record_payment
from events.service.subscription.sales import ensure_plan_sales_capacity


def _refuse_unless_open_standard_accountless(record: MembershipRecord, plan: MembershipSubscriptionPlan) -> None:
    """Refuse (400) a locked register entry that cannot hold a subscription of ``plan``."""
    if record.organization_id != plan.tier.organization_id:
        raise HttpError(400, str(_("The plan does not belong to the organization of the register entry.")))
    if record.user_id is not None:
        raise HttpError(
            400, str(_("This register entry is linked to an account; open the subscription for the account instead."))
        )
    if (
        record.merged_into_id is not None
        or record.ended_reason == MembershipRecord.EndedReason.REVOKED
        or record.valid_until is not None
        or record.kind != MembershipRecord.Kind.STANDARD
    ):
        raise HttpError(
            400, str(_("Only an open, standard register entry without an account can hold a subscription."))
        )


def _refuse_unless_offline_plan_for_tier(record: MembershipRecord, plan: MembershipSubscriptionPlan) -> None:
    """Refuse (400) a plan that is not an active OFFLINE plan of the record's tier."""
    if plan.payment_method != MembershipSubscriptionPlan.PaymentMethod.OFFLINE:
        raise HttpError(400, str(_("Only an OFFLINE plan can be used for a register entry without an account.")))
    if not plan.is_active:
        raise HttpError(400, str(_("This plan is archived and no longer accepts new subscriptions.")))
    if plan.tier_id != record.tier_id:
        raise HttpError(400, str(_("The plan's tier must match the register entry's tier.")))


@transaction.atomic
def create_record_subscription(
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    *,
    initial_payment: InitialPayment | None = None,
) -> MembershipSubscription:
    """Create an OFFLINE subscription for an open, standard, account-less register entry.

    The subscription belongs to the entry (``user`` is empty). It makes no member, application or notice.
    With an initial payment, the first payment activates it. The entry row is locked NO KEY UPDATE, because
    the subscription insert takes KEY SHARE on it. The checks run on the locked row.
    """
    # The plan row before the record row: create_subscription with an initial payment holds the plan, then
    # reaches the record (adopt_unlinked_record). The capacity check does not depend on the record.
    ensure_plan_sales_capacity(plan)
    locked = MembershipRecord.objects.select_for_update(no_key=True, of=("self",)).get(pk=record.pk)
    _refuse_unless_open_standard_accountless(locked, plan)
    _refuse_unless_offline_plan_for_tier(locked, plan)
    if is_email_hard_blacklisted(plan.tier.organization, locked.email):
        raise HttpError(403, str(_("This person is blacklisted from the organization.")))
    if MembershipSubscription.objects.owned_by_record(locked.pk).live().exists():
        raise HttpError(400, str(_("This register entry already has an active subscription.")))

    subscription, created = get_or_create_with_race_protection(
        MembershipSubscription,
        Q(user__isnull=True, record=locked) & ~Q(status__in=MembershipSubscription.TERMINAL_STATUSES),
        defaults={
            "record": locked,
            "user": None,
            "plan": plan,
            "organization": plan.tier.organization,
            "status": MembershipSubscription.SubscriptionStatus.PENDING,
            "held_member": False,
        },
    )
    if not created:
        raise HttpError(400, str(_("This register entry already has an active subscription.")))

    if initial_payment is not None:
        record_payment(
            subscription,
            amount=initial_payment.amount,
            currency=initial_payment.currency,
            recorded_by=initial_payment.recorded_by,
            notes=initial_payment.notes,
            occurred_at=initial_payment.occurred_at,
            is_initial=True,
        )
        subscription.refresh_from_db()
    return subscription
