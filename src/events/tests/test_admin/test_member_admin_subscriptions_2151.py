"""A member status change in the admin reaches the live subscriptions, as in the API (#2151)."""

import typing as t
from unittest import mock

import pytest
import stripe
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.db import connection, transaction
from django.db.models.signals import post_save
from django.test import Client
from django.test.utils import CaptureQueriesContext
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationStaff,
)
from events.service import organization_service
from events.tests.test_admin.test_member_admin_2144 import (
    MEMBER_TABLE,
    PAGES,
    Page,
    Status,
    _errors_of,
    _field,
    _locks,
    _row_of,
    _url,
)
from events.tests.test_admin.test_staff_permissions_admin_2136 import _errors, _parse, admin, plain_static_storage

__all__ = ["admin", "plain_static_storage"]

pytestmark = pytest.mark.django_db

SubStatus = MembershipSubscription.SubscriptionStatus
SUBSCRIPTION_TABLE = 'FROM "events_membershipsubscription"'


def _subscribe(
    organization: Organization, user: RevelUser, tier: MembershipTier, number: int
) -> MembershipSubscription:
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name=f"Plan {number}",
        price=10,
        currency="EUR",
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
    )
    return MembershipSubscription.objects.create(
        user=user,
        plan=plan,
        organization=organization,
        status=SubStatus.ACTIVE,
        stripe_subscription_id=f"sub_2151_{number}",
    )


@pytest.fixture
def second(
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    revel_user_factory: t.Any,
) -> tuple[OrganizationMember, MembershipSubscription]:
    """A second subscribed member of the same organization."""
    organization = organization_membership.organization
    tier = online_subscription.plan.tier
    member = OrganizationMember.objects.create(organization=organization, user=revel_user_factory(), tier=tier)
    return member, _subscribe(organization, member.user, tier, 2)


def _messages(response: t.Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _log_messages() -> str:
    return " ".join(LogEntry.objects.values_list("change_message", flat=True))


def _state(member: OrganizationMember, subscription: MembershipSubscription) -> tuple[str, t.Any, t.Any, str]:
    member.refresh_from_db()
    subscription.refresh_from_db()
    return member.status, member.tier_id, member.user_id, subscription.status


def _pause_both(admin: Client, first: OrganizationMember, other: OrganizationMember) -> tuple[str, dict[str, t.Any]]:
    url = _url("organization", first)
    data: dict[str, t.Any] = _parse(admin.get(url))
    for member in (first, other):
        data[f"memberships-{_row_of(data, member)}-status"] = Status.PAUSED
    return url, data


@pytest.fixture
def online_subscription(organization_membership: OrganizationMember) -> MembershipSubscription:
    organization = organization_membership.organization
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    OrganizationMember.objects.filter(pk=organization_membership.pk).update(tier=tier)
    return _subscribe(organization, organization_membership.user, tier, 1)


@pytest.mark.parametrize("page", PAGES)
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (Status.BANNED, SubStatus.CANCELLED),
        (Status.CANCELLED, SubStatus.CANCELLED),
        (Status.PAUSED, SubStatus.PAUSED),
    ],
)
def test_a_status_change_reaches_the_live_subscription(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
    page: Page,
    status: str,
    expected: str,
) -> None:
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), _field(page, "status"): status}

    with mock.patch("stripe.Subscription.modify") as modify, mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    online_subscription.refresh_from_db()
    organization_membership.refresh_from_db()
    assert organization_membership.status == status
    assert online_subscription.status == expected
    assert modify.called == (status == Status.PAUSED)
    assert cancel.called == (status != Status.PAUSED)


# ---- Refusals: the same as in the API ----


@pytest.mark.parametrize("page", PAGES)
@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("ban the owner", "Not allowed."),
        ("set awaiting by hand", "This status is set by the system."),
        ("awaiting to active", "first payment to activate"),
        ("awaiting to paused", "awaiting their first payment"),
        ("change the tier", "follows their subscription plan"),
        ("clear the tier", "follows their subscription plan"),
    ],
)
def test_a_refused_change_is_a_form_error(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
    page: Page,
    case: str,
    message: str,
) -> None:
    organization = organization_membership.organization
    other_tier = MembershipTier.objects.create(organization=organization, name="Silver")
    if case == "ban the owner":
        Organization.objects.filter(pk=organization.pk).update(owner=organization_membership.user)
    if case.startswith("awaiting to"):
        OrganizationMember.objects.filter(pk=organization_membership.pk).update(status=Status.AWAITING_PAYMENT)
    field, value = {
        "ban the owner": ("status", Status.BANNED),
        "set awaiting by hand": ("status", Status.AWAITING_PAYMENT),
        "awaiting to active": ("status", Status.ACTIVE),
        "awaiting to paused": ("status", Status.PAUSED),
        "change the tier": ("tier", str(other_tier.pk)),
        "clear the tier": ("tier", ""),
    }[case]
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), _field(page, field): value}
    before = _state(organization_membership, online_subscription)

    with mock.patch("stripe.Subscription.modify") as modify, mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 200
    assert message in _errors_of(response, page)
    assert _state(organization_membership, online_subscription) == before
    assert not modify.called
    assert not cancel.called


@pytest.mark.parametrize("page", PAGES)
def test_a_platform_admin_still_bans_a_staff_member(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
    page: Page,
) -> None:
    staff = OrganizationStaff.objects.create(
        organization=organization_membership.organization, user=organization_membership.user
    )
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), _field(page, "status"): Status.BANNED}

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _state(organization_membership, online_subscription)[::3] == (Status.BANNED, SubStatus.CANCELLED)
    assert not OrganizationStaff.objects.filter(pk=staff.pk).exists()
    assert cancel.called


@pytest.mark.parametrize("page", PAGES)
def test_set_to_active_leaves_a_paused_subscription_paused(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
    page: Page,
) -> None:
    OrganizationMember.objects.filter(pk=organization_membership.pk).update(status=Status.PAUSED)
    MembershipSubscription.objects.filter(pk=online_subscription.pk).update(status=SubStatus.PAUSED)
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), _field(page, "status"): Status.ACTIVE}

    with mock.patch("stripe.Subscription.modify") as modify, mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _state(organization_membership, online_subscription)[::3] == (Status.ACTIVE, SubStatus.PAUSED)
    assert not modify.called
    assert not cancel.called


def test_an_unedited_member_page_writes_nothing(
    admin: Client, organization_membership: OrganizationMember, online_subscription: MembershipSubscription
) -> None:
    url = _url("member", organization_membership)
    data = _parse(admin.get(url))
    organization_membership.refresh_from_db()
    updated_at = organization_membership.updated_at

    with mock.patch("events.service.organization_service.update_member") as update:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    organization_membership.refresh_from_db()
    assert organization_membership.updated_at == updated_at
    assert not update.called


def test_a_move_to_another_organization_with_the_tier_cleared_is_saved(
    admin: Client, organization_membership: OrganizationMember, organization_owner_user: RevelUser
) -> None:
    """The stored tier belongs to the old organization: the move must not save it with the new one."""
    tier = MembershipTier.objects.create(organization=organization_membership.organization, name="Gold")
    OrganizationMember.objects.filter(pk=organization_membership.pk).update(tier=tier)
    other = Organization.objects.create(name="Other", slug="other", owner=organization_owner_user)
    url = _url("member", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "organization": str(other.pk), "tier": ""}

    response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    organization_membership.refresh_from_db()
    assert (organization_membership.organization_id, organization_membership.tier_id) == (other.pk, None)


@pytest.mark.parametrize("status", [None, Status.PAUSED])
@pytest.mark.parametrize("page", PAGES)
def test_the_tier_of_a_member_without_a_subscription_can_be_cleared(
    admin: Client,
    organization_membership: OrganizationMember,
    django_capture_on_commit_callbacks: t.Any,
    page: Page,
    status: str | None,
) -> None:
    tier = MembershipTier.objects.create(organization=organization_membership.organization, name="Gold")
    OrganizationMember.objects.filter(pk=organization_membership.pk).update(tier=tier)
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), _field(page, "tier"): ""}
    if status:
        data[_field(page, "status")] = status

    with django_capture_on_commit_callbacks(execute=True):
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    organization_membership.refresh_from_db()
    assert (organization_membership.status, organization_membership.tier_id) == (status or Status.ACTIVE, None)


@pytest.mark.parametrize("page", PAGES)
def test_every_save_of_the_member_carries_the_stored_status(
    admin: Client, organization_membership: OrganizationMember, nonmember_user: RevelUser, page: Page
) -> None:
    """The receivers read the status of the instance, so the save of another field must not carry the new one."""
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    data[_field(page, "user")] = str(nonmember_user.pk)
    data[_field(page, "status")] = Status.CANCELLED
    seen: list[tuple[str, str]] = []

    def record(sender: type[OrganizationMember], instance: OrganizationMember, **kwargs: t.Any) -> None:
        seen.append((instance.status, OrganizationMember.objects.get(pk=instance.pk).status))

    post_save.connect(record, sender=OrganizationMember)
    try:
        response = admin.post(url, data)
    finally:
        post_save.disconnect(record, sender=OrganizationMember)

    assert response.status_code == 302, _errors(response)
    assert seen == [(Status.ACTIVE, Status.ACTIVE), (Status.CANCELLED, Status.CANCELLED)]


# ---- Failures ----


def test_a_failed_pause_on_the_member_page_saves_nothing(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The admin also moves the row to another user: that edit is rolled back with the pause."""
    other = _subscribe(online_subscription.organization, nonmember_user, online_subscription.plan.tier, 3)
    # A live subscription of the stored user would refuse the move (#2153).
    MembershipSubscription.objects.filter(pk=online_subscription.pk).update(status=SubStatus.CANCELLED)
    url = _url("member", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "user": str(nonmember_user.pk), "status": Status.PAUSED}
    before = _state(organization_membership, other)

    with mock.patch("stripe.Subscription.modify", side_effect=stripe.error.StripeError("down")) as modify:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert modify.called
    assert response.status_code == 302
    assert response["Location"] == url
    (message,) = _messages(response)
    assert message.startswith("Nothing was saved: Payment processing failed")
    assert _state(organization_membership, other) == before
    assert not LogEntry.objects.exists()


def test_a_failed_pause_on_the_organization_page_keeps_the_other_edits(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "name": "Renamed", "memberships-0-status": Status.PAUSED}

    with mock.patch("stripe.Subscription.modify", side_effect=stripe.error.StripeError("down")):
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert Organization.objects.get(pk=organization_membership.organization_id).name == "Renamed"
    assert _state(organization_membership, online_subscription)[::3] == (Status.ACTIVE, SubStatus.ACTIVE)
    errors = [m for m in _messages(response) if "was not paused" in m]
    assert len(errors) == 1
    assert "Payment processing failed" in errors[0]
    assert "Status" not in _log_messages()
    assert "organization member" not in _log_messages()


def test_a_failed_pause_keeps_the_other_edit_of_the_same_row(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Only the status waits for the commit: the new user of the row is saved with the page, and the message says so."""
    other = _subscribe(online_subscription.organization, nonmember_user, online_subscription.plan.tier, 3)
    # A live subscription of the stored user would refuse the move (#2153).
    MembershipSubscription.objects.filter(pk=online_subscription.pk).update(status=SubStatus.CANCELLED)
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {
        **_parse(admin.get(url)),
        "memberships-0-user": str(nonmember_user.pk),
        "memberships-0-status": Status.PAUSED,
    }

    with mock.patch("stripe.Subscription.modify", side_effect=stripe.error.StripeError("down")) as modify:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert modify.called
    status, _, user_id, subscription_status = _state(organization_membership, other)
    assert (status, user_id, subscription_status) == (Status.ACTIVE, nonmember_user.pk, SubStatus.ACTIVE)
    (failed,) = [m for m in _messages(response) if "was not paused" in m]
    assert failed.endswith("This save did not change the status. The other edits were saved.")


def test_a_pause_writes_its_own_log_entry(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "memberships-0-status": Status.PAUSED}

    with mock.patch("stripe.Subscription.modify"):
        with django_capture_on_commit_callbacks() as callbacks:
            response = admin.post(url, data)
        assert "Status" not in _log_messages()  # the entry of the page does not claim the pause
        with django_capture_on_commit_callbacks(execute=True):
            for callback in callbacks:
                callback()

    assert response.status_code == 302, _errors(response)
    assert _log_messages().count("Status") == 1


@pytest.mark.parametrize("error", [stripe.error.StripeError("down"), RuntimeError("boom")])
def test_one_failed_row_does_not_stop_the_other(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    second: tuple[OrganizationMember, MembershipSubscription],
    django_capture_on_commit_callbacks: t.Any,
    error: Exception,
) -> None:
    url, data = _pause_both(admin, organization_membership, second[0])

    with mock.patch("stripe.Subscription.modify", side_effect=[error, mock.DEFAULT]) as modify:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert modify.call_count == 2
    states = [_state(organization_membership, online_subscription)[::3], _state(*second)[::3]]
    assert sorted(states) == sorted([(Status.ACTIVE, SubStatus.ACTIVE), (Status.PAUSED, SubStatus.PAUSED)])
    texts = _messages(response)
    assert len([m for m in texts if m.endswith("was paused.")]) == 1
    (failed,) = [m for m in texts if "was not paused" in m]
    if isinstance(error, RuntimeError):
        assert "was not paused: An unexpected error occurred." in failed


@pytest.mark.parametrize("moved", ["user", "organization"])
def test_a_pause_is_skipped_when_the_member_moved_after_the_page_commit(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
    moved: str,
) -> None:
    """The row now belongs to another account or organization, which the admin did not choose to pause."""
    first_user = organization_membership.user
    organization = online_subscription.organization
    if moved == "organization":
        organization = Organization.objects.create(name="Other", slug="other", owner=organization_owner_user)
    user = nonmember_user if moved == "user" else first_user
    tier = MembershipTier.objects.create(organization=organization, name="Silver")
    theirs = _subscribe(organization, user, tier, 3)
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "memberships-0-status": Status.PAUSED}

    with mock.patch("stripe.Subscription.modify") as modify:
        with django_capture_on_commit_callbacks() as callbacks:
            response = admin.post(url, data)
        OrganizationMember.objects.filter(pk=organization_membership.pk).update(
            user=user, organization=organization, tier=tier
        )
        with CaptureQueriesContext(connection) as ctx:
            for callback in callbacks:
                callback()

    assert not modify.called
    assert _state(organization_membership, theirs)[::3] == (Status.ACTIVE, SubStatus.ACTIVE)
    online_subscription.refresh_from_db()
    assert online_subscription.status == SubStatus.ACTIVE
    assert any("was not paused" in m and "was moved" in m for m in _messages(response))
    assert "Status" not in _log_messages()
    locks = _locks(ctx)
    assert first_user.pk.hex in locks[_first(locks, SUBSCRIPTION_TABLE)].replace("-", "")


@pytest.mark.parametrize(("meanwhile", "reason"), [("banned", "status changed"), ("removed", "was removed")])
def test_a_pause_is_skipped_when_the_member_changed_after_the_page_commit(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
    meanwhile: str,
    reason: str,
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "memberships-0-status": Status.PAUSED}
    members = OrganizationMember.objects.filter(pk=organization_membership.pk)

    with mock.patch("stripe.Subscription.modify") as modify:
        with django_capture_on_commit_callbacks() as callbacks:
            response = admin.post(url, data)
        if meanwhile == "banned":
            members.update(status=Status.BANNED)
        else:
            members.delete()
        for callback in callbacks:
            callback()

    assert not modify.called
    assert list(members.values_list("status", flat=True)) == ([Status.BANNED] if meanwhile == "banned" else [])
    assert any("was not paused" in m and reason in m for m in _messages(response))


def test_a_later_failure_of_the_save_rolls_back_a_ban_and_calls_no_stripe(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "memberships-0-status": Status.BANNED}
    failure = mock.patch("events.admin.organization.OrganizationAdmin.log_change", side_effect=HttpError(502, "late"))

    with failure, mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302
    assert _messages(response) == ["Nothing was saved: late"]
    assert _state(organization_membership, online_subscription)[::3] == (Status.ACTIVE, SubStatus.ACTIVE)
    assert not cancel.called


def test_a_ban_wins_over_a_staff_row_added_in_the_same_save(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {
        **_parse(admin.get(url)),
        "staff_memberships-0-user": str(organization_membership.user_id),
        "memberships-0-status": Status.BANNED,
    }

    with mock.patch("stripe.Subscription.cancel"):
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _state(organization_membership, online_subscription)[::3] == (Status.BANNED, SubStatus.CANCELLED)
    assert not OrganizationStaff.objects.filter(organization=organization_membership.organization).exists()


# ---- Locks ----


def _first(locks: list[str], table: str) -> int:
    return next(i for i, sql in enumerate(locks) if table in sql)


@pytest.mark.parametrize("page", PAGES)
def test_a_move_to_another_user_locks_the_subscriptions_of_both_before_the_member(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    page: Page,
) -> None:
    _subscribe(online_subscription.organization, nonmember_user, online_subscription.plan.tier, 3)
    url = _url(page, organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    data[_field(page, "user")] = str(nonmember_user.pk)
    data[_field(page, "status")] = Status.CANCELLED

    with mock.patch("stripe.Subscription.cancel"), CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 200  # refused: the member has a live subscription (#2153)
    assert "This member has a live subscription." in _errors_of(response, page)
    locks = _locks(ctx)
    subscriptions = locks[_first(locks, SUBSCRIPTION_TABLE)].replace("-", "")
    assert organization_membership.user_id.hex in subscriptions
    assert nonmember_user.pk.hex in subscriptions
    assert _first(locks, SUBSCRIPTION_TABLE) < _first(locks, MEMBER_TABLE)


def test_organization_page_locks_the_subscriptions_of_all_edited_rows_in_one_query(
    admin: Client,
    organization_membership: OrganizationMember,
    second: tuple[OrganizationMember, MembershipSubscription],
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = _parse(admin.get(url))
    for member in (organization_membership, second[0]):
        data[f"memberships-{_row_of(data, member)}-status"] = Status.CANCELLED

    with mock.patch("stripe.Subscription.cancel"), CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    locks = _locks(ctx)
    first = locks[_first(locks, SUBSCRIPTION_TABLE)]
    assert "ORDER BY 1 ASC FOR UPDATE" in first
    assert organization_membership.user_id.hex in first.replace("-", "")
    assert second[0].user_id.hex in first.replace("-", "")
    assert _first(locks, SUBSCRIPTION_TABLE) < _first(locks, MEMBER_TABLE)


def test_organization_page_without_a_member_edit_locks_no_subscription(
    admin: Client, organization_membership: OrganizationMember, online_subscription: MembershipSubscription
) -> None:
    """Without a pair of ids, the query would lock the live subscriptions of every organization."""
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "name": "Renamed"}

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert not [sql for sql in _locks(ctx) if SUBSCRIPTION_TABLE in sql]


def test_a_pause_after_the_commit_locks_the_subscription_before_the_member(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "memberships-0-status": Status.PAUSED}
    with django_capture_on_commit_callbacks() as callbacks:
        admin.post(url, data)

    with mock.patch("stripe.Subscription.modify") as modify, CaptureQueriesContext(connection) as ctx:
        for callback in callbacks:
            callback()

    assert modify.called
    locks = _locks(ctx)
    assert _first(locks, SUBSCRIPTION_TABLE) < _first(locks, MEMBER_TABLE)


@pytest.mark.django_db(transaction=True)
def test_the_page_after_the_redirect_says_which_member_was_paused(
    admin: Client,
    organization_membership: OrganizationMember,
    second: tuple[OrganizationMember, MembershipSubscription],
) -> None:
    """``transaction=True``: the pauses must run at the real commit, before the message middleware."""
    url, data = _pause_both(admin, organization_membership, second[0])

    with mock.patch("stripe.Subscription.modify", side_effect=[stripe.error.StripeError("down"), mock.DEFAULT]):
        response = admin.post(url, data, follow=True)

    page = response.content.decode()
    assert response.redirect_chain
    assert "was paused." in page
    assert "was not paused: Payment processing failed" in page


@pytest.mark.django_db(transaction=True)
def test_a_hook_that_fails_after_a_pause_committed_does_not_report_a_failed_pause(
    admin: Client, organization_membership: OrganizationMember, online_subscription: MembershipSubscription
) -> None:
    """``transaction=True``: the transaction of the pause must really commit before its hook fails."""
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), "memberships-0-status": Status.PAUSED}
    real_update = organization_service.update_member

    def fail() -> None:
        raise RuntimeError("the broker is down")

    def update_then_fail(*args: t.Any, **kwargs: t.Any) -> OrganizationMember:
        member = real_update(*args, **kwargs)
        transaction.on_commit(fail)
        return member

    with mock.patch("stripe.Subscription.modify"):
        with mock.patch("events.service.organization_service.update_member", side_effect=update_then_fail):
            response = admin.post(url, data, follow=True)

    assert _state(organization_membership, online_subscription)[::3] == (Status.PAUSED, SubStatus.PAUSED)
    page = response.content.decode()
    assert "was paused." in page
    assert "was not paused" not in page
