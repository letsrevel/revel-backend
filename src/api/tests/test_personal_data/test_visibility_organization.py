"""Who sees what on the organizer's pages: members, staff, applications, subscriptions, money and phone numbers."""

import dataclasses
import typing as t
import uuid
from decimal import Decimal
from urllib.parse import urlencode

import pytest
from django.core.files.base import ContentFile
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.http import export_file_text
from api.tests.helpers.viewers import Viewers, person, staff_with, viewers
from events.models import (
    AttendeeInvoice,
    AttendeeInvoiceCreditNote,
    Blacklist,
    Event,
    EventSeries,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    Payment,
    PlatformFeeCreditNote,
    PlatformFeeInvoice,
    SkippedFiscalDocument,
    Ticket,
    TicketTier,
    WhitelistRequest,
)
from events.models.organization import PermissionMap, PermissionsSchema
from events.tests.access_helpers import call, client_for, give_ticket, make_event, make_free_tier
from events.tests.payment_step_helpers import make_series_pass, reserve_pass
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)
from oauth.tests.test_auth_class import make_access_token

pytestmark = pytest.mark.django_db

PHONE = "+436601112233"
STAFF_PHONE = "+436604445566"
EVERY_PERMISSION = tuple(PermissionMap.model_fields)

Kwargs = dict[str, t.Any]


@dataclasses.dataclass
class Host:
    """A public organization and one member who filled in the whole profile."""

    organization: Organization
    subject: RevelUser
    tier: MembershipTier
    member: OrganizationMember

    @property
    def slug(self) -> Kwargs:
        """The url argument of the organization."""
        return {"slug": self.organization.slug}


@pytest.fixture
def host() -> Host:
    organization = Organization.objects.create(
        name="Host",
        slug="host-organization",
        owner=person("owner"),
        visibility=Organization.Visibility.PUBLIC,
        accept_membership_requests=True,
    )
    subject = person(
        "me",
        first_name="Me-first",
        last_name="Me-last",
        preferred_name="Me-pref",
        bio="Me-bio",
        phone_number=PHONE,
    )
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    member = OrganizationMember.objects.create(organization=organization, user=subject, tier=tier)
    return Host(organization=organization, subject=subject, tier=tier, member=member)


def _ok(client: Client, url_name: str, /, **url_kwargs: t.Any) -> t.Any:
    response = client.get(reverse(f"api:{url_name}", kwargs=url_kwargs))
    assert response.status_code == 200, (url_name, response.content)
    return response.json()


def _post(client: Client, url_name: str, payload: t.Any, status: int, /, **url_kwargs: t.Any) -> t.Any:
    method = "PUT" if url_name.startswith("upsert") else "POST"
    response = call(client, method, url_name, payload, **url_kwargs)
    assert response.status_code == status, (url_name, response.content)
    return response.json() if response.content else None


def _write_note(host: Host, body: str = "Note-about-me") -> None:
    owner = client_for(host.organization.owner)
    _post(owner, "upsert_user_note", {"body": body}, 200, user_id=host.subject.pk, **host.slug)


def _only(page: t.Any) -> t.Any:
    assert page["count"] == 1, page
    return page["results"][0]


def _row_of(page: t.Any, user: RevelUser) -> t.Any:
    rows = [row for row in page["results"] if row["user"]["id"] == str(user.pk)]
    assert len(rows) == 1, page
    return rows[0]


@dataclasses.dataclass
class Route:
    """One organizer read: its url, its arguments and a value that an accepted answer holds."""

    url_name: str
    url_kwargs: Kwargs = dataclasses.field(default_factory=dict)
    shows: str = ""
    method: str = "GET"
    query: Kwargs = dataclasses.field(default_factory=dict)
    status: int = 200

    def open(self, client: Client, host: Host) -> t.Any:
        """Call the route on the organization of ``host``."""
        url = reverse(f"api:{self.url_name}", kwargs={**host.slug, **self.url_kwargs})
        if self.query:
            url += "?" + urlencode(self.query)
        if self.method == "POST":
            return client.post(url, data="{}", content_type="application/json")
        return client.get(url)


def _assert_refused(route: Route, host: Host, client: Client, status: int, who: str) -> None:
    response = route.open(client, host)
    assert response.status_code == status, (route.url_name, who, response.status_code, response.content)
    if route.shows:
        assert route.shows.casefold() not in response.content.decode().casefold(), (route.url_name, who)


def _assert_accepted(route: Route, host: Host, client: Client, who: str) -> None:
    response = route.open(client, host)
    assert response.status_code == route.status, (route.url_name, who, response.status_code, response.content)
    assert route.shows.casefold() in response.content.decode().casefold(), (route.url_name, who)


@dataclasses.dataclass
class Audience(Viewers):
    """The viewers, and a person who holds a ticket of the organization and is not a member."""

    holder: Client


def _audience(organization: Organization, *permissions: str) -> Audience:
    holder = person("holder")
    give_ticket(make_free_tier(make_event(organization, requires_ticket=True)), holder)
    return Audience(**vars(viewers(organization, *permissions)), holder=client_for(holder))


def _assert_others_refused(route: Route, host: Host, who: Audience) -> None:
    for name in ("staff", "member", "holder", "stranger"):
        _assert_refused(route, host, getattr(who, name), 403, name)
    _assert_refused(route, host, who.anonymous, 401, "anonymous")


def _close_to_members(organization: Organization) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.MEMBERS_ONLY)


def _members_only_mismatches(
    route: Route, host: Host, *permissions: str, any_staff: bool = False, owner_only: bool = False
) -> list[tuple[str, str, int, int]]:
    """Open ``route`` of a members-only organization as every viewer; return (route, viewer, expected, actual)."""
    who = _audience(host.organization, *permissions)
    _close_to_members(host.organization)
    expected = {
        "owner": route.status,
        "allowed": 403 if owner_only else route.status,
        "staff": route.status if any_staff else 403,
        "member": 403,
        "holder": 404,
        "stranger": 404,
        "anonymous": 401,
    }
    misses = []
    for name, status in expected.items():
        response = route.open(getattr(who, name), host)
        shown = route.shows.casefold() in response.content.decode().casefold()
        if response.status_code != status or (route.shows and shown != (status == route.status)):
            misses.append((route.url_name, name, status, response.status_code))
    return misses


# --- members, staff and the membership card ------------------------------------------------------------------


@pytest.mark.parametrize("url_name", ["list_organization_members", "get_organization_member"])
def test_v09_members_are_shown_to_any_staff_and_the_note_only_with_manage_members(host: Host, url_name: str) -> None:
    _write_note(host)
    who = _audience(host.organization, "manage_members")
    url_kwargs = dict(host.slug)
    if url_name == "get_organization_member":
        url_kwargs["user_id"] = host.subject.pk

    def row(client: Client) -> t.Any:
        body = _ok(client, url_name, **url_kwargs)
        return _row_of(body, host.subject) if "results" in body else body

    for client, note, phone in (
        (who.owner, "Note-about-me", PHONE),
        (who.allowed, "Note-about-me", PHONE),
        (who.staff, None, None),
    ):
        data = row(client)
        user = data["user"]
        assert (user["first_name"], user["last_name"], user["preferred_name"]) == ("Me-first", "Me-last", "Me-pref")
        assert (user["email"], user["bio"], user["phone_number"]) == (host.subject.email, "Me-bio", phone)
        assert data["private_note"] == note
    for client, status in ((who.member, 403), (who.holder, 403), (who.stranger, 403), (who.anonymous, 401)):
        response = client.get(reverse(f"api:{url_name}", kwargs=url_kwargs))
        assert response.status_code == status, response.content
        assert host.subject.email not in response.content.decode()


def test_v10_staff_list_shows_name_email_and_phone_only_with_manage_members(host: Host) -> None:
    colleague = person("colleague", preferred_name="Colleague-pref", phone_number=STAFF_PHONE)
    OrganizationStaff.objects.create(organization=host.organization, user=colleague)
    who = _audience(host.organization, "manage_members")
    route = Route("list_organization_staff", shows=colleague.email)

    for client in (who.owner, who.allowed):
        user = _row_of(_ok(client, route.url_name, **host.slug), colleague)["user"]
        assert (user["first_name"], user["preferred_name"]) == (colleague.first_name, "Colleague-pref")
        assert (user["email"], user["phone_number"]) == (colleague.email, STAFF_PHONE)
    _assert_others_refused(route, host, who)


def test_v11_card_scan_shows_name_photo_email_bio_and_note(host: Host) -> None:
    host.subject.profile_picture.save("me.png", ContentFile(b"\x89PNG\r\n\x1a\n"), save=True)
    _write_note(host)
    who = _audience(host.organization, "check_in_attendees")
    route = Route("verify_organization_member", {"code": f"member:{host.member.pk}"}, shows=host.subject.email)

    for client in (who.owner, who.allowed):
        response = route.open(client, host)
        assert response.status_code == 200, response.content
        body = response.json()
        user = body["user"]
        assert (user["first_name"], user["last_name"], user["preferred_name"]) == ("Me-first", "Me-last", "Me-pref")
        assert (user["email"], user["bio"]) == (host.subject.email, "Me-bio")
        assert host.subject.profile_picture.name in user["profile_picture_url"]
        assert body["private_note"] == "Note-about-me"
        assert PHONE not in response.content.decode()
    _assert_others_refused(route, host, who)


def test_v09_v10_v11_members_only_organization_member_staff_and_card_pages(host: Host) -> None:
    colleague = person("colleague")
    OrganizationStaff.objects.create(organization=host.organization, user=colleague)
    member_pages = [
        Route("list_organization_members", shows=host.subject.email),
        Route("get_organization_member", {"user_id": host.subject.pk}, shows=host.subject.email),
    ]
    staff_page = Route("list_organization_staff", shows=colleague.email)
    card = Route("verify_organization_member", {"code": f"member:{host.member.pk}"}, shows=host.subject.email)

    misses = [miss for route in member_pages for miss in _members_only_mismatches(route, host, any_staff=True)]
    misses += _members_only_mismatches(staff_page, host, "manage_members")
    misses += _members_only_mismatches(card, host, "check_in_attendees")

    assert misses == []


# --- applications, bans, whitelist, register, account lookup, notes ------------------------------------------


@dataclasses.dataclass
class People:
    """One application, ban, whitelist request, whitelisted account and register entry, each with a note."""

    host: Host
    applicant: RevelUser
    asker: RevelUser
    listed: RevelUser
    routes: dict[str, Route]


@pytest.fixture
def people(host: Host) -> People:
    owner = client_for(host.organization.owner)
    applicant, asker, listed = person("applicant"), person("asker"), person("listed")
    application = _post(
        client_for(applicant), "create_membership_request", {"message": "Please-let-me-in"}, 200, **host.slug
    )
    ban = Blacklist.objects.create(
        organization=host.organization,
        email="banned-person@example.com",
        first_name="Bannedfirst",
        reason="Ban-reason-words",
        created_by=host.organization.owner,
    )
    request = WhitelistRequest.objects.create(organization=host.organization, user=asker, message="Whitelist-words")
    WhitelistRequest.objects.create(
        organization=host.organization,
        user=listed,
        status=WhitelistRequest.Status.APPROVED,
        decided_by=host.organization.owner,
        decided_at=timezone.now(),
    )
    entry = {"tier_id": str(host.tier.pk), "valid_from": "2026-01-01T00:00:00Z"}
    register = [
        _post(
            owner,
            "create_member_register_record",
            {**entry, "full_name": "Entry Person", "email": email},
            201,
            **host.slug,
        )
        for email in (applicant.email, "second-entry@example.com")
    ]
    record_id = register[0]["id"]
    # An entry with the name of a member's linked entry: the pair is listed as a possible duplicate.
    _post(
        owner,
        "create_member_register_record",
        {**entry, "full_name": "Me-first Me-last", "email": "other-address@example.com"},
        201,
        **host.slug,
    )
    _write_note(host)
    _post(owner, "upsert_member_register_record_note", {"body": "Note-on-entry"}, 200, record_id=record_id, **host.slug)
    routes = [
        Route("list_membership_requests", shows="Please-let-me-in"),
        Route("list_membership_request_register_matches", {"request_id": application["id"]}, shows=applicant.email),
        Route("list_blacklist_entries", shows="Ban-reason-words"),
        Route("get_blacklist_entry", {"entry_id": ban.pk}, shows="Ban-reason-words"),
        Route("list_whitelist_requests", shows="Whitelist-words"),
        Route("get_whitelist_request", {"request_id": request.pk}, shows=asker.email),
        Route("list_whitelist_entries", shows=listed.email),
        Route("list_member_register", shows=applicant.email),
        Route("get_member_register_record", {"record_id": record_id}, shows=applicant.email),
        Route("list_member_register_possible_duplicates", shows="other-address@example.com"),
        Route("export_member_register", method="POST", status=202),
        Route("lookup_organization_user", query={"email": host.subject.email}, shows="Me-pref"),
        Route("get_user_note", {"user_id": host.subject.pk}, shows="Note-about-me"),
        Route("get_member_register_record_note", {"record_id": record_id}, shows="Note-on-entry"),
    ]
    return People(host, applicant, asker, listed, {route.url_name: route for route in routes})


_PEOPLE_ROUTES = (
    "list_membership_requests",
    "list_membership_request_register_matches",
    "list_blacklist_entries",
    "get_blacklist_entry",
    "list_whitelist_requests",
    "get_whitelist_request",
    "list_whitelist_entries",
    "list_member_register",
    "get_member_register_record",
    "list_member_register_possible_duplicates",
    "export_member_register",
    "lookup_organization_user",
    "get_user_note",
    "get_member_register_record_note",
)
_CLOSED_TO_APPS = tuple(name for name in _PEOPLE_ROUTES if "register" in name or "lookup" in name or "note" in name)


@pytest.mark.parametrize("url_name", _PEOPLE_ROUTES, ids=[f"v12-{name}" for name in _PEOPLE_ROUTES])
def test_v12_people_pages_need_manage_members(people: People, url_name: str) -> None:
    route = people.routes[url_name]
    who = _audience(people.host.organization, "manage_members")

    _assert_others_refused(route, people.host, who)
    _assert_accepted(route, people.host, who.owner, "owner")
    _assert_accepted(route, people.host, who.allowed, "allowed")


def test_v12_members_only_organization_people_pages(people: People) -> None:
    misses = [
        miss
        for route in people.routes.values()
        for miss in _members_only_mismatches(route, people.host, "manage_members")
    ]

    assert misses == []


def test_v12_people_pages_show_identity_messages_and_ban_reason(people: People) -> None:
    owner = client_for(people.host.organization.owner)
    slug = people.host.slug

    application = _only(_ok(owner, "list_membership_requests", **slug))
    assert (application["message"], application["user"]["email"]) == ("Please-let-me-in", people.applicant.email)
    assert application["user"]["first_name"] == people.applicant.first_name
    ban = _only(_ok(owner, "list_blacklist_entries", **slug))
    assert (ban["email"], ban["first_name"], ban["reason"]) == (
        "banned-person@example.com",
        "Bannedfirst",
        "Ban-reason-words",
    )
    requests = _ok(owner, "list_whitelist_requests", **slug)["results"]
    asked = [row for row in requests if row["user_email"] == people.asker.email]
    assert [(row["user_display_name"], row["message"]) for row in asked] == [
        (people.asker.get_display_name(), "Whitelist-words")
    ]
    assert _only(_ok(owner, "list_whitelist_entries", **slug))["user_email"] == people.listed.email
    register = _ok(owner, "list_member_register", **slug)["results"]
    assert sorted((row["full_name"], row["email"]) for row in register if row["full_name"] == "Entry Person") == sorted(
        [("Entry Person", people.applicant.email), ("Entry Person", "second-entry@example.com")]
    )
    file_text = export_file_text(owner, "export_member_register", **slug)
    assert "Entry Person" in file_text and people.applicant.email in file_text


@pytest.mark.parametrize("url_name", _CLOSED_TO_APPS, ids=[f"v12-{name}" for name in _CLOSED_TO_APPS])
def test_v12_register_lookup_and_notes_are_closed_to_apps(
    people: People,
    oauth_app: OAuthApplication,  # noqa: F811
    url_name: str,
) -> None:
    route = people.routes[url_name]
    owner = people.host.organization.owner
    token = make_access_token(owner, oauth_app, "org:read org:members")
    app = Client(HTTP_AUTHORIZATION=f"Bearer {token}")

    # The same token reads the applications, so the refusal is about the route and not about the token.
    _assert_accepted(people.routes["list_membership_requests"], people.host, app, "app")
    _assert_refused(route, people.host, app, 401, "app")
    _assert_accepted(route, people.host, client_for(owner), "owner")


# --- subscriptions and payments ------------------------------------------------------------------------------


@pytest.fixture
def subscription(host: Host) -> str:
    plan = MembershipSubscriptionPlan.objects.create(
        tier=host.tier,
        name="Yearly",
        price=Decimal("12.00"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.YEAR,
        period_count=1,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )
    body = {
        "user_id": str(host.subject.pk),
        "plan_id": str(plan.pk),
        "initial_payment_amount": "12.00",
        "initial_payment_currency": "EUR",
    }
    created = _post(client_for(host.organization.owner), "create_subscription", body, 201, **host.slug)
    return str(created["id"])


_SUBSCRIPTION_ROUTES = (
    "list_subscriptions",
    "get_subscription",
    "list_subscription_payments",
    "list_organization_subscription_payments",
)


def _subscription_route(url_name: str, sub_id: str, shows: str) -> Route:
    url_kwargs = {"sub_id": sub_id} if url_name in ("get_subscription", "list_subscription_payments") else {}
    # The payments of one subscription do not repeat the person; they are found by the amount.
    return Route(url_name, url_kwargs, shows="12.00" if url_name == "list_subscription_payments" else shows)


@pytest.mark.parametrize("url_name", _SUBSCRIPTION_ROUTES, ids=[f"v13-{name}" for name in _SUBSCRIPTION_ROUTES])
def test_v13_subscriptions_need_manage_subscriptions(host: Host, subscription: str, url_name: str) -> None:
    route = _subscription_route(url_name, subscription, host.subject.email)
    who = _audience(host.organization, "manage_subscriptions")

    _assert_others_refused(route, host, who)
    _assert_accepted(route, host, who.owner, "owner")
    _assert_accepted(route, host, who.allowed, "allowed")


def test_v13_members_only_organization_subscription_pages(host: Host, subscription: str) -> None:
    misses = []
    for url_name in _SUBSCRIPTION_ROUTES:
        route = _subscription_route(url_name, subscription, host.subject.email)
        misses += _members_only_mismatches(route, host, "manage_subscriptions")

    assert misses == []


def test_v13_subscriptions_show_name_email_and_amounts(host: Host, subscription: str) -> None:
    client = client_for(staff_with(host.organization, "manage_subscriptions"))

    listed = _only(_ok(client, "list_subscriptions", **host.slug))
    detail = _ok(client, "get_subscription", sub_id=subscription, **host.slug)
    for row in (listed, detail):
        assert (row["id"], row["user_display_name"], row["user_email"]) == (subscription, "Me-pref", host.subject.email)
    payment = _only(_ok(client, "list_subscription_payments", sub_id=subscription, **host.slug))
    assert (payment["amount"], payment["currency"]) == ("12.00", "EUR")
    row = _only(_ok(client, "list_organization_subscription_payments", **host.slug))
    assert (row["amount"], row["user_display_name"], row["user_email"]) == ("12.00", "Me-pref", host.subject.email)


# --- invoices and revenue ------------------------------------------------------------------------------------

_BUYER = {
    "buyer_name": "Buyer-name-me",
    "buyer_email": "buyer-me@example.com",
    "buyer_vat_id": "DE123456789",
}
_AMOUNTS: Kwargs = {"currency": "EUR"}


@dataclasses.dataclass
class Money:
    """One sold ticket with its invoice, credit note and skipped document, and one invoice of Revel's fee."""

    host: Host
    ticket: Ticket
    routes: dict[str, Route]


@pytest.fixture
def money(host: Host) -> Money:
    organization = host.organization
    event = make_event(organization, requires_ticket=True)
    ticket = give_ticket(make_free_tier(event, payment_method=TicketTier.PaymentMethod.ONLINE, price=10), host.subject)
    Payment.objects.create(
        ticket=ticket,
        user=host.subject,
        amount=Decimal("10.00"),
        platform_fee=Decimal("0.50"),
        currency="EUR",
        status=Payment.PaymentStatus.SUCCEEDED,
        stripe_session_id="cs_money",
        stripe_payment_intent_id="pi_money",
    )
    totals: Kwargs = {
        "total_gross": Decimal("10.00"),
        "total_net": Decimal("8.33"),
        "total_vat": Decimal("1.67"),
        "currency": "EUR",
    }
    invoice = AttendeeInvoice.objects.create(
        organization=organization,
        event=event,
        user=host.subject,
        stripe_session_id="cs_money",
        invoice_number="INV-1",
        status=AttendeeInvoice.InvoiceStatus.ISSUED,
        issued_at=timezone.now(),
        vat_rate=Decimal("20.00"),
        seller_name="Host",
        buyer_address="Buyer-street-me 1",
        pdf_file=ContentFile(b"%PDF-1.4", name="invoice.pdf"),
        **_BUYER,
        **totals,
    )
    AttendeeInvoiceCreditNote.objects.create(
        invoice=invoice,
        credit_note_number="CN-1",
        amount_gross=Decimal("10.00"),
        amount_net=Decimal("8.33"),
        amount_vat=Decimal("1.67"),
        issued_at=timezone.now(),
    )
    SkippedFiscalDocument.objects.create(
        organization=organization,
        event=event,
        user=host.subject,
        kind=SkippedFiscalDocument.Kind.choices[0][0],
        reason_code=SkippedFiscalDocument.ReasonCode.choices[0][0],
        policy_country="IT",
        reason="A country rule",
        stripe_session_id="cs_skipped",
        buyer_address="Buyer-street-me 1",
        **_BUYER,
        **totals,
    )
    fee = PlatformFeeInvoice.objects.create(
        organization=organization,
        invoice_number="RVL-1",
        period_start=timezone.now().date().replace(day=1),
        period_end=timezone.now().date(),
        fee_gross=Decimal("0.50"),
        fee_net=Decimal("0.42"),
        fee_vat=Decimal("0.08"),
        fee_vat_rate=Decimal("20.00"),
        org_name="Host",
        platform_business_name="Platform",
        platform_business_address="Street 1",
        platform_vat_id="ATU00000000",
        status=PlatformFeeInvoice.InvoiceStatus.ISSUED,
        pdf_file=ContentFile(b"%PDF-1.4", name="fee.pdf"),
    )
    PlatformFeeCreditNote.objects.create(
        invoice=fee,
        credit_note_number="RVL-CN-1",
        fee_gross=Decimal("0.50"),
        fee_net=Decimal("0.42"),
        fee_vat=Decimal("0.08"),
    )
    owner = client_for(organization.owner)
    export_file_text(owner, "create_revenue_report", **host.slug)
    report = _post(owner, "create_revenue_report", {}, 200, **host.slug)
    assert report["status"] == "READY", report
    routes = [
        Route("list_invoices", shows="RVL-1"),
        Route("get_invoice", {"invoice_id": fee.pk}, shows="RVL-1"),
        Route("download_invoice", {"invoice_id": fee.pk}, shows="download_url"),
        Route("list_credit_notes", shows="RVL-CN-1"),
        Route("list_attendee_invoices", shows="Buyer-name-me"),
        Route("get_attendee_invoice", {"invoice_id": invoice.pk}, shows="Buyer-street-me"),
        Route("download_attendee_invoice", {"invoice_id": invoice.pk}, shows="download_url"),
        Route("list_attendee_credit_notes", shows="CN-1"),
        Route("list_skipped_fiscal_documents", shows="Buyer-name-me"),
        Route("organization_financials", shows="10.00"),
        Route("create_revenue_report", method="POST", shows=report["id"]),
        Route("get_revenue_report", {"export_id": report["id"]}, shows=report["id"]),
    ]
    return Money(host, ticket, {route.url_name: route for route in routes})


_MONEY_ROUTES = (
    "list_invoices",
    "get_invoice",
    "download_invoice",
    "list_credit_notes",
    "list_attendee_invoices",
    "get_attendee_invoice",
    "download_attendee_invoice",
    "list_attendee_credit_notes",
    "list_skipped_fiscal_documents",
    "organization_financials",
    "create_revenue_report",
    "get_revenue_report",
)


@pytest.mark.parametrize("url_name", _MONEY_ROUTES, ids=[f"v14-{name}" for name in _MONEY_ROUTES])
def test_v14_invoices_and_revenue_are_for_the_owner_only(money: Money, url_name: str) -> None:
    route = money.routes[url_name]
    who = _audience(money.host.organization, *EVERY_PERMISSION)

    _assert_refused(route, money.host, who.allowed, 403, "staff with every permission")
    _assert_others_refused(route, money.host, who)
    _assert_accepted(route, money.host, who.owner, "owner")


def test_v14_members_only_organization_invoice_and_revenue_pages(money: Money) -> None:
    misses = [
        miss
        for route in money.routes.values()
        for miss in _members_only_mismatches(route, money.host, *EVERY_PERMISSION, owner_only=True)
    ]

    assert misses == []


def test_v14_amounts_of_one_private_event_are_for_manage_tickets(money: Money) -> None:
    who = _audience(money.host.organization, "manage_tickets")
    _close_to_members(money.host.organization)
    Event.objects.filter(pk=money.ticket.event_id).update(visibility=Event.Visibility.PRIVATE)
    url = reverse("api:event_revenue", kwargs={"event_id": money.ticket.event_id})

    for client in (who.owner, who.allowed):
        assert client.get(url).status_code == 200
    expected = {"staff": 403, "member": 404, "holder": 404, "stranger": 404, "anonymous": 401}
    assert {name: getattr(who, name).get(url).status_code for name in expected} == expected


def test_v14_owner_sees_buyer_name_address_and_vat_id(money: Money) -> None:
    owner = client_for(money.host.organization.owner)
    slug = money.host.slug

    listed = _only(_ok(owner, "list_attendee_invoices", **slug))
    detail = _ok(owner, "get_attendee_invoice", invoice_id=listed["id"], **slug)
    skipped = _only(_ok(owner, "list_skipped_fiscal_documents", **slug))
    assert (listed["buyer_name"], listed["buyer_email"]) == ("Buyer-name-me", "buyer-me@example.com")
    for row in (detail, skipped):
        assert (row["buyer_name"], row["buyer_vat_id"], row["buyer_address"]) == (
            "Buyer-name-me",
            "DE123456789",
            "Buyer-street-me 1",
        )
    text = export_file_text(owner, "create_revenue_report", **slug)
    assert "Buyer-name-me" in text and "DE123456789" in text


def test_v14_amounts_of_one_event_are_for_manage_tickets(money: Money) -> None:
    who = _audience(money.host.organization, "manage_tickets")
    url = reverse("api:event_revenue", kwargs={"event_id": money.ticket.event_id})

    for client in (who.owner, who.allowed):
        response = client.get(url)
        assert response.status_code == 200, response.content
        assert [(row["currency"], row["gross"]) for row in response.json()["by_currency"]] == [("EUR", "10.00")]
        assert "Me-first" not in response.content.decode()
    refused = ((who.staff, 403), (who.member, 403), (who.holder, 403), (who.stranger, 403), (who.anonymous, 401))
    for client, status in refused:
        response = client.get(url)
        assert response.status_code == status, response.content
        assert "10.00" not in response.content.decode()


# --- phone numbers -------------------------------------------------------------------------------------------


@dataclasses.dataclass
class PhoneView:
    """A staff view that carries a phone field, the permission that opens it, and how to read the number."""

    url_name: str
    url_kwargs: Kwargs
    permission: str
    scope: str

    def phone(self, client: Client, subject: RevelUser) -> str | None:
        """The phone number that the view gives for ``subject``."""
        body = _ok(client, self.url_name, **self.url_kwargs)
        row = _row_of(body, subject) if "results" in body else body
        assert row["user"]["email"] == subject.email
        assert "phone_number" in row["user"]
        return t.cast("str | None", row["user"]["phone_number"])


def _phone_view(host: Host, name: str) -> PhoneView:
    """Build the state that the view ``name`` shows."""
    if name in ("list_organization_members", "get_organization_member"):
        url_kwargs = dict(host.slug)
        if name == "get_organization_member":
            url_kwargs["user_id"] = host.subject.pk
        # Any staff opens the member pages.
        return PhoneView(name, url_kwargs, "", "org:read org:members")
    if name == "list_organization_staff":
        OrganizationStaff.objects.create(organization=host.organization, user=host.subject)
        return PhoneView(name, host.slug, "manage_members", "org:read org:members")
    if name == "list_series_pass_holders":
        series = EventSeries.objects.create(organization=host.organization, name="Series", slug="series")
        series_pass, _ = make_series_pass(series, payment_method="offline")
        response = reserve_pass(host.subject, series_pass)
        assert response.status_code == 200, response.content
        ids = {"series_id": series.pk, "pass_id": series_pass.pk}
        return PhoneView(name, ids, "edit_event_series", "org:read org:events org:tickets")
    event = make_event(host.organization, requires_ticket=True)
    ticket = give_ticket(make_free_tier(event), host.subject)
    url_kwargs = {"event_id": event.pk}
    if name == "get_ticket":
        url_kwargs["ticket_id"] = ticket.pk
    return PhoneView(name, url_kwargs, "manage_tickets", "org:read org:tickets")


_PHONE_VIEWS = (
    "list_tickets",
    "get_ticket",
    "list_organization_members",
    "get_organization_member",
    "list_series_pass_holders",
)


@pytest.mark.parametrize("name", _PHONE_VIEWS, ids=[f"v26-{name}" for name in _PHONE_VIEWS])
def test_v26_phone_needs_manage_members(host: Host, name: str) -> None:
    view = _phone_view(host, name)
    own = [view.permission] if view.permission else []

    without = client_for(staff_with(host.organization, *own))
    with_it = client_for(staff_with(host.organization, *own, "manage_members"))

    assert view.phone(without, host.subject) is None
    assert view.phone(with_it, host.subject) == PHONE
    assert view.phone(client_for(host.organization.owner), host.subject) == PHONE


def test_v26_an_event_override_does_not_count_for_the_phone(host: Host) -> None:
    view = _phone_view(host, "list_tickets")
    event_id = t.cast(uuid.UUID, view.url_kwargs["event_id"])
    override = PermissionMap(manage_tickets=True, manage_members=True)
    user = staff_with(host.organization, "manage_tickets")
    OrganizationStaff.objects.filter(user=user).update(
        permissions=PermissionsSchema(
            default=PermissionMap(**{name: name == "manage_tickets" for name in EVERY_PERMISSION}),
            event_overrides={event_id: override},
        ).model_dump(mode="json")
    )

    assert view.phone(client_for(user), host.subject) is None
    assert view.phone(client_for(host.organization.owner), host.subject) == PHONE


@pytest.mark.parametrize(
    "name",
    ["list_tickets", "get_ticket", "list_series_pass_holders"],
    ids=["v26-list_tickets", "v26-get_ticket", "v26-list_series_pass_holders"],
)
def test_v26_an_app_reads_the_phone_only_with_the_members_scope(
    host: Host,
    oauth_app: OAuthApplication,  # noqa: F811
    name: str,
) -> None:
    view = _phone_view(host, name)

    def app(scopes: str) -> Client:
        return Client(HTTP_AUTHORIZATION=f"Bearer {make_access_token(host.organization.owner, oauth_app, scopes)}")

    assert view.phone(app(view.scope), host.subject) is None
    assert view.phone(app(f"{view.scope} org:members"), host.subject) == PHONE


@pytest.mark.parametrize(
    "name",
    ["list_organization_members", "get_organization_member", "list_organization_staff"],
    ids=["v26-list_members", "v26-get_member", "v26-list_staff"],
)
def test_v26_member_and_staff_pages_refuse_an_app_without_the_members_scope(
    host: Host,
    oauth_app: OAuthApplication,  # noqa: F811
    name: str,
) -> None:
    view = _phone_view(host, name)

    def app(scopes: str) -> Client:
        return Client(HTTP_AUTHORIZATION=f"Bearer {make_access_token(host.organization.owner, oauth_app, scopes)}")

    response = app("org:read").get(reverse(f"api:{name}", kwargs=view.url_kwargs))
    assert response.status_code == 403, response.content
    assert PHONE not in response.content.decode()
    assert view.phone(app("org:read org:members"), host.subject) == PHONE


def test_v26_subscription_pages_give_no_phone_without_manage_members(host: Host, subscription: str) -> None:
    client = client_for(staff_with(host.organization, "manage_subscriptions"))

    for url_name in _SUBSCRIPTION_ROUTES:
        route = _subscription_route(url_name, subscription, host.subject.email)
        _assert_accepted(route, host, client, "staff")
        assert PHONE not in route.open(client, host).content.decode(), url_name
