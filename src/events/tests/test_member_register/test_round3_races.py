"""Races between a write that waits for a lock and a change that commits meanwhile (#1874, review round 3).

Each test commits the competing change at the step between the unlocked read and the lock it must re-check.
A late row is never locked (that would break the order user -> subscription -> member -> record): the write
answers 409 and the caller retries.
"""

import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.db.models import Exists
from django.test.utils import CaptureQueriesContext
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
)
from events.service import member_register_admin_service as admin_service
from events.service import member_register_linking, member_register_reconciliation, member_register_subscriptions
from events.service.member_register_reconciliation import merge_records, unlink_record

from .conftest import RecordFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def plan(link_tier: MembershipTier) -> MembershipSubscriptionPlan:
    """An OFFLINE plan on the register tier."""
    return MembershipSubscriptionPlan.objects.create(
        tier=link_tier,
        name="Yearly",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )


@pytest.fixture
def make_sub(organization: Organization, plan: MembershipSubscriptionPlan) -> t.Callable[..., MembershipSubscription]:
    """Create a subscription (account-less on ``record`` by default)."""

    def _make(record: MembershipRecord | None = None, **extra: t.Any) -> MembershipSubscription:
        fields: dict[str, t.Any] = {
            "plan": plan,
            "organization": organization,
            "status": MembershipSubscription.SubscriptionStatus.PENDING,
            "record": record,
        }
        fields.update(extra)
        return MembershipSubscription.objects.create(**fields)

    return _make


@pytest.fixture
def account(django_user_model: type[RevelUser]) -> RevelUser:
    """A verified account whose email matches no register entry."""
    return django_user_model.objects.create_user(
        username="acct@example.com", email="acct@example.com", password="pw", email_verified=True
    )


@pytest.fixture
def other_account(django_user_model: type[RevelUser]) -> RevelUser:
    """A second verified account."""
    return django_user_model.objects.create_user(
        username="other@example.com", email="other@example.com", password="pw", email_verified=True
    )


def _before_record_lock(action: t.Callable[[], t.Any]) -> t.Any:
    """Patch ``reconciliation._lock_records`` so ``action`` commits just before the record lock."""
    real = member_register_reconciliation._lock_records

    def wrapper(*pks: t.Any) -> t.Any:
        action()
        return real(*pks)

    return patch.object(member_register_reconciliation, "_lock_records", side_effect=wrapper)


# ------------------------------------------------------------------------------------------------ F1


def test_adoption_skips_an_entry_whose_subscription_the_locked_query_could_not_see(
    organization: Organization,
    make_record: RecordFactory,
    make_sub: t.Callable[..., MembershipSubscription],
    account: RevelUser,
) -> None:
    """The exclude runs on the statement snapshot: a row that a creator committed meanwhile is not seen by it."""
    record = make_record(email=account.email)
    make_sub(record)
    member = OrganizationMember.objects.create(organization=organization, user=account)
    stale = Exists(MembershipSubscription.objects.none())  # what the snapshot saw: no account-less row

    with patch.object(member_register_subscriptions, "has_account_less_subscription", return_value=stale):
        assert member_register_linking.adopt_unlinked_record(member) is None

    record.refresh_from_db()
    assert record.user_id is None


# ------------------------------------------------------------------------------------------------ F2


def test_merge_answers_409_when_the_survivor_was_linked_after_the_unlocked_read(
    make_record: RecordFactory, account: RevelUser
) -> None:
    survivor = make_record(full_name="Survivor", email="s@example.com")
    absorbed = make_record(full_name="Dup", email="dup@example.com")
    stale_survivor = MembershipRecord.objects.get(pk=survivor.pk)  # the controller read it without a lock

    def link_survivor() -> None:
        MembershipRecord.objects.filter(pk=survivor.pk).update(user=account)

    with _before_record_lock(link_survivor):
        with pytest.raises(HttpError) as exc:
            merge_records(stale_survivor, absorbed, can_manage_subscriptions=True)

    assert exc.value.status_code == 409
    assert MembershipRecord.objects.get(pk=absorbed.pk).merged_into_id is None


# ------------------------------------------------------------------------------------------------ F3


def test_unlink_answers_409_when_the_entry_was_merged_after_the_unlocked_read(
    make_record: RecordFactory,
) -> None:
    survivor = make_record(full_name="Survivor", email="s@example.com")
    entry = make_record(full_name="Dup", email="dup@example.com")
    stale = MembershipRecord.objects.get(pk=entry.pk)

    with _before_record_lock(lambda: MembershipRecord.objects.filter(pk=entry.pk).update(merged_into=survivor)):
        with pytest.raises(HttpError) as exc:
            unlink_record(stale, can_manage_subscriptions=True)

    assert exc.value.status_code == 409


def test_unlink_of_a_merged_entry_answers_409_when_its_survivor_was_linked_since(
    make_record: RecordFactory, account: RevelUser
) -> None:
    survivor = make_record(full_name="Survivor", email="s@example.com")
    entry = make_record(full_name="Dup", email="dup@example.com", merged_into=survivor)
    stale = MembershipRecord.objects.get(pk=entry.pk)

    with _before_record_lock(lambda: MembershipRecord.objects.filter(pk=survivor.pk).update(user=account)):
        with pytest.raises(HttpError) as exc:
            unlink_record(stale, can_manage_subscriptions=True)

    assert exc.value.status_code == 409


def test_unlink_of_a_linked_survivor_answers_409_when_another_entry_was_merged_into_it_since(
    make_record: RecordFactory, account: RevelUser
) -> None:
    survivor = make_record(full_name="Survivor", email="s@example.com", user=account)
    late = make_record(full_name="Late", email="late@example.com")
    stale = MembershipRecord.objects.get(pk=survivor.pk)

    with _before_record_lock(lambda: MembershipRecord.objects.filter(pk=late.pk).update(merged_into=survivor)):
        with pytest.raises(HttpError) as exc:
            unlink_record(stale, can_manage_subscriptions=True)

    assert exc.value.status_code == 409


# ------------------------------------------------------------------------------------------------ F4


def _creator_commits_before_entry_lock(
    record: MembershipRecord, make_sub: t.Callable[..., MembershipSubscription]
) -> t.Any:
    real = admin_service._lock_after_member_check

    def wrapper(rec: MembershipRecord) -> MembershipRecord:
        make_sub(record)  # a create_record_subscription commits just before the entry lock
        return real(rec)

    return patch.object(admin_service, "_lock_after_member_check", side_effect=wrapper)


def test_end_record_answers_409_for_a_subscription_created_before_the_entry_lock(
    make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription]
) -> None:
    record = make_record()
    first = make_sub(record, status=MembershipSubscription.SubscriptionStatus.CANCELLED)

    with _creator_commits_before_entry_lock(record, make_sub):
        with pytest.raises(HttpError) as exc:
            admin_service.end_record(record, reason=MembershipRecord.EndedReason.CANCELLED, valid_until=None)

    assert exc.value.status_code == 409
    assert MembershipRecord.objects.get(pk=record.pk).valid_until is None
    assert MembershipSubscription.objects.get(pk=first.pk).status == MembershipSubscription.SubscriptionStatus.CANCELLED


def test_delete_record_answers_409_for_a_subscription_created_before_the_entry_lock(
    make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription]
) -> None:
    record = make_record()
    make_sub(record, status=MembershipSubscription.SubscriptionStatus.CANCELLED)

    with _creator_commits_before_entry_lock(record, make_sub):
        with pytest.raises(HttpError) as exc:
            admin_service.delete_record(record)

    assert exc.value.status_code == 409
    assert MembershipRecord.objects.filter(pk=record.pk).exists()


# ------------------------------------------------------------------------------------------------ F5


def test_applicant_approval_locks_the_account_before_the_subscriptions(
    organization: Organization,
    make_record: RecordFactory,
    make_sub: t.Callable[..., MembershipSubscription],
    account: RevelUser,
) -> None:
    from events.service.organization_service.membership import _link_register_entry_to_applicant

    record = make_record()
    make_sub(record)
    request = OrganizationMembershipRequest.objects.create(organization=organization, user=account)

    with CaptureQueriesContext(connection) as ctx:
        _link_register_entry_to_applicant(record, request, can_manage_subscriptions=True)

    locks = [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"] or "FOR UPDATE" in q["sql"]]
    assert 'FROM "accounts_reveluser"' in locks[0] and "FOR NO KEY UPDATE" in locks[0]
    assert 'FROM "events_membershipsubscription"' in locks[1]


def test_end_record_answers_409_when_an_unlink_handed_rows_back_before_the_entry_lock(
    make_record: RecordFactory, account: RevelUser
) -> None:
    """The unlocked read saw a linked entry; an unlink commits before the lock and hands rows back."""
    record = make_record(user=account)
    stale = MembershipRecord.objects.get(pk=record.pk)
    real = admin_service._lock_after_member_check

    def wrapper(rec: MembershipRecord) -> MembershipRecord:
        MembershipRecord.objects.filter(pk=record.pk).update(user=None)  # an unlink commits here
        return real(rec)

    with patch.object(admin_service, "_lock_after_member_check", side_effect=wrapper):
        with pytest.raises(HttpError) as exc:
            admin_service.end_record(stale, reason=MembershipRecord.EndedReason.CANCELLED, valid_until=None)

    assert exc.value.status_code == 409
    assert MembershipRecord.objects.get(pk=record.pk).valid_until is None
