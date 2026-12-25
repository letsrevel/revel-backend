"""Free self-service completion keeps parity with the staff path (#1845, #1856)."""

import threading
import time
import typing as t
from unittest import mock

import pytest
from django.db import connection

from accounts.models import RevelUser
from common.utils import update_or_create_with_race_protection as real_update_or_create
from events.models import (
    Blacklist,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationStaff,
)
from events.service.membership_manager import MembershipApplicationIneligibleError
from events.service.membership_manager.enums import MembershipReasonCode
from events.service.membership_manager.service import apply_for_membership
from events.service.organization_service.membership import update_member

Status = OrganizationMember.MembershipStatus


@pytest.fixture
def org(organization: Organization) -> Organization:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save()
    return organization


@pytest.fixture
def free_tier(org: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=org, name="Free")


def _assert_refused_untouched(
    org: Organization, user: RevelUser, tier: MembershipTier, expected: Status | None
) -> None:
    with pytest.raises(MembershipApplicationIneligibleError) as exc_info:
        apply_for_membership(user=user, organization=org, tier=tier, notes=None, questionnaire_submission_id=None)
    assert exc_info.value.eligibility.reason_code == MembershipReasonCode.BLACKLISTED
    member = OrganizationMember.objects.filter(organization=org, user=user).first()
    assert (member.status if member else None) == expected
    assert not OrganizationMembershipRequest.objects.filter(
        organization=org, user=user, status=OrganizationMembershipRequest.Status.COMPLETED
    ).exists()


@pytest.mark.django_db
def test_banned_staff_cannot_self_complete_free_application(
    org: Organization, free_tier: MembershipTier, organization_staff_user: RevelUser
) -> None:
    """The gate chain lets staff through before BlacklistGate, so the completion itself must refuse a BANNED row."""
    # A ban removes the staff row, so the staff row is added after it.
    OrganizationMember.objects.create(organization=org, user=organization_staff_user, status=Status.BANNED)
    OrganizationStaff.objects.create(organization=org, user=organization_staff_user)

    _assert_refused_untouched(org, organization_staff_user, free_tier, Status.BANNED)


@pytest.mark.django_db
@pytest.mark.parametrize("prior_status", [None, Status.CANCELLED])
def test_hard_blacklisted_staff_cannot_self_complete_free_application(
    org: Organization,
    free_tier: MembershipTier,
    organization_staff_user: RevelUser,
    prior_status: Status | None,
) -> None:
    """A hard-blacklisted staff user is refused whether they have no member row or a CANCELLED one."""
    if prior_status is not None:
        OrganizationMember.objects.create(organization=org, user=organization_staff_user, status=prior_status)
    # Blacklisting a user removes their staff row, so the staff row is added after the entry.
    Blacklist.objects.create(organization=org, user=organization_staff_user, created_by=org.owner)
    OrganizationStaff.objects.create(organization=org, user=organization_staff_user)
    if prior_status is not None:
        OrganizationMember.objects.filter(organization=org, user=organization_staff_user).update(status=prior_status)

    _assert_refused_untouched(org, organization_staff_user, free_tier, prior_status)


@pytest.mark.django_db(transaction=True)
def test_concurrent_staff_pause_is_not_overwritten_by_free_completion(
    org: Organization, free_tier: MembershipTier, nonmember_user: RevelUser
) -> None:
    """A staff pause racing the free completion is seen, not overwritten (#1845).

    ``transaction=True``: the pause runs on a second real connection, and pytest-django's wrapping
    transaction would hide the row lock from it.
    """
    member = OrganizationMember.objects.create(organization=org, user=nonmember_user, status=Status.CANCELLED)
    started = threading.Event()
    done = threading.Event()
    errors: list[BaseException] = []

    def pause() -> None:
        try:
            started.wait(timeout=5)
            update_member(OrganizationMember.objects.get(pk=member.pk), status=Status.PAUSED)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)
        finally:
            done.set()
            connection.close()

    thread = threading.Thread(target=pause)

    def pause_is_blocked_on_a_lock() -> bool:
        with connection.cursor() as cursor:
            # The activity view is a per-transaction snapshot; clear it so each poll sees the other backend now.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND wait_event_type = 'Lock'"
            )
            return bool(cursor.fetchone()[0])

    def wrapper(*args: t.Any, **kwargs: t.Any) -> t.Any:
        if not started.is_set():
            started.set()
            # Release the write only once the pause has either committed (unlocked code: it is then overwritten)
            # or is blocked on this transaction's member-row lock (locked code). Elapsed time is not evidence.
            deadline = time.monotonic() + 10
            while not (done.is_set() or pause_is_blocked_on_a_lock()):
                assert time.monotonic() < deadline, "the pause neither committed nor waited on the row lock"
                time.sleep(0.05)
        return real_update_or_create(*args, **kwargs)

    thread.start()
    with mock.patch(
        "events.service.membership_manager.service.update_or_create_with_race_protection", side_effect=wrapper
    ):
        try:
            apply_for_membership(
                user=nonmember_user, organization=org, tier=free_tier, notes=None, questionnaire_submission_id=None
            )
        except MembershipApplicationIneligibleError:
            pass
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert not errors
    member.refresh_from_db()
    assert member.status == Status.PAUSED
