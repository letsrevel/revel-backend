"""An admin save keeps a member status or tier that changed after the page was opened (#2144)."""

import json
import re
import threading
import typing as t

import pytest
from django.contrib.auth.models import Permission
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import (
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
)
from events.tests.test_admin.test_staff_permissions_admin_2136 import (
    STALE,
    _errors,
    _parse,
    _wait_for_a_blocked_query,
    admin,
    plain_static_storage,
)

__all__ = ["admin", "plain_static_storage"]

pytestmark = pytest.mark.django_db

Status = OrganizationMember.MembershipStatus
Page = t.Literal["organization", "member"]
PAGES: list[Page] = ["organization", "member"]
MEMBER_TABLE = 'FROM "events_organizationmember"'


def _url(page: Page, member: OrganizationMember) -> str:
    if page == "organization":
        return reverse("admin:events_organization_change", args=[member.organization_id])
    return reverse("admin:events_organizationmember_change", args=[member.pk])


def _field(page: Page, name: str, row: int = 0) -> str:
    return f"memberships-{row}-{name}" if page == "organization" else name


def _shown_field(page: Page) -> str:
    return "memberships-SHOWN" if page == "organization" else "shown"


def _store(member: OrganizationMember, **values: t.Any) -> None:
    """Another save changes the stored member."""
    OrganizationMember.objects.filter(pk=member.pk).update(**values)


def _stored(member: OrganizationMember) -> tuple[str, t.Any]:
    return OrganizationMember.objects.values_list("status", "tier_id").get(pk=member.pk)


def _row_of(data: dict[str, t.Any], member: OrganizationMember) -> int:
    return next(
        i for i in range(int(data["memberships-TOTAL_FORMS"][0])) if data[f"memberships-{i}-id"] == [str(member.pk)]
    )


@pytest.fixture
def tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Gold")


@pytest.fixture
def subscription(organization_membership: OrganizationMember, tier: MembershipTier) -> MembershipSubscription:
    """A live subscription of the member: a member save locks it before the member row."""
    plan = MembershipSubscriptionPlan.objects.create(tier=tier, name="Monthly", price=10, currency="EUR")
    return MembershipSubscription.objects.create(
        user=organization_membership.user,
        plan=plan,
        organization=organization_membership.organization,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
    )


def test_organization_page_does_not_write_an_untouched_row(
    admin: Client, organization_membership: OrganizationMember, tier: MembershipTier
) -> None:
    url = _url("organization", organization_membership)
    data = _parse(admin.get(url))
    _store(organization_membership, status=Status.CANCELLED, tier=tier)

    response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    assert Organization.objects.get(pk=organization_membership.organization_id).name == "Renamed"
    assert _stored(organization_membership) == (Status.CANCELLED, tier.pk)


def test_member_page_refuses_an_unedited_save_with_old_values(
    admin: Client, organization_membership: OrganizationMember
) -> None:
    url = _url("member", organization_membership)
    data = _parse(admin.get(url))
    _store(organization_membership, status=Status.CANCELLED)

    response = admin.post(url, data)

    assert response.status_code == 200
    assert STALE in _errors_of(response, "member")
    assert _stored(organization_membership) == (Status.CANCELLED, None)


def _errors_of(response: t.Any, page: Page) -> str:
    if page == "organization":
        return _errors(response)
    return str(response.context["adminform"].form.errors)


@pytest.mark.parametrize("page", PAGES)
def test_an_edited_row_with_old_values_is_refused(
    admin: Client, organization_membership: OrganizationMember, tier: MembershipTier, page: Page
) -> None:
    url = _url(page, organization_membership)
    data = _parse(admin.get(url))
    _store(organization_membership, tier=tier)
    data[_field(page, "status")] = [Status.PAUSED]

    response = admin.post(url, data)

    assert response.status_code == 200
    assert STALE in _errors_of(response, page)
    assert _stored(organization_membership) == (Status.ACTIVE, tier.pk)

    # The page that is shown again keeps the first shown values: a second save without a reload is refused too.
    again = _parse(response)
    assert again[_shown_field(page)] == data[_shown_field(page)]
    assert admin.post(url, again).status_code == 200
    assert _stored(organization_membership) == (Status.ACTIVE, tier.pk)


@pytest.mark.parametrize("page", PAGES)
@pytest.mark.parametrize("shown", [None, "not json", "[]", "{}"])
def test_an_edited_row_without_a_valid_shown_value_is_refused(
    admin: Client, organization_membership: OrganizationMember, page: Page, shown: str | None
) -> None:
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), _field(page, "status"): Status.PAUSED}
    del data[_shown_field(page)]
    if shown is not None:
        data[_shown_field(page)] = shown

    response = admin.post(url, data)

    assert response.status_code == 200
    assert STALE in _errors_of(response, page)
    assert _stored(organization_membership) == (Status.ACTIVE, None)


@pytest.mark.parametrize("page", PAGES)
def test_an_edit_of_the_current_values_is_saved(
    admin: Client, organization_membership: OrganizationMember, tier: MembershipTier, page: Page
) -> None:
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    data[_field(page, "tier")] = str(tier.pk)

    response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _stored(organization_membership) == (Status.ACTIVE, tier.pk)


def test_organization_page_still_adds_a_member_and_deletes_a_stale_row(
    admin: Client, organization_membership: OrganizationMember, nonmember_user: RevelUser
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    _store(organization_membership, status=Status.CANCELLED)
    new = {"memberships-1-user": str(nonmember_user.pk), "memberships-1-status": Status.ACTIVE}

    response = admin.post(url, {**data, **new, "memberships-0-DELETE": "on"})

    assert response.status_code == 302, _errors(response)
    members = OrganizationMember.objects.filter(organization=organization_membership.organization)
    assert [m.user for m in members] == [nonmember_user]


@pytest.mark.parametrize("then", ["untouched", "added again", "ticked for deletion"])
def test_organization_page_ignores_a_row_that_was_removed(
    admin: Client, organization_membership: OrganizationMember, then: str
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    organization = organization_membership.organization
    user = organization_membership.user
    organization_membership.delete()
    expected = []
    if then == "added again":
        expected = [OrganizationMember.objects.create(organization=organization, user=user, status=Status.PAUSED)]
    if then == "ticked for deletion":
        data["memberships-0-DELETE"] = "on"

    response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    assert Organization.objects.get(pk=organization.pk).name == "Renamed"
    members = OrganizationMember.objects.filter(organization=organization)
    assert [(m.pk, m.status) for m in members] == [(m.pk, Status.PAUSED) for m in expected]


def test_organization_page_adds_again_a_member_whose_row_was_removed(
    admin: Client, organization_membership: OrganizationMember
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    user = organization_membership.user
    organization_membership.delete()
    new = {"memberships-1-user": str(user.pk), "memberships-1-status": Status.PAUSED}

    response = admin.post(url, {**data, **new})

    assert response.status_code == 302, _errors(response)
    members = OrganizationMember.objects.filter(organization=organization_membership.organization)
    assert [(m.user, m.status) for m in members] == [(user, Status.PAUSED)]


@pytest.mark.parametrize("page", ["organization", "add"])
def test_a_new_member_with_a_forged_id_and_no_user_is_refused(
    admin: Client, organization_membership: OrganizationMember, page: str
) -> None:
    if page == "add":
        url, row = reverse("admin:events_organizationmember_add"), ""
    else:
        url, row = _url("organization", organization_membership), "memberships-1-"
    data: dict[str, t.Any] = _parse(admin.get(url))

    response = admin.post(url, {**data, f"{row}id": "junk", f"{row}status": Status.ACTIVE})

    assert response.status_code == 200
    assert OrganizationMember.objects.count() == 1


def test_organization_page_refuses_an_edit_of_a_row_that_was_removed(
    admin: Client, organization_membership: OrganizationMember
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    organization = organization_membership.organization
    organization_membership.delete()

    response = admin.post(url, {**data, "memberships-0-status": Status.PAUSED})

    assert response.status_code == 200
    assert not OrganizationMember.objects.filter(organization=organization).exists()


def test_a_member_row_adds_no_hidden_input(admin: Client, organization_membership: OrganizationMember) -> None:
    """Django refuses a POST with over 1000 inputs, so the inline has one hidden copy of the values of all rows."""
    data = _parse(admin.get(_url("organization", organization_membership)))
    row = {k for k in data if k.startswith(("memberships-0-", "initial-memberships-0-"))}  # Django's own too

    # ``tier`` has no selected option here, so the parser does not list it.
    assert row == {f"memberships-0-{name}" for name in ("id", "organization", "user", "status")}
    (shown,) = json.loads(data["memberships-SHOWN"][0]).values()
    assert set(shown) == {"user", "status", "tier"}


def test_member_page_hides_the_row_of_the_shown_value(
    admin: Client, organization_membership: OrganizationMember
) -> None:
    response = admin.get(_url("member", organization_membership))

    hidden = {
        field.field.name: "hidden" in fieldset.classes
        for fieldset in response.context["adminform"]
        for line in fieldset
        for field in line
        if not field.is_readonly
    }
    assert hidden == {"user": False, "organization": False, "tier": False, "status": False, "shown": True}


@pytest.mark.parametrize("extra", [[], ["change_organizationmember"]])
@pytest.mark.parametrize("page", PAGES)
def test_a_user_who_cannot_change_the_organization_can_open_the_page(
    client: Client,
    revel_user_factory: t.Any,
    organization_membership: OrganizationMember,
    page: Page,
    extra: list[str],
) -> None:
    viewer = revel_user_factory(is_staff=True)
    codenames = ["view_organization", "view_organizationmember", *extra]
    viewer.user_permissions.add(*Permission.objects.filter(content_type__app_label="events", codename__in=codenames))
    client.force_login(viewer)

    response = client.get(_url(page, organization_membership))

    assert response.status_code == 200
    if page == "organization":
        # No cell for ``shown``: the row would not line up with the column headers.
        assert "field-user" in response.content.decode()
        assert not re.search(r"field-shown\b", response.content.decode())


# ---- Locks ----


def _locks(ctx: CaptureQueriesContext) -> list[str]:
    return [q["sql"] for q in ctx.captured_queries if "UPDATE" in q["sql"] and "FOR " in q["sql"]]


@pytest.mark.parametrize("page", PAGES)
def test_a_ban_locks_the_organization_then_the_subscription_then_the_member(
    admin: Client,
    organization_membership: OrganizationMember,
    subscription: MembershipSubscription,
    tier: MembershipTier,
    page: Page,
) -> None:
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    data[_field(page, "status")] = Status.BANNED
    data[_field(page, "tier")] = str(tier.pk)

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    locks = _locks(ctx)
    organization_lock, subscription_lock, member_lock = (
        next(i for i, sql in enumerate(locks) if table in sql)
        for table in ('FROM "events_organization" ', 'FROM "events_membershipsubscription"', MEMBER_TABLE)
    )
    assert organization_lock < subscription_lock < member_lock


def test_organization_page_locks_only_the_edited_rows_in_pk_order(
    admin: Client, organization: Organization, revel_user_factory: t.Any
) -> None:
    members = [
        OrganizationMember.objects.create(organization=organization, user=revel_user_factory()) for _ in range(3)
    ]
    url = _url("organization", members[0])
    data: dict[str, t.Any] = _parse(admin.get(url))
    for member in members[:2]:
        data[f"memberships-{_row_of(data, member)}-status"] = Status.PAUSED

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    first = next(sql for sql in _locks(ctx) if MEMBER_TABLE in sql)
    assert "ORDER BY 1 ASC FOR UPDATE" in first
    assert {m for m in members if m.pk.hex in first.replace("-", "")} == set(members[:2])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("page", PAGES)
def test_a_save_waits_for_a_status_change_that_is_not_committed(
    admin: Client, organization_membership: OrganizationMember, tier: MembershipTier, page: Page
) -> None:
    """``transaction=True``: two connections must see each other's commits and wait for each other's locks."""
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    data[_field(page, "tier")] = str(tier.pk)
    changed = threading.Event()
    waited: list[bool] = []

    def cancel() -> None:
        try:
            with transaction.atomic():
                OrganizationMember.objects.select_for_update().get(pk=organization_membership.pk)
                _store(organization_membership, status=Status.CANCELLED)
                changed.set()
                waited.append(_wait_for_a_blocked_query())
        finally:
            changed.set()
            connection.close()

    thread = threading.Thread(target=cancel)
    thread.start()
    assert changed.wait(10)
    response = admin.post(url, data)
    thread.join(20)

    assert waited == [True]
    assert STALE in _errors_of(response, page)
    assert _stored(organization_membership) == (Status.CANCELLED, None)
