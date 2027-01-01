"""App tokens see account-less subscription rows without the register entry's identity (#1874).

The member register is session-only. Money and counts stay correct, but the entry's name, email and id
are hidden and the register search fields do not apply to an app token.
"""

import datetime as dt
import typing as t
import uuid
from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from conftest import RevelUserFactory
from events.models import (
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    PlatformFeeRecord,
)
from oauth.models import OAuthApplication
from oauth.tests.test_auth_class import make_access_token

pytestmark = pytest.mark.django_db

ENTRY_NAME = "Zelda Register"
ENTRY_EMAIL = "zelda-register@example.com"


@pytest.fixture
def plan(organization: Organization) -> MembershipSubscriptionPlan:
    tier = MembershipTier.objects.get(organization=organization, name="General membership")
    return MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Offline Gold",
        price=Decimal("10.00"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        period_count=1,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )


def _sub(
    organization: Organization, plan: MembershipSubscriptionPlan, **owner: t.Any
) -> tuple[MembershipSubscription, MembershipPayment]:
    now = timezone.now()
    sub = MembershipSubscription.objects.create(
        organization=organization,
        plan=plan,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
        current_period_start=now,
        current_period_end=now + dt.timedelta(days=30),
        **owner,
    )
    payment = MembershipPayment.objects.create(
        subscription=sub,
        amount=Decimal("10.00"),
        currency="EUR",
        status=MembershipPayment.PaymentStatus.SUCCEEDED,
        period_start=now,
        period_end=now + dt.timedelta(days=30),
    )
    return sub, payment


@pytest.fixture
def accountless(organization: Organization, plan: MembershipSubscriptionPlan) -> MembershipSubscription:
    record = MembershipRecord.objects.create(
        organization=organization,
        full_name=ENTRY_NAME,
        email=ENTRY_EMAIL,
        valid_from=timezone.now() - dt.timedelta(days=1),
        source=MembershipRecord.Source.MANUAL,
    )
    return _sub(organization, plan, user=None, record=record)[0]


@pytest.fixture
def holder(
    organization: Organization, plan: MembershipSubscriptionPlan, revel_user_factory: RevelUserFactory
) -> MembershipSubscription:
    user = revel_user_factory(email="holder@example.com", first_name="Holly", last_name="Holder")
    return _sub(organization, plan, user=user)[0]


@pytest.fixture
def organization_owner_client(organization: Organization) -> Client:
    access = str(RefreshToken.for_user(organization.owner).access_token)  # type: ignore[attr-defined]
    return Client(HTTP_AUTHORIZATION=f"Bearer {access}")


@pytest.fixture
def app_client(organization: Organization, oauth_app: OAuthApplication) -> Client:
    token = make_access_token(organization.owner, oauth_app, "org:read org:members")
    return Client(HTTP_AUTHORIZATION=f"Bearer {token}")


def _urls(organization: Organization, sub: MembershipSubscription) -> dict[str, str]:
    slug = organization.slug
    return {
        "list": reverse("api:list_subscriptions", kwargs={"slug": slug}),
        "detail": reverse("api:get_subscription", kwargs={"slug": slug, "sub_id": sub.pk}),
        "ledger": reverse("api:list_organization_subscription_payments", kwargs={"slug": slug}),
    }


def _by_sub(rows: list[dict[str, t.Any]], key: str, sub: MembershipSubscription) -> dict[str, t.Any]:
    return next(r for r in rows if r[key] == str(sub.pk))


def test_app_token_redacts_register_identity(
    app_client: Client, organization: Organization, accountless: MembershipSubscription, holder: MembershipSubscription
) -> None:
    urls = _urls(organization, accountless)
    listing = app_client.get(urls["list"])
    detail = app_client.get(urls["detail"])
    ledger = app_client.get(urls["ledger"])
    assert listing.status_code == detail.status_code == ledger.status_code == 200

    row = _by_sub(listing.json()["results"], "id", accountless)
    pay = _by_sub(ledger.json()["results"], "subscription_id", accountless)
    for body in (row, detail.json(), pay):
        assert body["user_id"] is None
        assert body["record_id"] is None
        assert body["user_email"] is None
        assert body["user_display_name"] is None
    assert row["status"] == "active"
    assert pay["amount"] == "10.00"
    for response in (listing, detail, ledger):
        assert ENTRY_NAME not in response.content.decode()
        assert ENTRY_EMAIL not in response.content.decode()

    # The account-holder row is unchanged.
    held = _by_sub(listing.json()["results"], "id", holder)
    assert held["user_email"] == "holder@example.com"
    assert held["user_display_name"]
    held_pay = _by_sub(ledger.json()["results"], "subscription_id", holder)
    assert held_pay["user_email"] == "holder@example.com"


@pytest.mark.parametrize("term", [ENTRY_NAME.split()[0], ENTRY_EMAIL])
def test_app_token_search_does_not_reach_register(
    app_client: Client,
    organization: Organization,
    accountless: MembershipSubscription,
    holder: MembershipSubscription,
    term: str,
) -> None:
    urls = _urls(organization, accountless)
    assert app_client.get(urls["list"], {"search": term}).json()["results"] == []
    assert app_client.get(urls["ledger"], {"search": term}).json()["results"] == []


@pytest.mark.parametrize("term", [ENTRY_NAME.split()[0], ENTRY_EMAIL])
def test_session_staff_sees_and_searches_register(
    organization_owner_client: Client,
    organization: Organization,
    accountless: MembershipSubscription,
    holder: MembershipSubscription,
    term: str,
) -> None:
    urls = _urls(organization, accountless)
    listing = organization_owner_client.get(urls["list"], {"search": term}).json()["results"]
    ledger = organization_owner_client.get(urls["ledger"], {"search": term}).json()["results"]
    assert [r["id"] for r in listing] == [str(accountless.pk)]
    assert [r["subscription_id"] for r in ledger] == [str(accountless.pk)]
    assert listing[0]["user_email"] == ENTRY_EMAIL
    assert listing[0]["user_display_name"] == ENTRY_NAME
    assert listing[0]["record_id"] == str(accountless.record_id)
    assert ledger[0]["user_email"] == ENTRY_EMAIL
    detail = organization_owner_client.get(urls["detail"]).json()
    assert detail["record_id"] == str(accountless.record_id)
    assert detail["user_email"] == ENTRY_EMAIL


def test_app_token_hides_record_id_of_a_linked_row_session_keeps_it(
    app_client: Client,
    organization_owner_client: Client,
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    revel_user_factory: RevelUserFactory,
) -> None:
    """``record_id`` is null for every app-token read, even when the row moved to an account (#1874)."""
    record = MembershipRecord.objects.create(
        organization=organization,
        full_name=ENTRY_NAME,
        email=ENTRY_EMAIL,
        valid_from=timezone.now() - dt.timedelta(days=1),
        source=MembershipRecord.Source.MANUAL,
    )
    linked, _ = _sub(organization, plan, user=revel_user_factory(email="linked@example.com"), record=record)
    urls = _urls(organization, linked)

    for client, expected in ((app_client, None), (organization_owner_client, str(record.pk))):
        listing = client.get(urls["list"])
        detail = client.get(urls["detail"])
        ledger = client.get(urls["ledger"])
        assert listing.status_code == detail.status_code == ledger.status_code == 200
        row = _by_sub(listing.json()["results"], "id", linked)
        pay = _by_sub(ledger.json()["results"], "subscription_id", linked)
        assert row["record_id"] == detail.json()["record_id"] == pay["record_id"] == expected
        assert row["user_email"] == "linked@example.com"  # the account's own email is unchanged


def test_app_token_sees_removed_payments_and_cannot_search_the_register(
    app_client: Client,
    organization_owner_client: Client,
    organization: Organization,
    accountless: MembershipSubscription,
) -> None:
    record = PlatformFeeRecord.objects.create(
        id=uuid.uuid4(),
        organization=organization,
        source=PlatformFeeRecord.Source.MEMBERSHIP,
        status=PlatformFeeRecord.Status.SUCCEEDED,
        paid_at=timezone.now() - dt.timedelta(days=1),
        sold_at=timezone.now() - dt.timedelta(days=1),
        amount=Decimal("4.00"),
        currency="EUR",
        platform_fee=Decimal("0.00"),
        item_name="Offline Gold",
        stripe_invoice_id="in_removed",
    )
    url = _urls(organization, accountless)["ledger"]

    def found(client: Client, **params: str) -> list[str]:
        response = client.get(url, {"include_removed": "true", **params})
        assert response.status_code == 200
        assert response.json()["count"] == len(response.json()["results"])
        return [row["id"] for row in response.json()["results"]]

    live = str(accountless.payments.get().pk)
    assert found(app_client) == [live, str(record.pk)]
    assert found(app_client, search="in_removed") == [str(record.pk)]
    for term in (ENTRY_NAME.split()[0], ENTRY_EMAIL):
        assert found(app_client, search=term) == []
        assert found(organization_owner_client, search=term) == [live]
