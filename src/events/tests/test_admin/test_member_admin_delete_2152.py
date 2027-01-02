"""Deleting a member in the admin ends the live subscriptions, as ``remove_member`` does (#2152)."""

import json
import re
import typing as t
from unittest import mock
from uuid import uuid4

import pytest
import stripe
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.admin import member_status
from events.admin.row_guard import STALE_VALUE_MESSAGE
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationStaff,
)
from events.service import organization_service
from events.tests.test_admin.test_member_admin_2144 import (
    MEMBER_TABLE,
    _locks,
    _row_of,
    _store,
    _url,
)
from events.tests.test_admin.test_member_admin_subscriptions_2151 import (
    SUBSCRIPTION_TABLE,
    SubStatus,
    _messages,
    _subscribe,
    online_subscription,
    second,
)
from events.tests.test_admin.test_staff_permissions_admin_2136 import _errors, _parse, admin, plain_static_storage

__all__ = ["admin", "online_subscription", "plain_static_storage", "second"]

pytestmark = pytest.mark.django_db

Status = OrganizationMember.MembershipStatus
Path = t.Literal["delete page", "inline", "bulk"]
PATHS: list[Path] = ["delete page", "inline", "bulk"]
RECORD_TABLE = 'FROM "events_membershiprecord"'


def _post_delete(admin: Client, path: Path, members: list[OrganizationMember]) -> tuple[str, dict[str, t.Any]]:
    """The URL and the data of the POST that deletes ``members``. The delete page takes one member."""
    if path == "delete page":
        (member,) = members
        return reverse("admin:events_organizationmember_delete", args=[member.pk]), {"post": "yes"}
    if path == "bulk":
        url = reverse("admin:events_organizationmember_changelist")
        selected = [str(member.pk) for member in members]
        return url, {"action": "delete_selected", "_selected_action": selected, "post": "yes"}
    url = _url("organization", members[0])
    data: dict[str, t.Any] = _parse(admin.get(url))
    for member in members:
        data[f"memberships-{_row_of(data, member)}-DELETE"] = "on"
    return url, data


def _exists(member: OrganizationMember) -> bool:
    return OrganizationMember.objects.filter(pk=member.pk).exists()


def _status(subscription: MembershipSubscription) -> str:
    subscription.refresh_from_db()
    return subscription.status


def _record(member: OrganizationMember) -> tuple[bool, str | None]:
    record = MembershipRecord.objects.get(organization_id=member.organization_id, user_id=member.user_id)
    return record.valid_until is not None, record.ended_reason


def _cancelled_ids(cancel: mock.MagicMock) -> list[str]:
    return sorted(call.args[0] for call in cancel.call_args_list)


@pytest.mark.parametrize("path", PATHS)
def test_a_delete_ends_the_subscription_and_closes_the_record(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    second: tuple[OrganizationMember, MembershipSubscription],
    django_capture_on_commit_callbacks: t.Any,
    path: Path,
) -> None:
    pairs = [(organization_membership, online_subscription)]
    if path == "bulk":
        pairs.append(second)
    url, data = _post_delete(admin, path, [member for member, _ in pairs])
    assert _record(organization_membership) == (False, None)

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    for member, subscription in pairs:
        assert not _exists(member)
        assert _status(subscription) == SubStatus.CANCELLED
        assert _record(member) == (True, MembershipRecord.EndedReason.REMOVED)
    assert _cancelled_ids(cancel) == sorted(str(subscription.stripe_subscription_id) for _, subscription in pairs)


@pytest.mark.parametrize("role", ["owner", "staff"])
@pytest.mark.parametrize("path", PATHS)
def test_the_member_row_of_the_owner_or_of_staff_can_be_deleted(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
    path: Path,
    role: str,
) -> None:
    organization = organization_membership.organization
    user = organization_membership.user
    if role == "owner":
        Organization.objects.filter(pk=organization.pk).update(owner=user)
    else:
        OrganizationStaff.objects.create(organization=organization, user=user)
    url, data = _post_delete(admin, path, [organization_membership])

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert not _exists(organization_membership)
    assert _status(online_subscription) == SubStatus.CANCELLED
    assert OrganizationStaff.objects.filter(organization=organization, user=user).exists() == (role == "staff")
    assert cancel.call_count == 1


@pytest.mark.parametrize("path", PATHS)
def test_a_member_without_a_subscription_is_deleted(
    admin: Client,
    organization_membership: OrganizationMember,
    django_capture_on_commit_callbacks: t.Any,
    path: Path,
) -> None:
    url, data = _post_delete(admin, path, [organization_membership])

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert not _exists(organization_membership)
    assert not cancel.called


def test_a_ticked_row_with_another_posted_user_removes_the_stored_user(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    other = _subscribe(online_subscription.organization, nonmember_user, online_subscription.plan.tier, 3)
    stored_name = str(organization_membership)
    url, data = _post_delete(admin, "inline", [organization_membership])
    data["memberships-0-user"] = str(nonmember_user.pk)

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert not _exists(organization_membership)
    assert (_status(online_subscription), _status(other)) == (SubStatus.CANCELLED, SubStatus.ACTIVE)
    assert _cancelled_ids(cancel) == [online_subscription.stripe_subscription_id]
    (entry,) = LogEntry.objects.all()
    deleted = [change["deleted"]["object"] for change in json.loads(entry.change_message) if "deleted" in change]
    assert deleted == [stored_name]


@pytest.mark.parametrize("ticked_first", [True, False])
def test_a_row_can_take_the_user_of_a_row_that_is_removed_in_the_same_save(
    admin: Client,
    organization_membership: OrganizationMember,
    revel_user_factory: t.Any,
    django_capture_on_commit_callbacks: t.Any,
    ticked_first: bool,
) -> None:
    """The removal comes first, else the two rows would have the same user for a moment."""
    organization = organization_membership.organization
    other = OrganizationMember.objects.create(organization=organization, user=revel_user_factory())
    url = _url("organization", other)
    data: dict[str, t.Any] = _parse(admin.get(url))
    rows = sorted([organization_membership, other], key=lambda member: _row_of(data, member))
    ticked, moved = rows if ticked_first else rows[::-1]
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    subscription = _subscribe(organization, ticked.user, tier, 1)
    data[f"memberships-{_row_of(data, ticked)}-DELETE"] = "on"
    data[f"memberships-{_row_of(data, moved)}-user"] = str(ticked.user_id)

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    members = OrganizationMember.objects.filter(organization=organization)
    assert list(members.values_list("pk", "user_id", "status")) == [(moved.pk, ticked.user_id, Status.ACTIVE)]
    assert _status(subscription) == SubStatus.CANCELLED
    assert _cancelled_ids(cancel) == [subscription.stripe_subscription_id]
    records = MembershipRecord.objects.filter(organization=organization, user=ticked.user)
    assert records.filter(ended_reason=MembershipRecord.EndedReason.REMOVED).count() == 1
    assert records.filter(valid_until=None).count() == 1  # of the row that took the user


@pytest.mark.parametrize("row", ["existing", "new"])
def test_the_release_of_a_pending_downgrade_leaves_the_new_row_of_the_user_active(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    revel_user_factory: t.Any,
    django_capture_on_commit_callbacks: t.Any,
    row: str,
) -> None:
    """Stripe refuses the cancel until the schedule is released, and that saves the ended subscription again."""
    organization = organization_membership.organization
    other = OrganizationMember.objects.create(organization=organization, user=revel_user_factory())
    MembershipSubscription.objects.filter(pk=online_subscription.pk).update(stripe_schedule_id="sub_sched_1")
    url, data = _post_delete(admin, "inline", [organization_membership])
    if row == "existing":
        data[f"memberships-{_row_of(data, other)}-user"] = str(organization_membership.user_id)
    else:
        empty = int(data["memberships-TOTAL_FORMS"][0]) - 1
        data[f"memberships-{empty}-user"] = str(organization_membership.user_id)
        data[f"memberships-{empty}-status"] = Status.ACTIVE
    refusal = stripe.error.InvalidRequestError("The subscription is managed by a subscription schedule.", None)

    with (
        mock.patch("stripe.Subscription.cancel", side_effect=[refusal, None]) as cancel,
        mock.patch("stripe.SubscriptionSchedule.release") as release,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert cancel.call_count == 2
    assert release.call_count == 1
    assert _status(online_subscription) == SubStatus.CANCELLED
    assert online_subscription.stripe_schedule_id == ""
    member = OrganizationMember.objects.get(organization=organization, user=organization_membership.user)
    assert member.pk != organization_membership.pk
    assert member.status == Status.ACTIVE


def test_a_ticked_row_whose_stored_user_changed_is_refused(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    organization = organization_membership.organization
    other = _subscribe(organization, nonmember_user, online_subscription.plan.tier, 3)
    url, data = _post_delete(admin, "inline", [organization_membership])
    data["name"] = "Renamed"
    _store(organization_membership, user=nonmember_user)

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 200
    (formset,) = [
        inline.formset
        for inline in response.context["inline_admin_formsets"]
        if inline.formset.model is OrganizationMember
    ]
    assert list(formset.non_form_errors()) == [str(STALE_VALUE_MESSAGE)]
    assert _exists(organization_membership)
    assert (_status(online_subscription), _status(other)) == (SubStatus.ACTIVE, SubStatus.ACTIVE)
    assert Organization.objects.get(pk=organization.pk).name == organization.name
    assert not LogEntry.objects.exists()
    assert not cancel.called


def test_a_ticked_row_with_a_stale_status_is_still_deleted(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url, data = _post_delete(admin, "inline", [organization_membership])
    _store(organization_membership, status=Status.PAUSED)

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert not _exists(organization_membership)
    assert _status(online_subscription) == SubStatus.CANCELLED
    assert cancel.call_count == 1


@pytest.mark.parametrize("path", ["delete page", "bulk"])
def test_a_move_between_the_load_and_the_lock_is_refused(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
    path: Path,
) -> None:
    url, data = _post_delete(admin, path, [organization_membership])
    remove_members = member_status.remove_members

    def with_old_pairs(loaded: dict[t.Any, tuple[t.Any, t.Any]]) -> list[OrganizationMember]:
        return remove_members({pk: (uuid4(), organization_id) for pk, (_, organization_id) in loaded.items()})

    with mock.patch.object(member_status, "remove_members", side_effect=with_old_pairs) as patched:
        with mock.patch("stripe.Subscription.cancel") as cancel:
            with django_capture_on_commit_callbacks(execute=True):
                response = admin.post(url, data)

    assert patched.called
    assert response.status_code == 403
    assert _exists(organization_membership)
    assert _status(online_subscription) == SubStatus.ACTIVE
    assert not LogEntry.objects.exists()
    assert not cancel.called


def test_a_ticked_row_that_moves_between_the_load_and_the_lock_is_refused(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The page shows the new user, the forms load the old one: the subscriptions of the new user are not locked."""
    other = _subscribe(online_subscription.organization, nonmember_user, online_subscription.plan.tier, 3)
    url, data = _post_delete(admin, "inline", [organization_membership])
    data["memberships-SHOWN"] = data["memberships-SHOWN"][0].replace(
        str(organization_membership.user_id), str(nonmember_user.pk)
    )
    lock = member_status.lock_row_subscriptions

    def move_then_lock(rows: t.Iterable[tuple[t.Any, t.Any]]) -> None:
        pairs = list(rows)  # read from the loaded forms
        _store(organization_membership, user=nonmember_user)
        lock(pairs)

    with mock.patch.object(member_status, "lock_row_subscriptions", side_effect=move_then_lock):
        with mock.patch("stripe.Subscription.cancel") as cancel:
            with django_capture_on_commit_callbacks(execute=True):
                response = admin.post(url, data)

    assert response.status_code == 200
    assert str(STALE_VALUE_MESSAGE) in response.content.decode()
    assert _exists(organization_membership)
    assert (_status(online_subscription), _status(other)) == (SubStatus.ACTIVE, SubStatus.ACTIVE)
    assert not cancel.called


@pytest.mark.parametrize("moved", [False, True])
def test_a_user_who_may_delete_but_not_change_members_can_delete_a_row(
    client: Client,
    revel_user_factory: t.Any,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
    moved: bool,
) -> None:
    """Django says that no row changed for such a user, also when a row is ticked."""
    user = revel_user_factory(is_staff=True)
    names = ["view_organization", "change_organization", "view_organizationmember", "delete_organizationmember"]
    user.user_permissions.add(*Permission.objects.filter(content_type__app_label="events", codename__in=names))
    client.force_login(user)
    url = _url("organization", organization_membership)
    data: dict[str, t.Any] = {**_parse(client.get(url)), "memberships-0-DELETE": "on"}
    if moved:
        _store(organization_membership, user=nonmember_user)

    with mock.patch("stripe.Subscription.cancel") as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(url, data)

    assert response.status_code == (200 if moved else 302)
    assert _exists(organization_membership) == moved
    assert _status(online_subscription) == (SubStatus.ACTIVE if moved else SubStatus.CANCELLED)
    assert cancel.called != moved


@pytest.mark.parametrize("path", PATHS)
def test_a_delete_locks_the_subscriptions_then_the_members_then_the_record(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    second: tuple[OrganizationMember, MembershipSubscription],
    path: Path,
) -> None:
    members = [organization_membership]
    if path != "delete page":
        members.append(second[0])
    url, data = _post_delete(admin, path, members)

    with mock.patch("stripe.Subscription.cancel"), CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    locks = _locks(ctx)
    subscription_lock, member_lock, record_lock = (
        next(i for i, sql in enumerate(locks) if table in sql)
        for table in (SUBSCRIPTION_TABLE, MEMBER_TABLE, RECORD_TABLE)
    )
    assert subscription_lock < member_lock < record_lock
    first = locks[subscription_lock].replace("-", "")
    assert "ORDER BY" in first
    assert all(member.user_id.hex in first for member in members)
    # By pk: the model orders by ``created_at``, which two deletes of other selections do not share.
    assert re.search(r'ORDER BY ("events_organizationmember"."id"|1) ASC FOR UPDATE', locks[member_lock])


def test_a_failed_removal_rolls_back_the_whole_bulk(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    second: tuple[OrganizationMember, MembershipSubscription],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    url, data = _post_delete(admin, "bulk", [organization_membership, second[0]])
    remove_member = organization_service.remove_member
    calls: list[RevelUser] = []

    def fail_the_second(organization: Organization, user: RevelUser) -> None:
        calls.append(user)
        if len(calls) == 2:
            raise RuntimeError("boom")
        remove_member(organization, user)

    with mock.patch.object(organization_service, "remove_member", side_effect=fail_the_second):
        with mock.patch("stripe.Subscription.cancel") as cancel:
            with django_capture_on_commit_callbacks(execute=True), pytest.raises(RuntimeError, match="boom"):
                admin.post(url, data)

    assert len(calls) == 2
    assert _exists(organization_membership) and _exists(second[0])
    assert (_status(online_subscription), _status(second[1])) == (SubStatus.ACTIVE, SubStatus.ACTIVE)
    assert not LogEntry.objects.exists()
    assert not cancel.called


@pytest.mark.parametrize("path", PATHS)
def test_a_stripe_error_after_the_commit_keeps_the_removal(
    admin: Client,
    organization_membership: OrganizationMember,
    online_subscription: MembershipSubscription,
    django_capture_on_commit_callbacks: t.Any,
    path: Path,
) -> None:
    url, data = _post_delete(admin, path, [organization_membership])

    with mock.patch("stripe.Subscription.cancel", side_effect=stripe.error.StripeError("down")) as cancel:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin.post(url, data)

    assert cancel.call_count == 1
    assert response.status_code == 302, _errors(response)
    assert not _exists(organization_membership)
    assert _status(online_subscription) == SubStatus.CANCELLED
    assert not [message for message in _messages(response) if "down" in message]
