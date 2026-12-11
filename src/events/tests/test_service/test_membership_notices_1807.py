"""One notice per party for each outcome of a membership application (#1807).

``transaction=True`` module-wide: every notice goes through ``transaction.on_commit``, and
pytest-django rolls the wrapping transaction back, so those callbacks would never run.
"""

import typing as t
from decimal import Decimal
from unittest import mock

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import (
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
    OrganizationStaff,
    SubscriptionPaymentMethod,
)
from events.models.organization import PermissionMap, PermissionsSchema
from events.service import organization_service
from events.service.subscription import lifecycle as subscription_lifecycle
from events.service.subscription.stripe.sync import _ensure_active_member
from notifications.enums import NotificationType
from notifications.signals import notification_requested
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db(transaction=True)

NT = NotificationType
Omr = OrganizationMembershipRequest.Status


class Sent(t.NamedTuple):
    """One captured notification."""

    type: NotificationType
    user: RevelUser
    context: dict[str, t.Any]


@pytest.fixture
def sent() -> t.Iterator[list[Sent]]:
    calls: list[Sent] = []
    with mock.patch.object(
        notification_requested,
        "send",
        side_effect=lambda *a, **kw: calls.append(Sent(kw["notification_type"], kw["user"], kw.get("context", {}))),
    ):
        yield calls


def _of(sent: list[Sent], type_: NotificationType, user: RevelUser | None = None) -> list[Sent]:
    return [s for s in sent if s.type == type_ and (user is None or s.user == user)]


def _client(user: RevelUser) -> Client:
    client = Client()
    client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {RefreshToken.for_user(user).access_token}"  # type: ignore[attr-defined]
    return client


def _apply(
    user: RevelUser, org: Organization, tier: MembershipTier, plan: MembershipSubscriptionPlan | None = None
) -> t.Any:
    data: dict[str, str] = {"tier_id": str(tier.id)}
    if plan is not None:
        data["plan_id"] = str(plan.id)
    return _client(user).post(
        reverse("api:apply_for_membership", kwargs={"slug": org.slug}), data=data, content_type="application/json"
    )


@pytest.fixture
def org(organization: Organization) -> Organization:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save()
    return organization


@pytest.fixture
def free_tier(org: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=org, name="Free")


@pytest.fixture
def gated_tier(org: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=org, name="Vetted", requires_membership_approval=True)


def _plan(tier: MembershipTier, method: str, **kw: t.Any) -> MembershipSubscriptionPlan:
    return MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Plan",
        price=Decimal("0.00") if method == SubscriptionPaymentMethod.FREE else Decimal("10.00"),
        currency="EUR",
        period_unit="lifetime" if method == SubscriptionPaymentMethod.FREE else "month",
        payment_method=method,
        **kw,
    )


def test_approval_on_staff_get_request_notice_only(
    org: Organization,
    gated_tier: MembershipTier,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        assert _apply(nonmember_user, org, gated_tier).status_code == 201
    assert len(_of(sent, NT.MEMBERSHIP_REQUEST_CREATED, organization_owner_user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_JOINED)
    assert not [s for s in sent if s.user == nonmember_user]


def test_legacy_tierless_request_notifies_staff(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        organization_service.create_membership_request(org, nonmember_user)
    assert len(_of(sent, NT.MEMBERSHIP_REQUEST_CREATED, organization_owner_user)) == 1


def test_free_tier_auto_join_sends_joined_and_one_granted(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        assert _apply(nonmember_user, org, free_tier).status_code == 201
    joined = _of(sent, NT.MEMBERSHIP_JOINED, organization_owner_user)
    assert len(joined) == 1
    assert joined[0].context["tier_name"] == "Free"
    assert joined[0].context["member_email"] == nonmember_user.email
    assert len(_of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_REQUEST_CREATED)


def test_free_tier_rejoin_after_cancel_sends_one_granted_no_joined(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    OrganizationMember.objects.create(
        organization=org, user=nonmember_user, tier=free_tier, status=OrganizationMember.MembershipStatus.CANCELLED
    )
    sent.clear()
    with django_capture_on_commit_callbacks(execute=True):
        assert _apply(nonmember_user, org, free_tier).status_code == 201
    assert len(_of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_JOINED)  # a revival is not a first join
    assert not _of(sent, NT.MEMBERSHIP_CARD_UPDATED)


def test_repost_on_pending_row_does_not_resend_request_notice(
    org: Organization,
    gated_tier: MembershipTier,
    nonmember_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        _apply(nonmember_user, org, gated_tier)
        _apply(nonmember_user, org, gated_tier)
    assert len(_of(sent, NT.MEMBERSHIP_REQUEST_CREATED)) == 1


def _activate_online(
    application_id: t.Any, user: RevelUser, org: Organization, plan: MembershipSubscriptionPlan
) -> MembershipSubscription:
    subscription = MembershipSubscription.objects.create(
        user=user,
        plan=plan,
        organization=org,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
        stripe_subscription_id="sub_x",
    )
    OrganizationMembershipRequest.objects.filter(pk=application_id).update(subscription=subscription)
    return subscription


def test_paid_online_plan_joined_on_activation_once(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    plan = _plan(free_tier, SubscriptionPaymentMethod.ONLINE, stripe_product_id="p", stripe_price_id="pr")
    org.stripe_account_id = "acct_test_org"
    org.stripe_charges_enabled = True
    org.stripe_details_submitted = True
    org.save()
    with django_capture_on_commit_callbacks(execute=True):
        response = _apply(nonmember_user, org, free_tier, plan)
    assert response.status_code == 201, response.content
    assert not _of(sent, NT.MEMBERSHIP_JOINED)
    assert not _of(sent, NT.MEMBERSHIP_REQUEST_CREATED)
    subscription = _activate_online(response.json()["application"]["id"], nonmember_user, org, plan)

    with django_capture_on_commit_callbacks(execute=True):
        assert _ensure_active_member(subscription) == "created"
    assert len(_of(sent, NT.MEMBERSHIP_JOINED, organization_owner_user)) == 1
    assert len(_of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)) == 1

    with django_capture_on_commit_callbacks(execute=True):
        assert _ensure_active_member(subscription) == "existing"
    assert len(_of(sent, NT.MEMBERSHIP_JOINED)) == 1
    assert len(_of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)) == 1


def test_renewal_of_existing_member_sends_no_joined(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    plan = _plan(free_tier, SubscriptionPaymentMethod.ONLINE, stripe_product_id="p", stripe_price_id="pr")
    OrganizationMember.objects.create(organization=org, user=nonmember_user, tier=free_tier)
    subscription = MembershipSubscription.objects.create(
        user=nonmember_user,
        plan=plan,
        organization=org,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
        stripe_subscription_id="sub_x",
    )
    sent.clear()
    with django_capture_on_commit_callbacks(execute=True):
        assert _ensure_active_member(subscription) == "existing"
    assert not _of(sent, NT.MEMBERSHIP_JOINED)


@pytest.mark.parametrize(
    ("member_status", "expect_joined"),
    [
        (OrganizationMember.MembershipStatus.ACTIVE, 0),  # a plan change by a member is not a join
        (OrganizationMember.MembershipStatus.CANCELLED, 0),  # nor is a revival (the applicant gets RENEWAL_SUCCEEDED)
    ],
)
def test_paid_settle_of_existing_member_sends_no_joined(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    member_status: str,
    expect_joined: int,
) -> None:
    plan = _plan(free_tier, SubscriptionPaymentMethod.ONLINE, stripe_product_id="p", stripe_price_id="pr")
    OrganizationMember.objects.create(organization=org, user=nonmember_user, tier=free_tier, status=member_status)
    application = OrganizationMembershipRequest.objects.create(
        organization=org, user=nonmember_user, tier=free_tier, plan=plan, status=Omr.APPROVED
    )
    subscription = _activate_online(application.pk, nonmember_user, org, plan)
    sent.clear()
    with django_capture_on_commit_callbacks(execute=True):
        assert _ensure_active_member(subscription) == "existing"
    application.refresh_from_db()
    assert application.status == Omr.COMPLETED
    assert len(_of(sent, NT.MEMBERSHIP_JOINED)) == expect_joined


def test_offline_plan_apply_notifies_staff_once_and_payment_sends_no_joined(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    plan = _plan(free_tier, SubscriptionPaymentMethod.OFFLINE)
    with django_capture_on_commit_callbacks(execute=True):
        response = _apply(nonmember_user, org, free_tier, plan)
    assert response.status_code == 201, response.content
    assert len(_of(sent, NT.MEMBERSHIP_OFFLINE_JOINED, organization_owner_user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_REQUEST_CREATED)
    subscription = MembershipSubscription.objects.get(user=nonmember_user, organization=org)

    with django_capture_on_commit_callbacks(execute=True):
        subscription_lifecycle.record_payment(subscription, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
    assert not _of(sent, NT.MEMBERSHIP_JOINED)


def test_free_plan_subscribe_after_apply_sends_joined_once(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    plan = _plan(free_tier, SubscriptionPaymentMethod.FREE)
    with django_capture_on_commit_callbacks(execute=True):
        assert _apply(nonmember_user, org, free_tier, plan).status_code == 201
    assert not _of(sent, NT.MEMBERSHIP_JOINED)
    with django_capture_on_commit_callbacks(execute=True):
        response = _client(nonmember_user).post(
            reverse("api:subscribe_to_membership_plan", kwargs={"org_id": org.id}),
            data={"plan_id": str(plan.id)},
            content_type="application/json",
        )
    assert response.status_code == 201, response.content
    assert len(_of(sent, NT.MEMBERSHIP_JOINED, organization_owner_user)) == 1


@pytest.mark.parametrize("same_tier", [True, False])
def test_free_plan_subscribe_after_cancel_sends_one_granted_no_joined(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    same_tier: bool,
) -> None:
    """A revival through /subscribe: one welcome, no staff notice, no card-update notice (either tier)."""
    old_tier = free_tier if same_tier else MembershipTier.objects.create(organization=org, name="Old")
    OrganizationMember.objects.create(
        organization=org, user=nonmember_user, tier=old_tier, status=OrganizationMember.MembershipStatus.CANCELLED
    )
    plan = _plan(free_tier, SubscriptionPaymentMethod.FREE)
    with django_capture_on_commit_callbacks(execute=True):
        assert _apply(nonmember_user, org, free_tier, plan).status_code == 201
    sent.clear()
    with django_capture_on_commit_callbacks(execute=True):
        response = _client(nonmember_user).post(
            reverse("api:subscribe_to_membership_plan", kwargs={"org_id": org.id}),
            data={"plan_id": str(plan.id)},
            content_type="application/json",
        )
    assert response.status_code == 201, response.content
    member = OrganizationMember.objects.get(organization=org, user=nonmember_user)
    assert member.status == OrganizationMember.MembershipStatus.ACTIVE
    assert member.tier_id == free_tier.id
    assert len(_of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_JOINED)
    assert not _of(sent, NT.MEMBERSHIP_CARD_UPDATED)


def _staff(org: Organization, user: RevelUser, **perms: bool) -> OrganizationStaff:
    return OrganizationStaff.objects.create(
        organization=org,
        user=user,
        permissions=PermissionsSchema(default=PermissionMap(**perms)).model_dump(mode="json"),
    )


def test_joined_reaches_only_staff_with_manage_members(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    organization_staff_user: RevelUser,
    django_user_model: t.Type[RevelUser],
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    manager = django_user_model.objects.create_user(username="manager", email="m@example.com", password="pass")
    _staff(org, organization_staff_user, edit_organization=True)
    _staff(org, manager, manage_members=True)
    with django_capture_on_commit_callbacks(execute=True):
        assert _apply(nonmember_user, org, free_tier).status_code == 201
    assert len(_of(sent, NT.MEMBERSHIP_JOINED, manager)) == 1
    assert not _of(sent, NT.MEMBERSHIP_JOINED, organization_staff_user)


def test_pending_questionnaire_gate_sends_no_request_notice_yet(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A free tier with no approval step, gated only by a membership questionnaire, stays PENDING."""
    questionnaire = Questionnaire.objects.create(name="Q", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    org_q = OrganizationQuestionnaire.objects.create(
        organization=org,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )
    tier = MembershipTier.objects.create(organization=org, name="Quiz", membership_questionnaire=org_q)
    with django_capture_on_commit_callbacks(execute=True):
        assert _apply(nonmember_user, org, tier).status_code == 201
    application = OrganizationMembershipRequest.objects.get(organization=org, user=nonmember_user)
    assert application.status == Omr.PENDING
    assert not OrganizationMember.objects.filter(organization=org, user=nonmember_user).exists()
    assert not _of(sent, NT.MEMBERSHIP_REQUEST_CREATED)  # waits on the questionnaire evaluation, not on staff (#1818)
    assert not _of(sent, NT.MEMBERSHIP_JOINED)


def test_free_plan_for_paused_member_sends_no_welcome(
    org: Organization,
    free_tier: MembershipTier,
    nonmember_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A PAUSED member made ACTIVE by a FREE plan is not a revival: no MEMBERSHIP_GRANTED welcome."""
    from events.service.subscription.core import create_subscription

    plan = _plan(free_tier, SubscriptionPaymentMethod.FREE)
    OrganizationMember.objects.create(
        organization=org, user=nonmember_user, tier=free_tier, status=OrganizationMember.MembershipStatus.PAUSED
    )
    sent.clear()
    with django_capture_on_commit_callbacks(execute=True):
        create_subscription(plan, nonmember_user)
    assert not _of(sent, NT.MEMBERSHIP_GRANTED)


def test_request_notice_links_to_the_tenant_domain(
    org: Organization,
    gated_tier: MembershipTier,
    nonmember_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The review link follows the organization's frontend host, like the other staff notices."""
    with (
        mock.patch(
            "events.service.membership_manager.notifications.frontend_base_url_for",
            return_value="https://tenant.example",
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert _apply(nonmember_user, org, gated_tier).status_code == 201
    [request] = _of(sent, NT.MEMBERSHIP_REQUEST_CREATED)
    assert request.context["frontend_url"].startswith(f"https://tenant.example/org/{org.slug}/admin/members")
