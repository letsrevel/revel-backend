"""``POST /organization-admin/{slug}/member-register/{record_id}/subscriptions`` (#1874)."""

import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationStaff,
)

from .conftest import RecordFactory, make_client

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

Method = MembershipSubscriptionPlan.PaymentMethod
SEND = "notifications.signals.notification_requested.send"


@pytest.fixture
def flag_on() -> t.Iterator[None]:
    """Turn the feature flag on for the test."""
    with override_settings(FEATURE_ACCOUNTLESS_SUBSCRIPTIONS=True):
        yield


@pytest.fixture
def make_plan(link_tier: MembershipTier) -> t.Callable[..., MembershipSubscriptionPlan]:
    """Create a plan on the record's tier (override any field through kwargs)."""

    def _make(**extra: t.Any) -> MembershipSubscriptionPlan:
        fields: dict[str, t.Any] = {
            "tier": link_tier,
            "name": "Offline Gold",
            "price": Decimal("10.00"),
            "currency": "EUR",
            "period_unit": MembershipSubscriptionPlan.PeriodUnit.MONTH,
            "period_count": 1,
            "payment_method": Method.OFFLINE,
        }
        fields.update(extra)
        return MembershipSubscriptionPlan.objects.create(**fields)

    return _make


@pytest.fixture
def plan(make_plan: t.Callable[..., MembershipSubscriptionPlan]) -> MembershipSubscriptionPlan:
    """An OFFLINE plan on the tier of ``record``."""
    return make_plan()


@pytest.fixture
def record(make_record: RecordFactory) -> MembershipRecord:
    """An open STANDARD entry without an account."""
    return make_record()


def _url(organization: Organization, record: MembershipRecord) -> str:
    return reverse("api:create_record_subscription", kwargs={"slug": organization.slug, "record_id": record.pk})


def _post(
    client: Client,
    organization: Organization,
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    **extra: t.Any,
) -> t.Any:
    body = {"plan_id": str(plan.pk), **extra}
    return client.post(_url(organization, record), data=body, content_type="application/json")


def _staff_client(organization: Organization, user: RevelUser, **permissions: bool) -> Client:
    OrganizationStaff.objects.create(organization=organization, user=user, permissions={"default": permissions})
    return make_client(user)


def test_create_opens_a_pending_subscription_without_member_or_notice(
    owner_client: Client,
    organization: Organization,
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The entry gets a PENDING subscription. No member is made and no notification goes out."""
    with patch(SEND) as send, django_capture_on_commit_callbacks(execute=True):
        response = _post(owner_client, organization, record, plan)
    assert response.status_code == 201, response.content
    body = response.json()
    assert body["user_id"] is None
    assert body["record_id"] == str(record.pk)
    assert body["status"] == "pending"
    sub = MembershipSubscription.objects.get(pk=body["id"])
    assert sub.user_id is None
    assert sub.record_id == record.pk
    assert sub.held_member is False
    assert not OrganizationMember.objects.filter(organization=organization).exclude(user=organization.owner).exists()
    assert not MembershipPayment.objects.exists()
    send.assert_not_called()


def test_create_with_initial_payment_activates_it(
    owner_client: Client,
    organization: Organization,
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """An initial payment activates the subscription and sets the period. Still no member, no notice."""
    with patch(SEND) as send, django_capture_on_commit_callbacks(execute=True):
        response = _post(
            owner_client, organization, record, plan, initial_payment_amount="10.00", initial_payment_currency="EUR"
        )
    assert response.status_code == 201, response.content
    sub = MembershipSubscription.objects.get(pk=response.json()["id"])
    assert sub.status == MembershipSubscription.SubscriptionStatus.ACTIVE
    assert sub.current_period_start is not None
    assert sub.current_period_end is not None
    assert sub.user_id is None
    assert MembershipPayment.objects.filter(subscription=sub).count() == 1
    assert not OrganizationMember.objects.filter(organization=organization).exclude(user=organization.owner).exists()
    send.assert_not_called()


def test_flag_off_answers_404(
    owner_client: Client, organization: Organization, record: MembershipRecord, plan: MembershipSubscriptionPlan
) -> None:
    """The same request is 201 with the flag on and 404 with it off."""
    with override_settings(FEATURE_ACCOUNTLESS_SUBSCRIPTIONS=False):
        assert _post(owner_client, organization, record, plan).status_code == 404
    assert not MembershipSubscription.objects.exists()
    assert _post(owner_client, organization, record, plan).status_code == 201


@pytest.mark.parametrize("method", [Method.FREE, Method.ONLINE])
def test_non_offline_plan_is_refused(
    owner_client: Client,
    organization: Organization,
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    make_plan: t.Callable[..., MembershipSubscriptionPlan],
    method: str,
) -> None:
    """Only an OFFLINE plan is allowed."""
    assert _post(owner_client, organization, record, plan).status_code == 201
    MembershipSubscription.objects.all().delete()
    price = Decimal("0") if method == Method.FREE else Decimal("10.00")
    period = {"period_unit": MembershipSubscriptionPlan.PeriodUnit.LIFETIME} if method == Method.FREE else {}
    other = make_plan(name=f"{method} plan", payment_method=method, price=price, **period)
    response = _post(owner_client, organization, record, other)
    assert response.status_code == 400, response.content
    assert not MembershipSubscription.objects.exists()


def test_archived_plan_is_refused(
    owner_client: Client, organization: Organization, record: MembershipRecord, plan: MembershipSubscriptionPlan
) -> None:
    """An archived plan takes no new subscription."""
    archived_ok = _post(owner_client, organization, record, plan)
    assert archived_ok.status_code == 201
    MembershipSubscription.objects.all().delete()
    plan.is_active = False
    plan.save(update_fields=["is_active"])
    assert _post(owner_client, organization, record, plan).status_code == 400


def test_plan_of_another_org_is_404(
    owner_client: Client,
    organization: Organization,
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    django_user_model: type[RevelUser],
) -> None:
    """A plan of another organization is not found."""
    assert _post(owner_client, organization, record, plan).status_code == 201
    MembershipSubscription.objects.all().delete()
    other_org = Organization.objects.create(
        name="Other", slug="other", owner=django_user_model.objects.create_user(username="o2", email="o2@example.com")
    )
    other_tier = MembershipTier.objects.create(organization=other_org, name="Other tier")
    other_plan = MembershipSubscriptionPlan.objects.create(
        tier=other_tier, name="P", price=Decimal("5"), currency="EUR", payment_method=Method.OFFLINE
    )
    assert _post(owner_client, organization, record, other_plan).status_code == 404


def test_record_of_another_org_is_404(
    owner_client: Client,
    organization: Organization,
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    django_user_model: type[RevelUser],
) -> None:
    """A register entry of another organization is not found."""
    assert _post(owner_client, organization, record, plan).status_code == 201
    MembershipSubscription.objects.all().delete()
    other_org = Organization.objects.create(
        name="Other", slug="other", owner=django_user_model.objects.create_user(username="o2", email="o2@example.com")
    )
    other_tier = MembershipTier.objects.create(organization=other_org, name="Other tier")
    foreign = MembershipRecord.objects.create(
        organization=other_org,
        user=None,
        full_name="F",
        email="f@example.com",
        tier=other_tier,
        tier_name="Other tier",
        valid_from=timezone.now(),
        source=MembershipRecord.Source.MANUAL,
    )
    assert _post(owner_client, organization, foreign, plan).status_code == 404


def test_plan_tier_must_match_record_tier(
    owner_client: Client,
    organization: Organization,
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    make_plan: t.Callable[..., MembershipSubscriptionPlan],
) -> None:
    """A plan of another tier of the same organization is refused."""
    assert _post(owner_client, organization, record, plan).status_code == 201
    MembershipSubscription.objects.all().delete()
    other_tier = MembershipTier.objects.create(organization=organization, name="Silver")
    other = make_plan(tier=other_tier, name="Silver plan")
    response = _post(owner_client, organization, record, other)
    assert response.status_code == 400
    assert "tier" in response.json()["detail"]


def _end(record: MembershipRecord) -> None:
    record.valid_until = timezone.now()
    record.ended_reason = MembershipRecord.EndedReason.CANCELLED
    record.save(update_fields=["valid_until", "ended_reason"])


def _revoke(record: MembershipRecord) -> None:
    record.ended_reason = MembershipRecord.EndedReason.REVOKED
    record.save(update_fields=["ended_reason"])


def _merge(record: MembershipRecord) -> None:
    target = MembershipRecord.objects.create(
        organization=record.organization,
        user=None,
        full_name="Target",
        email="target@example.com",
        tier=record.tier,
        tier_name=record.tier_name,
        valid_from=timezone.now(),
        source=MembershipRecord.Source.MANUAL,
    )
    MembershipRecord.objects.filter(pk=record.pk).update(merged_into=target)


def _temporary(record: MembershipRecord) -> None:
    MembershipRecord.objects.filter(pk=record.pk).update(kind=MembershipRecord.Kind.TEMPORARY)


def _link(record: MembershipRecord) -> None:
    user = RevelUser.objects.create_user(username="linked", email="linked@example.com", password="pw")
    MembershipRecord.objects.filter(pk=record.pk).update(user=user)


@pytest.mark.parametrize("mutate", [_link, _merge, _end, _temporary, _revoke])
def test_unfit_record_is_refused(
    owner_client: Client,
    organization: Organization,
    make_record: RecordFactory,
    plan: MembershipSubscriptionPlan,
    mutate: t.Callable[[MembershipRecord], None],
) -> None:
    """A linked, merged, closed, temporary or revoked entry cannot hold a subscription."""
    fit = make_record(email="fit@example.com")
    assert _post(owner_client, organization, fit, plan).status_code == 201
    MembershipSubscription.objects.all().delete()
    record = make_record(email="unfit@example.com")
    mutate(record)
    record.refresh_from_db()
    response = _post(owner_client, organization, record, plan)
    assert response.status_code == 400, response.content
    assert not MembershipSubscription.objects.exists()


def test_duplicate_live_subscription_is_refused_until_cancelled(
    owner_client: Client, organization: Organization, record: MembershipRecord, plan: MembershipSubscriptionPlan
) -> None:
    """One live subscription per entry. A cancelled one frees the slot."""
    first = _post(owner_client, organization, record, plan)
    assert first.status_code == 201
    assert _post(owner_client, organization, record, plan).status_code == 400
    MembershipSubscription.objects.filter(pk=first.json()["id"]).update(
        status=MembershipSubscription.SubscriptionStatus.CANCELLED
    )
    assert _post(owner_client, organization, record, plan).status_code == 201


def test_hard_blacklisted_email_is_refused(
    owner_client: Client, organization: Organization, record: MembershipRecord, plan: MembershipSubscriptionPlan
) -> None:
    """An entry whose email is on the blacklist (any case) gets 403."""
    assert _post(owner_client, organization, record, plan).status_code == 201
    MembershipSubscription.objects.all().delete()
    Blacklist.objects.create(organization=organization, email="PAT@example.com", created_by=organization.owner)
    response = _post(owner_client, organization, record, plan)
    assert response.status_code == 403, response.content
    assert not MembershipSubscription.objects.exists()


def test_blacklist_entry_with_only_the_same_name_does_not_refuse(
    owner_client: Client, organization: Organization, record: MembershipRecord, plan: MembershipSubscriptionPlan
) -> None:
    """Names are fuzzy hints for staff, not identifiers: a name-only blacklist entry does not refuse (#1950).

    The entry has only an email and a full name, so the email is the whole identifier set. This pins existing
    behaviour.
    """
    Blacklist.objects.create(
        organization=organization, first_name="Pat", last_name="Register", created_by=organization.owner
    )
    response = _post(owner_client, organization, record, plan)
    assert response.status_code == 201, response.content
    assert MembershipSubscription.objects.filter(record=record).exists()


def test_permissions(
    owner_client: Client,
    organization: Organization,
    record: MembershipRecord,
    plan: MembershipSubscriptionPlan,
    organization_staff_user: RevelUser,
    django_user_model: type[RevelUser],
) -> None:
    """Anonymous 401, outsider 403, staff without a needed permission 403, staff with both 201."""
    assert _post(owner_client, organization, record, plan).status_code == 201
    MembershipSubscription.objects.all().delete()

    assert _post(Client(), organization, record, plan).status_code == 401
    outsider = make_client(
        django_user_model.objects.create_user(username="out", email="out@example.com", password="pw")
    )
    assert _post(outsider, organization, record, plan).status_code in (403, 404)

    only_members = _staff_client(organization, organization_staff_user, manage_members=True)
    assert _post(only_members, organization, record, plan).status_code == 403
    OrganizationStaff.objects.filter(user=organization_staff_user).update(
        permissions={"default": {"manage_subscriptions": True}}
    )
    assert _post(only_members, organization, record, plan).status_code == 403
    assert not MembershipSubscription.objects.exists()

    OrganizationStaff.objects.filter(user=organization_staff_user).update(
        permissions={"default": {"manage_members": True, "manage_subscriptions": True}}
    )
    assert _post(only_members, organization, record, plan).status_code == 201


def test_payment_and_void_work_on_the_accountless_row(
    owner_client: Client, organization: Organization, record: MembershipRecord, plan: MembershipSubscriptionPlan
) -> None:
    """The existing payment routes record and void a payment on the account-less subscription."""
    sub_id = _post(owner_client, organization, record, plan).json()["id"]
    pay = owner_client.post(
        reverse("api:record_subscription_payment", kwargs={"slug": organization.slug, "sub_id": sub_id}),
        data={"amount": "10.00", "currency": "EUR"},
        content_type="application/json",
    )
    assert pay.status_code == 201, pay.content
    sub = MembershipSubscription.objects.get(pk=sub_id)
    assert sub.status == MembershipSubscription.SubscriptionStatus.ACTIVE
    void = owner_client.post(
        reverse("api:void_subscription_payment", kwargs={"slug": organization.slug, "payment_id": pay.json()["id"]}),
        content_type="application/json",
    )
    assert void.status_code == 200, void.content
    assert void.json()["status"] == "voided"
