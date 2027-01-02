"""The organization's payment list can also show the payments that account deletions removed (#2140)."""

import typing as t
import uuid
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    MembershipPayment,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    PermissionMap,
    PermissionsSchema,
    PlatformFeeRecord,
)
from events.service.revenue_aggregation import ReportScope, build_revenue_report_data
from events.service.subscription.payment_ledger import PaymentLedger
from events.tests.test_account_erasure.test_sale_records import (
    _at,
    _delete,
    _membership,
    outside_services,  # noqa: F401  (autouse fixture)
)

pytestmark = pytest.mark.django_db

D = Decimal
Status = MembershipPayment.PaymentStatus
Row = dict[str, t.Any]
Body = dict[str, t.Any]
_COLLECTED = ("succeeded", "refunded")


@pytest.fixture
def org(organization: Organization) -> Organization:
    organization.vat_rate = D("20.00")
    organization.vat_country_code = "AT"
    organization.save(update_fields=["vat_rate", "vat_country_code"])
    return organization


def _member(factory: RevelUserFactory, first: str, last: str) -> RevelUser:
    email = f"{first.lower()}@example.com"
    return factory.create_user(username=email, email=email, first_name=first, last_name=last)


@pytest.fixture
def leaver(revel_user_factory: RevelUserFactory) -> RevelUser:
    """The account that is deleted."""
    return _member(revel_user_factory, "Ada", "Lovelace")


@pytest.fixture
def stayer(revel_user_factory: RevelUserFactory) -> RevelUser:
    return _member(revel_user_factory, "Grace", "Hopper")


def _client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def client_(org: Organization) -> Client:
    return _client(org.owner)


def _url(org: Organization) -> str:
    return reverse("api:list_organization_subscription_payments", kwargs={"slug": org.slug})


def _get(client: Client, org: Organization, **params: t.Any) -> Body:
    response = client.get(_url(org), {"include_removed": "true", **params})
    assert response.status_code == 200, response.content
    return t.cast(Body, response.json())


def _all_pages(client: Client, org: Organization, **params: t.Any) -> list[Row]:
    rows: list[Row] = []
    page = 1
    while True:
        body = _get(client, org, page=page, **params)
        rows += body["results"]
        if body["next"] is None:
            assert body["count"] == len(rows)
            return rows
        page += 1


def _ids(rows: list[Row]) -> list[str]:
    return [row["id"] for row in rows]


def _sums(rows: list[Row]) -> dict[str, Decimal]:
    sums: dict[str, Decimal] = defaultdict(Decimal)
    for row in rows:
        if row["status"] in _COLLECTED:
            sums[row["currency"]] += D(row["amount"])
    return dict(sums)


def _report_gross(org: Organization) -> dict[str, Decimal]:
    data = build_revenue_report_data(ReportScope(org, None, date(2025, 1, 1), date(2025, 12, 31)))
    return {m.currency: m.gross for m in data.memberships}


def _stripe(payment: MembershipPayment) -> dict[str, str]:
    return {"stripe_invoice_id": f"in_{payment.pk.hex}", "stripe_payment_intent_id": f"pi_{payment.pk.hex}"}


def _pay(user: RevelUser, org: Organization, amount: str, **values: t.Any) -> MembershipPayment:
    """A membership payment of ``_membership``, with its Stripe ids."""
    payment = _membership(user, org, amount, **values)
    MembershipPayment.objects.filter(pk=payment.pk).update(**_stripe(payment))
    payment.refresh_from_db()
    return payment


class Sales(t.NamedTuple):
    removed: list[MembershipPayment]  # newest first
    kept: list[MembershipPayment]


@pytest.fixture
def sales(org: Organization, leaver: RevelUser, stayer: RevelUser) -> Sales:
    """Rows of two members, whose dates alternate: May and April leave, June and February stay."""
    online = _pay(leaver, org, "13.00", sold=_at(5))
    # Refunded, and money that changed hands before the row was written.
    refunded = _pay(leaver, org, "7.50", sold=_at(4), status=Status.REFUNDED)
    MembershipPayment.objects.filter(pk=refunded.pk).update(refund_amount=D("7.50"), refunded_at=_at(6))
    offline = _membership(leaver, org, "21.00", sold=_at(3), occurred_at=_at(1))
    kept = [
        _pay(stayer, org, "5.00", sold=_at(6)),
        _pay(stayer, org, "3.25", sold=_at(2)),
        _pay(stayer, org, "99.00", sold=_at(1, 20), status=Status.PENDING),
    ]
    failed = _pay(leaver, org, "50.00", sold=_at(1), status=Status.FAILED)
    assert failed.pk
    return Sales(removed=[online, refunded, offline], kept=kept)


def test_sum_of_collected_rows_is_the_report_gross(
    client_: Client, org: Organization, leaver: RevelUser, sales: Sales
) -> None:
    expected = {"EUR": D("49.75")}
    before = _all_pages(client_, org, page_size=2)
    assert _sums(before) == _report_gross(org) == expected

    _delete(leaver)

    assert list(MembershipPayment.objects.order_by("-created_at").values_list("pk", flat=True)) == [
        p.pk for p in sales.kept
    ]
    after = _all_pages(client_, org, page_size=2)
    assert _sums(after) == _report_gross(org) == expected
    # Failed and pending rows of the removed account have no record.
    assert len(before) == 7
    assert len(after) == 6


@pytest.mark.parametrize("params", [{}, {"include_removed": "false"}])
def test_removed_payments_are_not_listed_by_default(
    client_: Client, org: Organization, leaver: RevelUser, sales: Sales, params: dict[str, str]
) -> None:
    _delete(leaver)

    body = client_.get(_url(org), params).json()

    assert _ids(body["results"]) == [str(p.pk) for p in sales.kept]
    assert body["count"] == 3
    for row in body["results"]:
        for field in ("subscription_id", "plan_id", "period_start", "period_end", "payment_method"):
            assert row[field] is not None, field


def _json_at(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _removed_row(payment: MembershipPayment, **values: t.Any) -> Row:
    return {
        "id": str(payment.pk),
        "currency": "EUR",
        "status": "succeeded",
        "notes": "",
        "stripe_invoice_id": "",
        "stripe_payment_intent_id": "",
        "stripe_refund_id": "",
        "stripe_dashboard_url": None,
        "platform_fee": "0.00",
        "platform_fee_net": None,
        "platform_fee_vat": None,
        "platform_fee_vat_rate": None,
        "platform_fee_reverse_charge": False,
        "refund_amount": None,
        "refunded_at": None,
        "occurred_at": None,
        "recorded_by_id": None,
        "recorded_by_name": None,
        "can_edit": False,
        "can_void": False,
        "subscription_id": None,
        "plan_id": None,
        "period_start": None,
        "period_end": None,
        "user_id": None,
        "record_id": None,
        "user_email": None,
        "user_display_name": None,
        "payment_method": None,
        **values,
    }


def test_exact_rows_of_removed_payments(client_: Client, org: Organization, leaver: RevelUser) -> None:
    fee = {
        "platform_fee": D("1.20"),
        "platform_fee_net": D("1.00"),
        "platform_fee_vat": D("0.20"),
        "platform_fee_vat_rate": D("20.00"),
    }
    online = _pay(leaver, org, "13.00", sold=_at(5), refund_amount=D("2.00"), refunded_at=_at(6), **fee)
    offline = _membership(leaver, org, "21.00", sold=_at(3), occurred_at=_at(1))
    names = [online.subscription.plan.name, offline.subscription.plan.name]
    stripe = _stripe(online)
    dashboard = online.stripe_dashboard_url()
    assert dashboard is not None

    _delete(leaver)

    response = client_.get(_url(org), {"include_removed": "true"})
    assert response.json()["results"] == [
        _removed_row(
            online,
            amount="13.00",
            created_at=_json_at(_at(5)),
            plan_name=names[0],
            payment_method="online",
            stripe_dashboard_url=dashboard,
            platform_fee="1.20",
            platform_fee_net="1.00",
            platform_fee_vat="0.20",
            platform_fee_vat_rate="20.00",
            refund_amount="2.00",
            refunded_at=_json_at(_at(6)),
            **stripe,
        ),
        _removed_row(
            offline,
            amount="21.00",
            created_at=_json_at(_at(3)),
            occurred_at=_json_at(_at(1)),
            plan_name=names[1],
        ),
    ]
    text = response.content.decode()
    for secret in ("Ada", "Lovelace", "ada@example.com", str(leaver.pk)):
        assert secret not in text


def test_pages_mix_live_and_removed_rows(client_: Client, org: Organization, leaver: RevelUser, sales: Sales) -> None:
    rows = [*sales.removed, *sales.kept]
    expected = [str(p.pk) for p in sorted(rows, key=lambda p: p.created_at, reverse=True)]
    _delete(leaver)

    pages = [_get(client_, org, page=page, page_size=2) for page in (1, 2, 3)]

    assert [row_id for body in pages for row_id in _ids(body["results"])] == expected
    assert [body["count"] for body in pages] == [6, 6, 6]
    assert pages[0]["previous"] is None
    assert "page=2" in pages[0]["next"] and "include_removed=true" in pages[0]["next"]
    assert "page=" not in pages[1]["previous"].replace("page_size=", "")
    assert "page=3" in pages[1]["next"]
    assert "page=2" in pages[2]["previous"]
    assert pages[2]["next"] is None
    single = [_get(client_, org, page=page, page_size=1)["results"] for page in range(1, 7)]
    assert [_ids(results) for results in single] == [[row_id] for row_id in expected]
    # A page beyond the end answers like the live list.
    beyond = client_.get(_url(org), {"include_removed": "true", "page": "9"})
    assert beyond.status_code == client_.get(_url(org), {"page": "9"}).status_code == 404


def test_rows_with_the_same_date_are_ordered_by_id(
    client_: Client, org: Organization, leaver: RevelUser, stayer: RevelUser
) -> None:
    payments = [_membership(user, org, "1.00", sold=_at(3)) for user in (leaver, stayer, leaver, stayer)]
    expected = sorted((str(p.pk) for p in payments), reverse=True)
    _delete(leaver)

    assert _ids(_all_pages(client_, org, page_size=1)) == expected


def test_empty_list(client_: Client, org: Organization) -> None:
    assert _get(client_, org) == {"count": 0, "next": None, "previous": None, "results": []}


@pytest.mark.parametrize(
    "status,removed,kept",
    [
        ("succeeded", [0, 2], [0, 1]),
        ("refunded", [1], []),
        ("pending", [], [2]),
        ("failed", [], []),
        ("voided", [], []),
    ],
)
def test_status_filter(
    client_: Client,
    org: Organization,
    leaver: RevelUser,
    sales: Sales,
    status: str,
    removed: list[int],
    kept: list[int],
) -> None:
    expected = {str(sales.removed[i].pk) for i in removed} | {str(sales.kept[i].pk) for i in kept}
    _delete(leaver)

    body = _get(client_, org, status=status, include_voided="true")

    assert set(_ids(body["results"])) == expected
    assert body["count"] == len(expected)


def test_plan_filter_hides_removed_rows(client_: Client, org: Organization, leaver: RevelUser, sales: Sales) -> None:
    kept = sales.kept[0]
    _delete(leaver)

    body = _get(client_, org, plan_id=str(kept.subscription.plan_id))

    assert _ids(body["results"]) == [str(kept.pk)]
    assert body["count"] == 1


def test_search(client_: Client, org: Organization, leaver: RevelUser, sales: Sales) -> None:
    online, kept = sales.removed[0], sales.kept[0]
    stripe = _stripe(online)
    _delete(leaver)

    def found(term: str) -> list[str]:
        body = _get(client_, org, search=term)
        assert body["count"] == len(body["results"])
        return _ids(body["results"])

    assert found(stripe["stripe_invoice_id"]) == [str(online.pk)]
    assert found(stripe["stripe_payment_intent_id"]) == [str(online.pk)]
    assert found(_stripe(kept)["stripe_invoice_id"]) == [str(kept.pk)]
    assert found("Lovelace") == []
    assert found("ada@example.com") == []
    # Each term must match a field of the same row.
    assert found(f"{stripe['stripe_invoice_id']} {stripe['stripe_payment_intent_id']}") == [str(online.pk)]
    assert found(f"{stripe['stripe_invoice_id']},{_stripe(kept)['stripe_invoice_id']}") == []
    assert found(f"Lovelace {stripe['stripe_invoice_id']}") == []
    assert found("Hopper") == [str(p.pk) for p in sales.kept]


def test_other_records_are_not_listed(
    client_: Client, org: Organization, leaver: RevelUser, revel_user_factory: RevelUserFactory
) -> None:
    other = Organization.objects.create(name="Other", slug="other", owner=_member(revel_user_factory, "Olga", "Other"))
    own = _membership(leaver, org, "1.00")
    _membership(leaver, other, "2.00")
    base: dict[str, t.Any] = {
        "organization": org,
        "status": PlatformFeeRecord.Status.SUCCEEDED,
        "paid_at": _at(3),
        "amount": D("3.00"),
        "currency": "EUR",
        "platform_fee": D("0.10"),
    }
    # An old record holds only a fee: it has no sale date.
    PlatformFeeRecord.objects.create(id=uuid.uuid4(), source=PlatformFeeRecord.Source.MEMBERSHIP, **base)
    for source in (PlatformFeeRecord.Source.TICKET, PlatformFeeRecord.Source.OFFLINE_TICKET):
        PlatformFeeRecord.objects.create(id=uuid.uuid4(), source=source, sold_at=_at(3), **base)
    _delete(leaver)
    assert PlatformFeeRecord.objects.count() == 5

    body = _get(client_, org)

    assert _ids(body["results"]) == [str(own.pk)]
    assert body["count"] == 1


def test_query_count_does_not_grow_with_the_rows(
    client_: Client, org: Organization, revel_user_factory: RevelUserFactory
) -> None:
    def add_rows(count: int) -> None:
        for _ in range(count):
            gone = revel_user_factory()
            _membership(gone, org, "1.00")
            _delete(gone)
            _membership(revel_user_factory(), org, "1.00")

    def queries() -> tuple[int, int]:
        with CaptureQueriesContext(connection) as context:
            rows = len(_get(client_, org)["results"])
        return rows, len(context.captured_queries)

    add_rows(1)
    few = queries()
    add_rows(3)
    many = queries()

    assert (few[0], many[0]) == (2, 8)
    assert few[1] == many[1]


def test_payment_removed_while_the_page_is_read(
    client_: Client, org: Organization, leaver: RevelUser, sales: Sales
) -> None:
    online = sales.removed[0]
    original = PaymentLedger._keys
    calls: list[int] = []

    class Deleting:
        """The id query of the page; the account is deleted right after it runs."""

        def __init__(self, keys: t.Any) -> None:
            self.keys = keys

        def count(self) -> int:
            return t.cast(int, self.keys.count())

        def order_by(self, *fields: str) -> "Deleting":
            return Deleting(self.keys.order_by(*fields))

        def __getitem__(self, page: slice) -> list[t.Any]:
            rows = list(self.keys[page])
            calls.append(len(rows))
            _delete(leaver)
            return rows

    # The name search matches the live rows only, so the removed rows must come from the records by id.
    with patch.object(PaymentLedger, "_keys", lambda ledger: Deleting(original(ledger))):
        body = _get(client_, org, search="Lovelace")

    assert calls == [4]
    assert not MembershipPayment.objects.filter(pk=online.pk).exists()
    # The failed payment has no record, so it is gone.
    assert _ids(body["results"]) == [str(p.pk) for p in sales.removed]
    assert [row["user_email"] for row in body["results"]] == [None, None, None]


def test_payment_removed_between_the_two_loads_of_a_page(
    client_: Client, org: Organization, leaver: RevelUser, sales: Sales
) -> None:
    """The live rows are read before the records, so a row that moves in between is not lost."""
    loads: list[str] = []

    def delete_after_first_load(execute: t.Any, sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        result = execute(sql, params, many, context)
        tables = [name for name in ("events_membershippayment", "events_platformfeerecord") if f'FROM "{name}"' in sql]
        if not loads and len(tables) == 1 and "UNION" not in sql and sql.startswith("SELECT"):
            loads.append(tables[0])
            _delete(leaver)
        return result

    with connection.execute_wrapper(delete_after_first_load):
        body = _get(client_, org, status="succeeded")

    assert len(loads) == 1
    assert not MembershipPayment.objects.filter(pk=sales.removed[0].pk).exists()
    expected = [sales.kept[0], sales.removed[0], sales.removed[2], sales.kept[1]]
    assert _ids(body["results"]) == [str(p.pk) for p in expected]


@pytest.mark.parametrize("role", ["staff", "member"])
def test_include_removed_needs_the_permission(
    org: Organization, revel_user_factory: RevelUserFactory, role: str
) -> None:
    user = revel_user_factory()
    if role == "staff":
        OrganizationStaff.objects.create(
            organization=org,
            user=user,
            permissions=PermissionsSchema(default=PermissionMap(manage_subscriptions=False)).model_dump(mode="json"),
        )
    else:
        OrganizationMember.objects.create(organization=org, user=user)

    response = _client(user).get(_url(org), {"include_removed": "true"})

    assert response.status_code == 403


@pytest.mark.parametrize(
    "method,url_name,payload",
    [
        ("post", "refund_subscription_payment", {}),
        ("patch", "update_subscription_payment", {"notes": "x"}),
        ("post", "void_subscription_payment", {}),
    ],
)
def test_removed_payment_cannot_be_changed(
    client_: Client,
    org: Organization,
    leaver: RevelUser,
    sales: Sales,
    method: str,
    url_name: str,
    payload: Body,
) -> None:
    removed = sales.removed[2]
    _delete(leaver)
    url = reverse(f"api:{url_name}", kwargs={"slug": org.slug, "payment_id": removed.pk})

    response = getattr(client_, method)(url, data=payload, content_type="application/json")

    assert response.status_code == 404
