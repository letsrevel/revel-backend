"""The recovery sweep links the blacklist entries that a lost verification link missed (#1622)."""

import typing as t
from unittest.mock import patch

import pytest
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Blacklist, Organization, OrganizationMember, OrganizationStaff
from events.tasks import recover_blacklist_links

pytestmark = pytest.mark.django_db

LINK = "events.tasks.blacklist.link_blacklist_entries_for_user"


@pytest.fixture
def owner(revel_user_factory: RevelUserFactory) -> RevelUser:
    return revel_user_factory(username="sweep_owner")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Sweep Org", slug="sweep-org", owner=owner)


@pytest.fixture
def other_org(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Other Sweep Org", slug="other-sweep-org", owner=owner)


def _account(factory: RevelUserFactory, name: str, **kwargs: t.Any) -> RevelUser:
    """A verified account. A queryset update verifies it without firing the verification receiver."""
    account = factory(username=name, email=f"{name}@sweep.test", **kwargs)
    RevelUser.objects.filter(pk=account.pk).update(email_verified=True)
    account.refresh_from_db()
    return account


def _entry(org: Organization, email: str, **kwargs: t.Any) -> Blacklist:
    return Blacklist.objects.create(organization=org, email=email, **kwargs)


class _RunawaySweep(BaseException):
    """Stops a sweep that does not end. It is not an Exception, so the sweep cannot catch it."""


class TestRecoverBlacklistLinks:
    def test_links_a_missed_account_and_applies_the_consequences(
        self, revel_user_factory: RevelUserFactory, org: Organization
    ) -> None:
        account = _account(revel_user_factory, "missed")
        entry = _entry(org, "MISSED@Sweep.Test")  # mixed case on one side
        staff = OrganizationStaff.objects.create(organization=org, user=account)
        OrganizationMember.objects.create(organization=org, user=account)

        result = recover_blacklist_links()

        assert result == {"candidates": 1, "linked": 1, "failed": 0}
        entry.refresh_from_db()
        assert entry.user_id == account.pk
        assert not OrganizationStaff.objects.filter(pk=staff.pk).exists()
        member = OrganizationMember.objects.get(organization=org, user=account)
        assert member.status == OrganizationMember.MembershipStatus.BANNED

    def test_is_idempotent(self, revel_user_factory: RevelUserFactory, org: Organization) -> None:
        account = _account(revel_user_factory, "twice")
        entry = _entry(org, account.email)

        assert recover_blacklist_links()["linked"] == 1
        assert recover_blacklist_links() == {"candidates": 0, "linked": 0, "failed": 0}

        entry.refresh_from_db()
        assert entry.user_id == account.pk
        assert Blacklist.objects.filter(user=account).count() == 1

    def test_skips_an_account_with_a_linked_entry_in_that_org(
        self, revel_user_factory: RevelUserFactory, org: Organization
    ) -> None:
        account = _account(revel_user_factory, "linked")
        _entry(org, "elsewhere@sweep.test", user=account)  # already linked here
        unlinked = _entry(org, account.email)

        assert recover_blacklist_links()["candidates"] == 0
        unlinked.refresh_from_db()
        assert unlinked.user_id is None

    def test_links_in_an_org_where_it_has_no_linked_entry_even_if_linked_in_another(
        self, revel_user_factory: RevelUserFactory, org: Organization, other_org: Organization
    ) -> None:
        account = _account(revel_user_factory, "partial")
        _entry(org, "x@sweep.test", user=account)
        missed = _entry(other_org, account.email)

        assert recover_blacklist_links()["linked"] == 1
        missed.refresh_from_db()
        assert missed.user_id == account.pk

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"email_verified": False},
            {"guest": True},
            {"is_active": False},
            {"erased_at": timezone.now()},
            {"deletion_requested_at": timezone.now()},
        ],
        ids=["unverified", "guest", "inactive", "erased", "deletion_requested"],
    )
    def test_skips_an_account_that_does_not_qualify(
        self, revel_user_factory: RevelUserFactory, org: Organization, kwargs: dict[str, t.Any]
    ) -> None:
        account = _account(revel_user_factory, "ineligible")
        RevelUser.objects.filter(pk=account.pk).update(**kwargs)  # no verification receiver fires
        entry = _entry(org, account.email)

        assert recover_blacklist_links() == {"candidates": 0, "linked": 0, "failed": 0}
        entry.refresh_from_db()
        assert entry.user_id is None

    def test_skips_an_entry_with_no_matching_email(
        self, revel_user_factory: RevelUserFactory, org: Organization, other_org: Organization
    ) -> None:
        _account(revel_user_factory, "bystander")
        entry = _entry(other_org, "someone-else@sweep.test")

        assert recover_blacklist_links()["candidates"] == 0
        entry.refresh_from_db()
        assert entry.user_id is None

    def test_one_failing_account_does_not_stop_the_others(
        self, revel_user_factory: RevelUserFactory, org: Organization
    ) -> None:
        accounts = [_account(revel_user_factory, f"acct{i}") for i in range(3)]
        for account in accounts:
            _entry(org, account.email)
        bad = min(accounts, key=lambda a: str(a.pk))

        from events.service.blacklist_service import link_blacklist_entries_for_user as real

        def flaky(user: RevelUser, **kwargs: t.Any) -> int:
            if user.pk == bad.pk:
                raise RuntimeError("boom")
            return real(user, **kwargs)

        with patch(LINK, side_effect=flaky):
            result = recover_blacklist_links()

        assert result == {"candidates": 3, "linked": 2, "failed": 1}
        assert Blacklist.objects.filter(user__isnull=False).count() == 2
        assert Blacklist.objects.get(email=bad.email).user_id is None

    def test_chunking_processes_every_candidate(self, revel_user_factory: RevelUserFactory, org: Organization) -> None:
        for i in range(3):
            account = _account(revel_user_factory, f"chunk{i}")
            _entry(org, account.email)

        with patch("events.tasks.blacklist.RECOVERY_CHUNK_SIZE", 1):
            result = recover_blacklist_links()

        assert result == {"candidates": 3, "linked": 3, "failed": 0}
        assert Blacklist.objects.filter(user__isnull=True).count() == 0

    def test_a_failed_account_is_attempted_once_across_chunks(
        self, revel_user_factory: RevelUserFactory, org: Organization
    ) -> None:
        """A failed account stays a candidate. A broken keyset would read it again and again.

        The chunk size is 2, not 1: with one account in a chunk, ``ids[0]`` and ``ids[-1]`` are the same id.
        """
        accounts = [_account(revel_user_factory, f"keyset{i}") for i in range(3)]
        for account in accounts:
            _entry(org, account.email)
        bad = sorted(accounts, key=lambda a: str(a.pk))[1]  # the middle one, so a chunk follows it

        from events.tasks.blacklist import link_after_verification as real

        calls: dict[str, int] = {}

        def wrapper(user_id: str, **kwargs: t.Any) -> t.Any:
            calls[str(user_id)] = calls.get(str(user_id), 0) + 1
            if sum(calls.values()) > 10:
                raise _RunawaySweep  # a BaseException: the sweep's `except Exception` must not swallow it
            if str(user_id) == str(bad.pk):
                raise RuntimeError("boom")
            return real(user_id, **kwargs)

        with (
            patch("events.tasks.blacklist.RECOVERY_CHUNK_SIZE", 2),
            patch("events.tasks.blacklist.link_after_verification", side_effect=wrapper),
        ):
            result = recover_blacklist_links()

        assert result == {"candidates": 3, "linked": 2, "failed": 1}
        assert calls == {str(a.pk): 1 for a in accounts}


def test_the_beat_row_runs_the_registered_task_every_15_minutes() -> None:
    row = PeriodicTask.objects.get(name="Recover blacklist links")

    assert row.task == recover_blacklist_links.name == "events.recover_blacklist_links"
    assert row.enabled
    assert (row.interval.every, row.interval.period) == (15, "minutes")
