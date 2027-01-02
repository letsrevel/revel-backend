"""The admin does not move a member row while the stored member has a live subscription (#2153)."""

import typing as t
from unittest import mock

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from accounts.models import RevelUser
from events.models import MembershipSubscription, MembershipTier, Organization, OrganizationMember
from events.tests.test_admin.test_member_admin_2144 import (
    MEMBER_TABLE,
    PAGES,
    Page,
    Status,
    _field,
    _url,
)
from events.tests.test_admin.test_member_admin_subscriptions_2151 import (
    SUBSCRIPTION_TABLE,
    SubStatus,
    _subscribe,
    online_subscription,
)
from events.tests.test_admin.test_staff_permissions_admin_2136 import _errors, _parse, admin, plain_static_storage

__all__ = ["admin", "online_subscription", "plain_static_storage"]

pytestmark = pytest.mark.django_db

Field = t.Literal["user", "organization"]
# The organization page has no ``organization`` field in its member rows.
MOVES: list[tuple[Page, Field]] = [("organization", "user"), ("member", "user"), ("member", "organization")]
LIVE = [status for status in SubStatus if status not in MembershipSubscription.TERMINAL_STATUSES]
ENDED = [status for status in SubStatus if status in MembershipSubscription.TERMINAL_STATUSES]


def _message(name: Field) -> str:
    return f"This member has a live subscription. End the subscription first, then change the {name}."


@pytest.fixture
def other_organization(organization_owner_user: RevelUser) -> Organization:
    return Organization.objects.create(name="Other", slug="other", owner=organization_owner_user)


def _move(
    admin: Client, page: Page, name: Field, member: OrganizationMember, target: RevelUser | Organization
) -> tuple[str, dict[str, t.Any]]:
    """The URL and the data of the POST that gives ``member`` another user or organization."""
    url = _url(page, member)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), _field(page, name): str(target.pk)}
    if name == "organization":
        data["tier"] = ""  # the model refuses the tier of the old organization
    return url, data


def _field_errors(response: t.Any, page: Page) -> dict[str, list[str]]:
    if page == "member":
        form = response.context["adminform"].form
    else:
        (formset,) = [
            inline.formset
            for inline in response.context["inline_admin_formsets"]
            if inline.formset.model is OrganizationMember
        ]
        form = formset.forms[0]
    return {name: list(errors) for name, errors in form.errors.items()}


def _row(member: OrganizationMember) -> tuple[t.Any, ...]:
    return OrganizationMember.objects.values_list("user_id", "organization_id", "status", "tier_id").get(pk=member.pk)


@pytest.mark.parametrize("status", [None, Status.CANCELLED])
@pytest.mark.parametrize("page", PAGES)
def test_a_member_with_a_live_subscription_keeps_its_user(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
    page: Page,
    status: str | None,
) -> None:
    url, data = _move(admin, page, "user", organization_membership, nonmember_user)
    if status:
        data[_field(page, "status")] = status
    before = _row(organization_membership)

    with mock.patch("stripe.Subscription.modify") as modify, mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 200
    assert _field_errors(response, page) == {"user": [_message("user")]}
    assert _row(organization_membership) == before
    online_subscription.refresh_from_db()
    assert online_subscription.status == SubStatus.ACTIVE
    assert not modify.called
    assert not cancel.called


def test_a_member_with_a_live_subscription_keeps_its_organization(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    other_organization: Organization,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url, data = _move(admin, "member", "organization", organization_membership, other_organization)
    before = _row(organization_membership)

    with mock.patch("stripe.Subscription.modify") as modify, mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 200
    assert _field_errors(response, "member") == {"organization": [_message("organization")]}
    assert _row(organization_membership) == before
    online_subscription.refresh_from_db()
    assert online_subscription.status == SubStatus.ACTIVE
    assert not modify.called
    assert not cancel.called


@pytest.mark.parametrize(("status", "refused"), [(s, True) for s in LIVE] + [(s, False) for s in ENDED])
def test_only_a_subscription_that_has_not_ended_blocks_the_move(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    status: str,
    refused: bool,
) -> None:
    MembershipSubscription.objects.filter(pk=online_subscription.pk).update(status=status)
    url, data = _move(admin, "member", "user", organization_membership, nonmember_user)
    user_id = organization_membership.user_id

    response = admin.post(url, data)

    assert response.status_code == (200 if refused else 302), _errors(response)
    assert _row(organization_membership)[0] == (user_id if refused else nonmember_user.pk)


@pytest.mark.parametrize(("page", "name"), MOVES)
def test_a_member_without_a_subscription_can_be_moved(
    admin: Client,
    organization_membership: OrganizationMember,
    nonmember_user: RevelUser,
    other_organization: Organization,
    page: Page,
    name: Field,
) -> None:
    target = nonmember_user if name == "user" else other_organization
    url, data = _move(admin, page, name, organization_membership, target)

    response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _row(organization_membership)[0 if name == "user" else 1] == target.pk


@pytest.mark.parametrize("page", PAGES)
def test_a_subscription_of_the_new_user_does_not_block_the_move(
    admin: Client, organization_membership: OrganizationMember, nonmember_user: RevelUser, page: Page
) -> None:
    organization = organization_membership.organization
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    _subscribe(organization, nonmember_user, tier, 1)
    url, data = _move(admin, page, "user", organization_membership, nonmember_user)

    response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _row(organization_membership)[0] == nonmember_user.pk


@pytest.mark.parametrize(("page", "name"), MOVES)
def test_a_subscription_in_another_organization_does_not_block_the_move(
    admin: Client,
    organization_membership: OrganizationMember,
    nonmember_user: RevelUser,
    other_organization: Organization,
    organization_owner_user: RevelUser,
    page: Page,
    name: Field,
) -> None:
    elsewhere = Organization.objects.create(name="Third", slug="third", owner=organization_owner_user)
    tier = MembershipTier.objects.create(organization=elsewhere, name="Gold")
    _subscribe(elsewhere, organization_membership.user, tier, 1)
    target = nonmember_user if name == "user" else other_organization
    url, data = _move(admin, page, name, organization_membership, target)

    response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _row(organization_membership)[0 if name == "user" else 1] == target.pk


def test_a_ticked_row_with_another_user_is_not_refused(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url, data = _move(admin, "organization", "user", organization_membership, nonmember_user)
    data["memberships-0-DELETE"] = "on"

    with mock.patch("stripe.Subscription.cancel"):
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert not OrganizationMember.objects.filter(pk=organization_membership.pk).exists()


@pytest.mark.parametrize("page", PAGES)
def test_the_live_subscription_check_runs_after_the_member_lock(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    page: Page,
) -> None:
    """A subscription can commit between the subscription locks and the member lock."""
    url, data = _move(admin, page, "user", organization_membership, nonmember_user)

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 200
    queries = [q["sql"] for q in ctx.captured_queries]
    member_lock = next(i for i, sql in enumerate(queries) if MEMBER_TABLE in sql and "FOR UPDATE" in sql)
    checks = [i for i, sql in enumerate(queries) if SUBSCRIPTION_TABLE in sql and sql.startswith('SELECT 1 AS "a"')]
    assert checks
    assert min(checks) > member_lock
