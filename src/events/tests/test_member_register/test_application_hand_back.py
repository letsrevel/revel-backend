"""A hand-back of an entry-origin subscription keeps the application link but guards every use of it (#1874, round 3).

An applicant that claimed an invite got the register entry's never-paid subscription, and an approval of the
application reused it. After an unlink the row belongs to the entry (or to the next account). The application
keeps its link and status, but a cancel, a payment, a close or a sweep acts on the link only while the row is
still the applicant's (``subscription.user_id == application.user_id``).
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMembershipRequest,
)
from events.service import member_register_subscriptions
from events.service.member_register_linking import link_record
from events.service.member_register_reconciliation import unlink_record
from events.service.membership_manager import MembershipEligibilityService
from events.service.membership_manager.enums import MembershipNextStep, MembershipReasonCode
from events.service.membership_manager.service import cancel_application
from events.service.subscription.core import record_payment
from events.service.subscription.offline import close_unpaid_offline, open_offline_subscription
from events.tasks.subscriptions import expire_stale_approved_applications
from events.utils.subscription_payment import APPLICATION_PAYMENT_WINDOW_DAYS

from .conftest import RecordFactory

pytestmark = pytest.mark.django_db

SubStatus = MembershipSubscription.SubscriptionStatus
AppStatus = OrganizationMembershipRequest.Status


@pytest.fixture
def plan(link_tier: MembershipTier) -> MembershipSubscriptionPlan:
    """An OFFLINE plan on the register tier."""
    return MembershipSubscriptionPlan.objects.create(
        tier=link_tier,
        name="Yearly",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )


@pytest.fixture
def other_account(django_user_model: type[RevelUser]) -> RevelUser:
    """The account the entry is linked to after the first applicant."""
    return django_user_model.objects.create_user(
        username="next@example.com", email="next@example.com", password="pw", email_verified=True
    )


@pytest.fixture
def claimed(
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    make_record: RecordFactory,
    claimant: RevelUser,
) -> tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest]:
    """Entry R with a never-paid subscription S; the applicant claims R and staff approve the application (reuses S)."""
    record = make_record(invite_token="tok")
    sub = MembershipSubscription.objects.create(
        plan=plan, organization=organization, status=SubStatus.PENDING, record=record
    )
    application = OrganizationMembershipRequest.objects.create(
        organization=organization, user=claimant, plan=plan, tier=plan.tier
    )
    link_record(record, claimant, token="tok")
    open_offline_subscription(plan, claimant, application=application)
    record.refresh_from_db()
    application.refresh_from_db()
    assert application.subscription_id == sub.pk and application.status == AppStatus.APPROVED
    return record, sub, application


def _relink(record: MembershipRecord, account: RevelUser) -> None:
    record.refresh_from_db()
    record.invite_token = "tok2"
    record.save(update_fields=["invite_token"])
    link_record(record, account, token="tok2")


def test_unlink_keeps_the_application_link_and_status(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
) -> None:
    record, sub, application = claimed

    unlink_record(record, can_manage_subscriptions=True)

    application.refresh_from_db()
    assert application.subscription_id == sub.pk
    assert application.status == AppStatus.APPROVED
    sub.refresh_from_db()
    assert sub.user_id is None


def test_erased_account_hand_back_keeps_the_link_and_a_payment_settles_nothing(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], claimant: RevelUser
) -> None:
    _, sub, application = claimed

    assert member_register_subscriptions.hand_back_for_erased_account(claimant) == 1

    application.refresh_from_db()
    assert application.subscription_id == sub.pk
    assert application.status == AppStatus.APPROVED
    sub.refresh_from_db()
    assert sub.user_id is None
    record_payment(sub, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
    application.refresh_from_db()
    assert application.status == AppStatus.APPROVED  # an account-less row settles nothing


def test_cancelling_after_an_unlink_leaves_the_subscription_pending(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
) -> None:
    record, sub, application = claimed
    unlink_record(record, can_manage_subscriptions=True)
    application.refresh_from_db()

    cancelled = cancel_application(application)

    assert cancelled.status == AppStatus.CANCELLED
    assert cancelled.subscription_id == sub.pk
    sub.refresh_from_db()
    assert sub.status == SubStatus.PENDING


def test_payment_after_relink_to_another_account_does_not_settle_the_first_applicants_application(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], other_account: RevelUser
) -> None:
    record, sub, application = claimed
    unlink_record(record, can_manage_subscriptions=True)
    _relink(record, other_account)
    sub.refresh_from_db()
    assert sub.user_id == other_account.pk

    record_payment(sub, amount=Decimal("10.00"), currency="EUR", recorded_by=None)

    application.refresh_from_db()
    assert application.status == AppStatus.APPROVED  # not COMPLETED


def test_payment_after_relink_to_the_same_applicant_settles_the_application(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], claimant: RevelUser
) -> None:
    record, sub, application = claimed
    unlink_record(record, can_manage_subscriptions=True)
    _relink(record, claimant)
    sub.refresh_from_db()
    assert sub.user_id == claimant.pk

    record_payment(sub, amount=Decimal("10.00"), currency="EUR", recorded_by=None)

    application.refresh_from_db()
    assert application.status == AppStatus.COMPLETED


def test_cancelling_leaves_a_subscription_now_owned_by_another_account_alone(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], other_account: RevelUser
) -> None:
    """The application keeps its link, but the cancel skips a row it no longer owns."""
    record, sub, application = claimed
    unlink_record(record, can_manage_subscriptions=True)
    _relink(record, other_account)
    application.refresh_from_db()
    assert application.subscription_id == sub.pk

    cancelled = cancel_application(application)

    assert cancelled.status == AppStatus.CANCELLED
    sub.refresh_from_db()
    assert sub.status == SubStatus.PENDING
    assert sub.user_id == other_account.pk


def test_the_owner_still_cancels_their_own_never_paid_subscription(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
) -> None:
    _, sub, application = claimed

    cancel_application(application)

    sub.refresh_from_db()
    assert sub.status == SubStatus.CANCELLED


def test_close_unpaid_offline_on_a_row_owned_by_someone_else_leaves_the_application_alone(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], other_account: RevelUser
) -> None:
    record, sub, application = claimed
    unlink_record(record, can_manage_subscriptions=True)
    _relink(record, other_account)
    sub.refresh_from_db()
    MembershipSubscription.objects.filter(pk=sub.pk).update(status=SubStatus.CANCELLED)
    sub.refresh_from_db()

    close_unpaid_offline(sub)

    application.refresh_from_db()
    assert application.status == AppStatus.APPROVED


def test_close_unpaid_offline_still_cancels_the_owners_application(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
) -> None:
    _, sub, application = claimed
    MembershipSubscription.objects.filter(pk=sub.pk).update(status=SubStatus.CANCELLED)
    sub.refresh_from_db()

    close_unpaid_offline(sub)

    application.refresh_from_db()
    assert application.status == AppStatus.CANCELLED


def _age(application: OrganizationMembershipRequest) -> None:
    OrganizationMembershipRequest.objects.filter(pk=application.pk).update(
        updated_at=timezone.now() - timedelta(days=APPLICATION_PAYMENT_WINDOW_DAYS + 1)
    )


def test_sweep_cancels_an_approved_application_linked_to_a_live_row_owned_by_someone_else(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], other_account: RevelUser
) -> None:
    record, _, application = claimed
    unlink_record(record, can_manage_subscriptions=True)
    _relink(record, other_account)
    _age(application)

    assert expire_stale_approved_applications() == 1

    application.refresh_from_db()
    assert application.status == AppStatus.CANCELLED


def test_sweep_cancels_an_approved_application_linked_to_an_account_less_row(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
) -> None:
    record, _, application = claimed
    unlink_record(record, can_manage_subscriptions=True)
    _age(application)

    assert expire_stale_approved_applications() == 1


def test_sweep_leaves_an_application_linked_to_the_applicants_own_live_row(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
) -> None:
    _, _, application = claimed
    _age(application)

    assert expire_stale_approved_applications() == 0
    application.refresh_from_db()
    assert application.status == AppStatus.APPROVED


@pytest.fixture
def approval_required(organization: Organization) -> None:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.default_requires_membership_approval = True
    organization.save(
        update_fields=["visibility", "accept_membership_requests", "default_requires_membership_approval"]
    )


def _subscribe_verdict(
    organization: Organization, claimant: RevelUser, plan: MembershipSubscriptionPlan
) -> tuple[MembershipReasonCode | None, MembershipNextStep | None]:
    result = MembershipEligibilityService(
        user=claimant, organization=organization, tier=plan.tier, plan=plan
    ).check_eligibility()
    return result.reason_code, result.next_step


def test_after_an_unlink_the_applicant_must_apply_again(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
    organization: Organization,
    claimant: RevelUser,
    plan: MembershipSubscriptionPlan,
    approval_required: None,
) -> None:
    record, _, _ = claimed
    unlink_record(record, can_manage_subscriptions=True)

    assert _subscribe_verdict(organization, claimant, plan) == (
        MembershipReasonCode.REQUIRES_APPROVAL,
        MembershipNextStep.SUBMIT_APPLICATION,
    )


def test_after_a_relink_to_another_account_the_applicant_must_apply_again(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
    organization: Organization,
    claimant: RevelUser,
    plan: MembershipSubscriptionPlan,
    other_account: RevelUser,
    approval_required: None,
) -> None:
    record, _, _ = claimed
    unlink_record(record, can_manage_subscriptions=True)
    _relink(record, other_account)

    assert _subscribe_verdict(organization, claimant, plan)[0] == MembershipReasonCode.REQUIRES_APPROVAL


def test_after_staff_end_the_entry_the_applicant_must_apply_again(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
    organization: Organization,
    claimant: RevelUser,
    plan: MembershipSubscriptionPlan,
    approval_required: None,
) -> None:
    record, sub, _ = claimed
    unlink_record(record, can_manage_subscriptions=True)
    MembershipSubscription.objects.filter(pk=sub.pk).update(status=SubStatus.CANCELLED)

    assert _subscribe_verdict(organization, claimant, plan) == (
        MembershipReasonCode.REQUIRES_APPROVAL,
        MembershipNextStep.SUBMIT_APPLICATION,
    )


@pytest.mark.parametrize("method", ["FREE", "ONLINE"])
def test_a_moved_subscription_asks_for_a_new_approval_on_any_payment_method(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
    organization: Organization,
    claimant: RevelUser,
    plan: MembershipSubscriptionPlan,
    approval_required: None,
    method: str,
) -> None:
    """The handed-back OFFLINE row is not the applicant's: a FREE or ONLINE plan on the tier needs approval too."""
    record, _, _ = claimed
    unlink_record(record, can_manage_subscriptions=True)
    other_plan = MembershipSubscriptionPlan.objects.create(
        tier=plan.tier,
        name=f"Other {method}",
        price=Decimal("0") if method == "FREE" else Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.LIFETIME
        if method == "FREE"
        else MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=getattr(MembershipSubscriptionPlan.PaymentMethod, method),
    )

    assert _subscribe_verdict(organization, claimant, other_plan) == (
        MembershipReasonCode.REQUIRES_APPROVAL,
        MembershipNextStep.SUBMIT_APPLICATION,
    )


def test_an_own_terminal_subscription_still_passes_on_a_free_plan(
    organization: Organization,
    claimant: RevelUser,
    plan: MembershipSubscriptionPlan,
    approval_required: None,
) -> None:
    """Base behaviour (#1396): the terminal-link term stays OFFLINE-only; the applicant owns the row."""
    free_plan = MembershipSubscriptionPlan.objects.create(
        tier=plan.tier,
        name="Free",
        price=Decimal("0"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.LIFETIME,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.FREE,
    )
    sub = MembershipSubscription.objects.create(
        plan=plan, organization=organization, user=claimant, status=SubStatus.CANCELLED
    )
    OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=claimant,
        plan=plan,
        tier=plan.tier,
        status=AppStatus.APPROVED,
        subscription=sub,
    )

    assert _subscribe_verdict(organization, claimant, free_plan)[0] != MembershipReasonCode.REQUIRES_APPROVAL
