"""Read side of account-less subscriptions (#1874): lists, ledger, reports and admin show the register entry."""

import datetime as dt
import typing as t
from decimal import Decimal

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
)
from events.service import revenue_aggregation as agg

from .conftest import RecordFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def plan(link_tier: MembershipTier) -> MembershipSubscriptionPlan:
    """An OFFLINE monthly plan."""
    return MembershipSubscriptionPlan.objects.create(
        tier=link_tier,
        name="Offline Gold",
        price=Decimal("10.00"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        period_count=1,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )


@pytest.fixture
def record(make_record: RecordFactory) -> MembershipRecord:
    """An unlinked open STANDARD entry."""
    return make_record(full_name="Zelda Register", email="zelda@example.com")


@pytest.fixture
def subscription(
    organization: Organization, plan: MembershipSubscriptionPlan, record: MembershipRecord
) -> MembershipSubscription:
    """An account-less live subscription owned by ``record``, built by ORM (no signals' account side)."""
    now = timezone.now()
    return MembershipSubscription.objects.create(
        organization=organization,
        user=None,
        record=record,
        plan=plan,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
        current_period_start=now,
        current_period_end=now + dt.timedelta(days=30),
    )


@pytest.fixture
def payment(subscription: MembershipSubscription) -> MembershipPayment:
    """A succeeded payment on the account-less subscription."""
    return MembershipPayment.objects.create(
        subscription=subscription,
        amount=Decimal("10.00"),
        currency="EUR",
        status=MembershipPayment.PaymentStatus.SUCCEEDED,
        period_start=t.cast(dt.datetime, subscription.current_period_start),
        period_end=t.cast(dt.datetime, subscription.current_period_end),
    )


def test_subscriptions_list_and_detail(
    owner_client: Client, organization: Organization, subscription: MembershipSubscription, record: MembershipRecord
) -> None:
    """List and detail answer 200 and show the entry instead of an account."""
    listing = owner_client.get(reverse("api:list_subscriptions", kwargs={"slug": organization.slug}))
    assert listing.status_code == 200, listing.content
    [row] = listing.json()["results"]
    detail = owner_client.get(
        reverse("api:get_subscription", kwargs={"slug": organization.slug, "sub_id": subscription.pk})
    )
    assert detail.status_code == 200, detail.content
    for body in (row, detail.json()):
        assert body["user_id"] is None
        assert body["record_id"] == str(record.pk)
        assert body["user_display_name"] == "Zelda Register"
        assert body["user_email"] == "zelda@example.com"
        assert body["member_status"] is None


def test_subscriptions_search_matches_the_entry(
    owner_client: Client, organization: Organization, subscription: MembershipSubscription
) -> None:
    """Search finds the subscription by the entry's name and email, and not by a stranger's."""
    url = reverse("api:list_subscriptions", kwargs={"slug": organization.slug})
    for term, expected in [("Zelda", 1), ("zelda@example", 1), ("nobody-here", 0)]:
        response = owner_client.get(url, {"search": term})
        assert response.status_code == 200, response.content
        assert response.json()["count"] == expected, term


def test_org_payments_list(
    owner_client: Client, organization: Organization, payment: MembershipPayment, record: MembershipRecord
) -> None:
    """The org-wide ledger shows the entry; search by its name finds the row; the query count stays flat."""
    url = reverse("api:list_organization_subscription_payments", kwargs={"slug": organization.slug})
    with CaptureQueriesContext(connection) as ctx:
        response = owner_client.get(url)
    assert response.status_code == 200, response.content
    [row] = response.json()["results"]
    assert row["user_id"] is None
    assert row["record_id"] == str(record.pk)
    assert row["user_display_name"] == "Zelda Register"
    assert row["user_email"] == "zelda@example.com"
    # The entry rides the select_related join: no lookup of its own per row.
    assert not any(q["sql"].startswith('SELECT "events_membershiprecord"') for q in ctx.captured_queries)
    assert owner_client.get(url, {"search": "Zelda"}).json()["count"] == 1
    assert owner_client.get(url, {"search": "nobody-here"}).json()["count"] == 0


def test_revenue_aggregation_uses_the_entry(organization: Organization, payment: MembershipPayment) -> None:
    """The payment is counted once, with the entry's name and email."""
    scope = agg.ReportScope(org=organization, event_id=None, date_from=dt.date(2000, 1, 1), date_to=dt.date(2100, 1, 1))
    acc = agg._aggregate_memberships(scope)["EUR"]
    assert acc.payment_count == 1
    assert acc.gross == Decimal("10.00")
    [txn] = acc.transactions
    assert (txn.member_name, txn.member_email) == ("Zelda Register", "zelda@example.com")


def test_register_list_shows_the_summary_on_the_unlinked_entry_only(
    owner_client: Client,
    organization: Organization,
    subscription: MembershipSubscription,
    make_record: RecordFactory,
) -> None:
    """An unlinked entry shows its live account-less subscription; other entries show none."""
    make_record(full_name="Other Person", email="other@example.com")
    response = owner_client.get(
        reverse("api:list_member_register", kwargs={"slug": organization.slug}), {"page_size": 50}
    )
    assert response.status_code == 200, response.content
    rows = {r["full_name"]: r for r in response.json()["results"]}
    summary = rows["Zelda Register"]["subscription"]
    assert summary["id"] == str(subscription.pk)
    assert summary["plan_name"] == "Offline Gold"
    assert summary["status"] == MembershipSubscription.SubscriptionStatus.ACTIVE
    assert rows["Zelda Register"]["member_status"] is None
    assert rows["Other Person"]["subscription"] is None


def test_register_detail_summary_has_the_subscription_id(
    owner_client: Client, organization: Organization, record: MembershipRecord, subscription: MembershipSubscription
) -> None:
    """The detail route has no list annotation; its fallback path also returns the subscription id."""
    url = reverse("api:get_member_register_record", kwargs={"slug": organization.slug, "record_id": record.pk})
    response = owner_client.get(url)
    assert response.status_code == 200, response.content
    assert response.json()["subscription"]["id"] == str(subscription.pk)


def test_register_summary_ignores_a_terminal_accountless_subscription(
    owner_client: Client, organization: Organization, subscription: MembershipSubscription
) -> None:
    """A cancelled account-less subscription is not shown."""
    MembershipSubscription.objects.filter(pk=subscription.pk).update(
        status=MembershipSubscription.SubscriptionStatus.CANCELLED
    )
    response = owner_client.get(reverse("api:list_member_register", kwargs={"slug": organization.slug}))
    assert response.json()["results"][0]["subscription"] is None


def test_django_admin_renders_accountless_rows(
    plain_static_storage: None,
    django_user_model: t.Any,
    subscription: MembershipSubscription,
    payment: MembershipPayment,
) -> None:
    """The admin changelists and the detail page render with a row that has no account."""
    superuser: RevelUser = django_user_model.objects.create_superuser(
        username="root", email="root@example.com", password="pw"
    )
    client = Client()
    client.force_login(superuser)
    for name, args in [
        ("admin:events_membershipsubscription_changelist", []),
        ("admin:events_membershipsubscription_change", [subscription.pk]),
        ("admin:events_membershippayment_changelist", []),
    ]:
        assert client.get(reverse(name, args=args)).status_code == 200, name
    changelist = client.get(reverse("admin:events_membershipsubscription_changelist"), {"q": "zelda@example"})
    assert changelist.status_code == 200
    assert "Zelda Register" in changelist.content.decode()
