"""A poll limited only to a deleted membership tier becomes staff-only, not open to every member (#1838)."""

import typing as t
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

from accounts.models import RevelUser
from events.admin.organization import MembershipTierAdmin
from events.exceptions import MembershipTierInUseError
from events.models import MembershipTier, Organization, OrganizationMember
from events.models.mixins import ResourceVisibility
from events.service import member_register_service, organization_service
from polls.models import Poll
from polls.service import eligibility
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db

MEMBERS = ResourceVisibility.MEMBERS_ONLY


def _tier(organization: Organization, name: str) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name=name)


def _poll(
    organization: Organization,
    name: str,
    *,
    vote: tuple[str, list[MembershipTier]] = (ResourceVisibility.PUBLIC, []),
    result: tuple[str, list[MembershipTier]] = (ResourceVisibility.PUBLIC, []),
    status: str = Poll.PollStatus.OPEN,
) -> Poll:
    poll = Poll.objects.create(
        organization=organization,
        questionnaire=Questionnaire.objects.create(name=name),
        vote_visibility=vote[0],
        result_visibility=result[0],
        status=status,
    )
    poll.vote_membership_tiers.set(vote[1])
    poll.result_membership_tiers.set(result[1])
    return poll


def _member(organization: Organization, user: RevelUser, tier: MembershipTier | None = None) -> OrganizationMember:
    return OrganizationMember.objects.create(organization=organization, user=user, tier=tier)


def _request(superuser: RevelUser) -> t.Any:
    request: t.Any = RequestFactory().post("/")
    request.user = superuser
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def test_vote_side_limited_only_to_the_tier_becomes_staff_only(
    organization: Organization, revel_user_factory: t.Any
) -> None:
    tier = _tier(organization, "Gold")
    holder = revel_user_factory()
    plain = revel_user_factory()
    _member(organization, holder, tier)
    _member(organization, plain)
    poll = _poll(organization, "Gold poll", vote=(MEMBERS, [tier]))
    assert eligibility.can_vote(holder, poll) is True
    assert eligibility.can_vote(plain, poll) is False

    organization_service.delete_membership_tier(tier)

    poll.refresh_from_db()
    assert poll.vote_visibility == ResourceVisibility.STAFF_ONLY
    assert poll.result_visibility == ResourceVisibility.PUBLIC  # not limited to the tier: untouched
    for user in (holder, plain):  # the former holder lost the tier too
        assert eligibility.can_vote(user, poll) is False
    assert eligibility.can_vote(organization.owner, poll) is True


def test_vote_side_is_closed_to_a_member_of_another_tier(organization: Organization, revel_user_factory: t.Any) -> None:
    tier = _tier(organization, "Gold")
    other = _tier(organization, "Silver")
    silver_member = revel_user_factory()
    _member(organization, silver_member, other)
    poll = _poll(organization, "Gold poll", vote=(MEMBERS, [tier]))

    organization_service.delete_membership_tier(tier)

    poll.refresh_from_db()
    assert eligibility.can_vote(silver_member, poll) is False


def test_result_side_limited_only_to_the_tier_becomes_staff_only(
    organization: Organization, revel_user_factory: t.Any
) -> None:
    tier = _tier(organization, "Gold")
    plain = revel_user_factory()
    _member(organization, plain)
    poll = _poll(organization, "Results poll", result=(MEMBERS, [tier]))

    organization_service.delete_membership_tier(tier)

    poll.refresh_from_db()
    assert poll.result_visibility == ResourceVisibility.STAFF_ONLY
    assert poll.vote_visibility == ResourceVisibility.PUBLIC
    assert eligibility.can_see_results(plain, poll) is False
    assert eligibility.can_see_results(organization.owner, poll) is True


def test_both_sides_and_a_closed_poll_are_narrowed(organization: Organization) -> None:
    tier = _tier(organization, "Gold")
    poll = _poll(
        organization, "Closed poll", vote=(MEMBERS, [tier]), result=(MEMBERS, [tier]), status=Poll.PollStatus.CLOSED
    )

    organization_service.delete_membership_tier(tier)

    poll.refresh_from_db()
    assert poll.vote_visibility == ResourceVisibility.STAFF_ONLY
    assert poll.result_visibility == ResourceVisibility.STAFF_ONLY
    assert poll.status == Poll.PollStatus.CLOSED


def test_a_side_with_another_tier_is_untouched(organization: Organization) -> None:
    tier = _tier(organization, "Gold")
    other = _tier(organization, "Silver")
    poll = _poll(organization, "Shared poll", vote=(MEMBERS, [tier, other]), result=(MEMBERS, [tier, other]))

    result = organization_service.delete_membership_tier(tier)

    poll.refresh_from_db()
    assert poll.vote_visibility == MEMBERS
    assert poll.result_visibility == MEMBERS
    assert list(poll.vote_membership_tiers.all()) == [other]
    assert list(poll.result_membership_tiers.all()) == [other]
    assert result.narrowed == []


def test_a_tier_set_without_members_only_visibility_is_untouched(organization: Organization) -> None:
    tier = _tier(organization, "Gold")
    poll = _poll(
        organization,
        "Public poll",
        vote=(ResourceVisibility.PUBLIC, [tier]),
        result=(ResourceVisibility.PUBLIC, [tier]),
    )

    result = organization_service.delete_membership_tier(tier)

    poll.refresh_from_db()
    assert poll.vote_visibility == ResourceVisibility.PUBLIC
    assert poll.result_visibility == ResourceVisibility.PUBLIC
    assert result.narrowed == []


def test_result_names_exactly_the_narrowed_polls(organization: Organization) -> None:
    tier = _tier(organization, "Gold")
    other = _tier(organization, "Silver")
    _poll(organization, "A voting", vote=(MEMBERS, [tier]))
    _poll(organization, "B results", result=(MEMBERS, [tier]))
    _poll(organization, "C both", vote=(MEMBERS, [tier]), result=(MEMBERS, [tier]))
    _poll(organization, "D shared", vote=(MEMBERS, [tier, other]))
    _poll(organization, "E unrelated", vote=(MEMBERS, [other]))

    result = organization_service.delete_membership_tier(tier)

    assert [(row.kind, row.name, row.detail) for row in result.narrowed] == [
        ("poll", "A voting", "voting"),
        ("poll", "B results", "results"),
        ("poll", "C both", "voting, results"),
    ]


def test_a_poll_linked_after_the_poll_lock_gives_409_and_changes_nothing(organization: Organization) -> None:
    tier = _tier(organization, "Gold")
    first = _poll(organization, "First", vote=(MEMBERS, [tier]))
    late = _poll(organization, "Late", vote=(MEMBERS, []))
    original = member_register_service.reopen_for_tier_deletion
    calls: list[int] = []

    def link_late(t_: MembershipTier, *, nowait: bool = False) -> int:
        if not calls:  # first pass only: after the poll lock, before the tier lock
            late.vote_membership_tiers.set([t_])
        calls.append(1)
        return original(t_, nowait=nowait)

    with (
        patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=link_late),
        pytest.raises(MembershipTierInUseError),
    ):
        organization_service.delete_membership_tier(tier)

    assert calls
    assert MembershipTier.objects.filter(pk=tier.pk).exists()
    for poll in (first, late):
        poll.refresh_from_db()
        assert poll.vote_visibility == MEMBERS
    assert list(first.vote_membership_tiers.all()) == [tier]
    # The test links the late poll inside the delete's savepoint, so the 409 rolls that link back too.
    assert list(late.vote_membership_tiers.all()) == []


def test_admin_delete_warns_with_the_narrowed_poll(superuser: RevelUser, organization: Organization) -> None:
    tier = _tier(organization, "Gold")
    _poll(organization, "Gold poll", vote=(MEMBERS, [tier]))
    request = _request(superuser)

    MembershipTierAdmin(MembershipTier, admin.site).delete_model(request, tier)

    warnings = [str(m) for m in get_messages(request)]
    assert len(warnings) == 1
    assert "Gold poll (voting)" in warnings[0]
    assert "staff-only" in warnings[0]
    assert not MembershipTier.objects.filter(pk=tier.pk).exists()


def test_admin_bulk_delete_narrows_the_poll_of_each_tier(superuser: RevelUser, organization: Organization) -> None:
    gold = _tier(organization, "Gold")
    silver = _tier(organization, "Silver")
    gold_poll = _poll(organization, "Gold poll", vote=(MEMBERS, [gold]))
    silver_poll = _poll(organization, "Silver poll", result=(MEMBERS, [silver]))
    request = _request(superuser)
    model_admin = MembershipTierAdmin(MembershipTier, admin.site)
    selection = model_admin.get_queryset(request).filter(pk__in=[gold.pk, silver.pk]).order_by("pk")

    model_admin.delete_queryset(request, selection)

    gold_poll.refresh_from_db()
    silver_poll.refresh_from_db()
    assert gold_poll.vote_visibility == ResourceVisibility.STAFF_ONLY
    assert silver_poll.result_visibility == ResourceVisibility.STAFF_ONLY
    assert not MembershipTier.objects.filter(pk__in=[gold.pk, silver.pk]).exists()
    assert len(list(get_messages(request))) == 2


def test_duplicating_a_stale_template_after_a_tier_delete_does_not_open_the_copy(organization: Organization) -> None:
    """``duplicate_poll`` reads the template again under its lock (#1838, review finding).

    The caller loaded the template before the tier delete committed; its tier sets are read later. Before the fix the
    copy took MEMBERS_ONLY from the stale row and the emptied set from the later read: open to every member.
    """
    from polls.service import poll_service

    tier = _tier(organization, "Gold")
    template = _poll(organization, "Template", vote=(MEMBERS, [tier]))
    stale = Poll.objects.get(pk=template.pk)  # loaded before the delete, no prefetch

    organization_service.delete_membership_tier(tier)
    copy = poll_service.duplicate_poll(stale, "Copy")

    assert copy.vote_visibility == ResourceVisibility.STAFF_ONLY
    assert list(copy.vote_membership_tiers.all()) == []


def _duplicate_locks(poll: Poll) -> list[str]:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from polls.service import poll_service

    with CaptureQueriesContext(connection) as ctx:
        poll_service.duplicate_poll(poll, "Copy")
    return [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]


def test_duplicating_an_event_poll_locks_the_event_before_the_poll(organization: Organization, event: t.Any) -> None:
    """An event delete locks the event before its polls: the copy takes the same order."""
    poll = _poll(organization, "Event poll")
    poll.event = event
    poll.save(update_fields=["event"])

    locks = _duplicate_locks(poll)

    event_lock = next(i for i, sql in enumerate(locks) if 'FROM "events_event"' in sql)
    poll_lock = next(i for i, sql in enumerate(locks) if 'FROM "polls_poll"' in sql)
    assert event_lock < poll_lock


def test_duplicating_an_organization_poll_takes_no_event_lock(organization: Organization) -> None:
    locks = _duplicate_locks(_poll(organization, "Org poll"))

    assert any('FROM "polls_poll"' in sql for sql in locks)
    assert not any('FROM "events_event"' in sql for sql in locks)
