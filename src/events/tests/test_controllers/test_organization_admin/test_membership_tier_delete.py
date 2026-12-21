"""Tests for the membership-tier delete guard (#804).

Lives in its own module because ``test_members.py`` (tier CRUD) and
``test_subscriptions.py`` (plans/subscriptions) are both close to the
1000-line file limit.
"""

import re
import threading
import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import connection, transaction
from django.test import RequestFactory
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.admin.organization import MembershipTierAdmin
from events.exceptions import MembershipTierInUseError
from events.models import (
    Event,
    MembershipRecord,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    TicketTier,
)
from events.models.mixins import ResourceVisibility
from events.service import member_register_service, organization_service
from events.service.subscription import lifecycle as subscription_lifecycle
from events.service.subscription import plans as subscription_plans

pytestmark = pytest.mark.django_db


@pytest.fixture
def tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Probe Tier")


@pytest.fixture
def plan(tier: MembershipTier) -> MembershipSubscriptionPlan:
    return subscription_plans.create_plan(
        tier, name="Monthly", price=Decimal("10.00"), currency="EUR", period_unit="month"
    )


@pytest.fixture
def subscriber(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="tier_delete_subscriber", email="tier-delete-sub@example.com", password="pass"
    )


def _url(organization: Organization, tier: MembershipTier) -> str:
    return reverse("api:delete_membership_tier", kwargs={"slug": organization.slug, "tier_id": tier.id})


def test_delete_unreferenced_tier_returns_204(
    organization_owner_client: Client, organization: Organization, tier: MembershipTier
) -> None:
    """A tier nothing references deletes cleanly."""
    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    assert not MembershipTier.objects.filter(id=tier.id).exists()


def test_delete_tier_with_unsubscribed_plan_returns_204(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    plan: MembershipSubscriptionPlan,
) -> None:
    """Plans nobody subscribed to cascade away with the tier."""
    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    assert not MembershipTier.objects.filter(id=tier.id).exists()
    assert not MembershipSubscriptionPlan.objects.filter(id=plan.id).exists()


def test_delete_tier_with_subscribed_plan_returns_409(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    plan: MembershipSubscriptionPlan,
    subscriber: RevelUser,
) -> None:
    """A plan carrying a subscription PROTECTs the cascade — answer 409, not 500."""
    subscription_lifecycle.create_subscription(plan, subscriber)

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 409
    assert "subscriptions" in response.json()["detail"]
    assert MembershipTier.objects.filter(id=tier.id).exists()


def test_delete_tier_with_cancelled_subscription_returns_409(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    plan: MembershipSubscriptionPlan,
    subscriber: RevelUser,
) -> None:
    """Terminal subscriptions are still money history: they keep blocking the delete (#804 repro)."""
    subscription = subscription_lifecycle.create_subscription(plan, subscriber)
    subscription_lifecycle.cancel_subscription(subscription, immediate=True)
    plan.refresh_from_db()

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 409
    assert MembershipTier.objects.filter(id=tier.id).exists()


def test_delete_tier_with_membership_application_returns_409(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    subscriber: RevelUser,
) -> None:
    """Membership applications PROTECT their tier — answer 409, not 500."""
    OrganizationMembershipRequest.objects.create(organization=organization, user=subscriber, tier=tier)

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 409
    assert "applications" in response.json()["detail"]
    assert MembershipTier.objects.filter(id=tier.id).exists()


def _ticket_tier(event: Event, name: str, *restricted_to: MembershipTier, paused: bool = False) -> TicketTier:
    ticket_tier = TicketTier.objects.create(
        event=event, name=name, payment_method=TicketTier.PaymentMethod.FREE, sales_paused=paused
    )
    if restricted_to:
        ticket_tier.restricted_to_membership_tiers.set(restricted_to)
    return ticket_tier


def test_delete_pauses_ticket_tier_restricted_only_to_tier(
    organization_owner_client: Client, organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """A ticket tier restricted only to the deleted tier is paused, not widened (#1823)."""
    ticket_tier = _ticket_tier(event, "Members only", tier)
    before = ticket_tier.updated_at

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    ticket_tier.refresh_from_db()
    assert ticket_tier.sales_paused is True
    assert ticket_tier.restricted_to_membership_tiers.count() == 0
    assert ticket_tier.updated_at > before


def test_delete_keeps_ticket_tier_with_another_restricting_tier(
    organization_owner_client: Client, organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """A ticket tier that another membership tier still restricts is left as it is."""
    other = MembershipTier.objects.create(organization=organization, name="Other Tier")
    ticket_tier = _ticket_tier(event, "Two tiers", tier, other)

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    ticket_tier.refresh_from_db()
    assert ticket_tier.sales_paused is False
    assert list(ticket_tier.restricted_to_membership_tiers.all()) == [other]


def test_delete_leaves_unrestricted_ticket_tier_alone(
    organization_owner_client: Client, organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """An unrelated ticket tier without restrictions stays on sale."""
    ticket_tier = _ticket_tier(event, "Open")

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    ticket_tier.refresh_from_db()
    assert ticket_tier.sales_paused is False


def test_delete_service_returns_sole_restricted_tiers(
    organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """The service returns the ticket tiers restricted only to the tier, paused ones included."""
    other = MembershipTier.objects.create(organization=organization, name="Other Tier")
    sole = _ticket_tier(event, "Sole", tier)
    already_paused = _ticket_tier(event, "Paused", tier, paused=True)
    _ticket_tier(event, "Shared", tier, other)
    _ticket_tier(event, "Open")

    result = organization_service.delete_membership_tier(tier).paused_ticket_tiers

    assert {tt.pk for tt in result} == {sole.pk, already_paused.pk}
    assert all(tt.sales_paused for tt in result)


def test_delete_blocked_by_protected_row_does_not_pause_ticket_tier(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    event: Event,
    subscriber: RevelUser,
) -> None:
    """A 409 rolls the pause back."""
    ticket_tier = _ticket_tier(event, "Members only", tier)
    OrganizationMembershipRequest.objects.create(organization=organization, user=subscriber, tier=tier)

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 409
    ticket_tier.refresh_from_db()
    assert ticket_tier.sales_paused is False
    assert list(ticket_tier.restricted_to_membership_tiers.all()) == [tier]


def test_delete_lock_order_ticket_tier_before_membership_tier(
    organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """Lock order: ticket tiers, polls, members, records, the tier row; then NOWAIT members, records, plans (#1841)."""
    from polls.models import Poll
    from questionnaires.models import Questionnaire

    _ticket_tier(event, "Members only", tier)
    questionnaire = Questionnaire.objects.create(name="Poll Q")
    poll = Poll.objects.create(
        questionnaire=questionnaire, organization=organization, vote_visibility=ResourceVisibility.MEMBERS_ONLY
    )
    poll.vote_membership_tiers.set([tier])

    with CaptureQueriesContext(connection) as ctx:
        organization_service.delete_membership_tier(tier)

    locks = [q["sql"] for q in ctx.captured_queries if re.search(r"FOR (NO KEY )?UPDATE", q["sql"])]

    def lock_of(table: str) -> list[int]:
        # The main table is the first FROM: the lock queries filter by subqueries on other tables.
        return [i for i, sql in enumerate(locks) if (m := re.match(r'^SELECT .*? FROM "(\w+)"', sql)) and m[1] == table]

    ticket, polls_, tier_row = lock_of("events_tickettier"), lock_of("polls_poll"), lock_of("events_membershiptier")
    members, records = lock_of("events_organizationmember"), lock_of("events_membershiprecord")
    plans, tokens = lock_of("events_membershipsubscriptionplan"), lock_of("events_organizationtoken")
    # Ticket tiers: the restricted ones, then the ones that grant the tier (the cascade sets their FK to NULL), and
    # those again after the tier lock with the tokens: one committed in between cannot escape.
    assert len(ticket) == 3
    assert len(tokens) == 2
    assert len(polls_) == len(tier_row) == len(plans) == 1
    # Each pass locks the records twice: the ids of the tier's records, then the open records that it closes.
    assert len(members) == 2
    assert len(records) == 4
    assert ticket[0] < polls_[0] < ticket[1] < tokens[0] < members[0] < records[0] < records[1] < tier_row[0]
    assert tier_row[0] < ticket[2] < tokens[1] < members[1] < records[2] < records[3] < plans[0]
    assert all("FOR NO KEY UPDATE" in locks[i] for i in (*ticket, *polls_))
    for i in (*ticket, *polls_, *tokens, *members, *records, *plans):
        assert re.search(r"ORDER BY (1|\S+\.\"id\") ASC FOR", locks[i]), locks[i]
    # The cascade rows (granting ticket tiers, tokens) and everything from the tier row lock on never wait.
    for i in (ticket[1], ticket[2], *tokens, members[1], records[2], records[3], plans[0]):
        assert "NOWAIT" in locks[i], locks[i]
    for i in (ticket[0], polls_[0], members[0], records[0], records[1], tier_row[0]):
        assert "NOWAIT" not in locks[i], locks[i]


@pytest.mark.django_db(transaction=True)
def test_a_token_held_by_a_claim_gives_409_not_a_deadlock(organization: Organization, tier: MembershipTier) -> None:
    """A claim holds the tier's token and needs the tier row at commit; the delete must not wait for it (409).

    ``transaction=True``: another connection must hold a real row lock on the token while the delete runs.
    """
    import threading

    from django.db import transaction

    from events.exceptions import MembershipTierInUseError
    from events.models import OrganizationToken

    token = OrganizationToken.objects.create(organization=organization, membership_tier=tier, issuer=organization.owner)
    locked, release = threading.Event(), threading.Event()
    errors: list[BaseException] = []

    def hold_token() -> None:
        try:
            with transaction.atomic():
                OrganizationToken.objects.select_for_update().get(pk=token.pk)
                locked.set()
                release.wait(timeout=30)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)
        finally:
            locked.set()
            connection.close()

    thread = threading.Thread(target=hold_token, daemon=True)
    thread.start()
    try:
        assert locked.wait(timeout=20)
        with pytest.raises(MembershipTierInUseError):
            organization_service.delete_membership_tier(tier)
    finally:
        release.set()
        thread.join(timeout=30)

    assert errors == []
    assert MembershipTier.objects.filter(pk=tier.pk).exists()
    assert OrganizationToken.objects.filter(pk=token.pk).exists()


def test_delete_refuses_when_a_ticket_tier_is_linked_during_the_delete(
    organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """A link that commits between the first read and the tier lock is not locked: 409, retry (#1823)."""
    from events.exceptions import MembershipTierInUseError
    from events.service import member_register_service

    sole = _ticket_tier(event, "Members only", tier)
    original = member_register_service.reopen_for_tier_deletion
    late: list[TicketTier] = []

    def link_late(t_: MembershipTier, *, nowait: bool = False) -> int:
        if not late:  # The first register pass only: the link appears between the first read and the tier lock.
            late.append(_ticket_tier(event, "Linked late", t_))
        return original(t_, nowait=nowait)

    with (
        patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=link_late),
        pytest.raises(MembershipTierInUseError),
    ):
        organization_service.delete_membership_tier(tier)

    assert late  # The side effect ran: the link appeared after the first read.
    assert MembershipTier.objects.filter(pk=tier.pk).exists()
    # The refusal comes before the pause, and the whole delete rolled back: the existing tier is untouched.
    sole.refresh_from_db()
    assert sole.sales_paused is False
    assert list(sole.restricted_to_membership_tiers.all()) == [tier]


def test_delete_does_not_pause_a_ticket_tier_unlinked_during_the_delete(
    organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """A ticket tier moved to another membership tier after the first read keeps selling (#1823)."""
    from events.service import member_register_service

    other = MembershipTier.objects.create(organization=organization, name="Other Tier")
    moved = _ticket_tier(event, "Moved", tier)
    original = member_register_service.reopen_for_tier_deletion

    def move_link(t_: MembershipTier, *, nowait: bool = False) -> int:
        # An organizer edit that held the ticket tier before the delete's first read, and replaced the restriction,
        # commits while the delete waits for that row.
        moved.restricted_to_membership_tiers.set([other])
        return original(t_, nowait=nowait)

    with patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=move_link):
        paused = organization_service.delete_membership_tier(tier).paused_ticket_tiers

    assert paused == []
    moved.refresh_from_db()
    assert moved.sales_paused is False
    assert list(moved.restricted_to_membership_tiers.all()) == [other]


# --- A member that reaches the tier after the first register pass (#1841) ---


def _open_standard(organization: Organization, user: RevelUser) -> list[MembershipRecord]:
    return list(
        MembershipRecord.objects.open()
        .unmerged()
        .filter(organization=organization, user=user, kind=MembershipRecord.Kind.STANDARD)
    )


def test_a_member_moved_to_the_tier_after_the_first_pass_is_re_pointed(
    organization: Organization, tier: MembershipTier, revel_user_factory: t.Any
) -> None:
    """The second register pass, under the tier lock, catches a member that joined the tier after the first pass."""
    user = revel_user_factory()
    member = OrganizationMember.objects.create(organization=organization, user=user)
    original = member_register_service.reopen_for_tier_deletion
    calls: list[bool] = []

    def move_late(t_: MembershipTier, *, nowait: bool = False) -> int:
        count = original(t_, nowait=nowait)
        if not calls:  # first pass only: the member reaches the tier after the pass ran
            late = OrganizationMember.objects.get(pk=member.pk)
            late.tier = t_
            late.save()
        calls.append(nowait)
        return count

    with patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=move_late):
        organization_service.delete_membership_tier(tier)

    assert calls == [False, True]  # the second pass ran, with NOWAIT
    member.refresh_from_db()
    assert member.tier is None
    records = _open_standard(organization, user)
    assert len(records) == 1
    assert records[0].tier is None
    assert records[0].tier_name == ""
    assert not MembershipRecord.objects.open().filter(tier_name=tier.name).exists()


@pytest.mark.django_db(transaction=True)
def test_a_busy_member_row_after_the_tier_lock_gives_409(
    organization: Organization, tier: MembershipTier, revel_user_factory: t.Any
) -> None:
    """A second thread moves a member to the tier after the first pass and keeps that row locked: 409, no hang.

    ``transaction=True`` is required: the other thread has its own connection and must commit its member change and
    hold a real row lock, which the rollback-wrapped default test transaction (one connection) cannot do.
    """
    user = revel_user_factory()
    member = OrganizationMember.objects.create(organization=organization, user=user)
    original = member_register_service.reopen_for_tier_deletion
    first_pass_done = threading.Event()
    row_locked = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    calls: list[bool] = []

    def other_thread() -> None:
        try:
            assert first_pass_done.wait(timeout=20)
            late = OrganizationMember.objects.get(pk=member.pk)
            late.tier = tier
            late.save()  # commits: the member now sits at the tier
            with transaction.atomic():
                OrganizationMember.objects.select_for_update().get(pk=member.pk)
                row_locked.set()
                release.wait(timeout=30)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)
        finally:
            row_locked.set()  # never leave the main thread waiting
            connection.close()

    thread = threading.Thread(target=other_thread, daemon=True)

    def pause_after_first_pass(t_: MembershipTier, *, nowait: bool = False) -> int:
        first = not calls
        calls.append(nowait)  # recorded before the call: the second call raises
        count = original(t_, nowait=nowait)
        if first:
            first_pass_done.set()
            assert row_locked.wait(timeout=20), "other thread never locked the member row"
        return count

    thread.start()
    try:
        with (
            patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=pause_after_first_pass),
            pytest.raises(MembershipTierInUseError),
        ):
            organization_service.delete_membership_tier(tier)
    finally:
        release.set()
        thread.join(timeout=30)

    assert not thread.is_alive()
    assert errors == []
    assert calls == [False, True]
    assert MembershipTier.objects.filter(pk=tier.pk).exists()
    member.refresh_from_db()
    assert member.tier_id == tier.pk


def test_admin_bulk_delete_never_waits_for_a_lock_after_the_first_tier_row(
    superuser: RevelUser, organization: Organization, event: Event, revel_user_factory: t.Any
) -> None:
    """Each delete in the loop holds the earlier tier rows, so every lock after the first tier lock is NOWAIT."""
    from polls.models import Poll
    from questionnaires.models import Questionnaire

    tiers = [MembershipTier.objects.create(organization=organization, name=n) for n in ("Gold", "Silver")]
    users = []
    ticket_tiers = []
    polls = []
    for tier_ in tiers:
        user = revel_user_factory()
        users.append(user)
        OrganizationMember.objects.create(organization=organization, user=user, tier=tier_)
        ticket_tiers.append(_ticket_tier(event, f"{tier_.name} only", tier_))
        poll = Poll.objects.create(
            questionnaire=Questionnaire.objects.create(name=f"{tier_.name} poll"),
            organization=organization,
            vote_visibility=ResourceVisibility.MEMBERS_ONLY,
        )
        poll.vote_membership_tiers.set([tier_])
        polls.append(poll)
    names = [tier_.name for tier_ in tiers]
    request: t.Any = RequestFactory().post("/")
    request.user = superuser
    request.session = {}
    request._messages = FallbackStorage(request)
    model_admin = MembershipTierAdmin(MembershipTier, admin.site)
    selection = model_admin.get_queryset(request).filter(pk__in=[tier_.pk for tier_ in tiers]).order_by("pk")

    with CaptureQueriesContext(connection) as ctx:
        model_admin.delete_queryset(request, selection)

    assert not MembershipTier.objects.filter(pk__in=[tier_.pk for tier_ in tiers]).exists()
    assert not MembershipRecord.objects.open().filter(tier_name__in=names).exists()
    for user in users:
        assert len(_open_standard(organization, user)) == 1
        assert _open_standard(organization, user)[0].tier is None
    for ticket_tier in ticket_tiers:
        ticket_tier.refresh_from_db()
        assert ticket_tier.sales_paused is True
    for poll in polls:
        poll.refresh_from_db()
        assert poll.vote_visibility == ResourceVisibility.STAFF_ONLY
    sqls = [q["sql"] for q in ctx.captured_queries]
    first_tier_lock = next(
        i for i, sql in enumerate(sqls) if sql.startswith('SELECT "events_membershiptier"') and "FOR UPDATE" in sql
    )
    later_locks = [sql for sql in sqls[first_tier_lock:] if re.search(r"FOR (NO KEY )?UPDATE", sql)]
    assert len(later_locks) > 4
    assert all("NOWAIT" in sql for sql in later_locks), [s_ for s_ in later_locks if "NOWAIT" not in s_]


@pytest.mark.parametrize("nowait", [False, True])
def test_the_open_record_query_of_the_delete_locks_the_rows(
    organization: Organization, revel_user_factory: t.Any, nowait: bool
) -> None:
    """The records read to be closed are locked (NOWAIT in the bulk pass), so a concurrent end cannot be overwritten."""
    tier_ = MembershipTier.objects.create(organization=organization, name="Locked")
    OrganizationMember.objects.create(organization=organization, user=revel_user_factory(), tier=tier_)

    with CaptureQueriesContext(connection) as ctx:
        organization_service.delete_membership_tier(tier_, nowait=nowait)

    open_reads = [
        q["sql"]
        for q in ctx.captured_queries
        if q["sql"].startswith('SELECT "events_membershiprecord".')
        and "valid_until" in q["sql"]
        and "IS NULL" in q["sql"]
    ]
    assert open_reads
    # The open-record query is the one that selects the whole row, not an id list.
    row_reads = [sql for sql in open_reads if '"events_membershiprecord"."kind"' in sql.split(" FROM ")[0]]
    assert row_reads
    for sql in row_reads:
        assert "FOR UPDATE" in sql, sql
    # The second pass runs after the tier row lock and never waits; the first waits only when the caller allows it.
    assert "NOWAIT" in row_reads[-1], row_reads[-1]
    assert ("NOWAIT" in row_reads[0]) is nowait, row_reads[0]


@pytest.mark.parametrize("sqlstate", ["55P03", "40P01"])
def test_a_lock_conflict_or_a_broken_deadlock_gives_409(tier: MembershipTier, sqlstate: str) -> None:
    """A busy NOWAIT lock (55P03) and a deadlock Postgres broke (40P01) both give the 409 retry, not a 500."""
    from django.db import OperationalError

    from events.exceptions import MembershipTierInUseError
    from events.service import member_register_service

    class _Cause(Exception):
        pass

    cause = _Cause()
    cause.sqlstate = sqlstate  # type: ignore[attr-defined]

    def conflict(t_: MembershipTier, *, nowait: bool = False) -> int:
        raise OperationalError("conflict") from cause

    with (
        patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=conflict),
        pytest.raises(MembershipTierInUseError),
    ):
        organization_service.delete_membership_tier(tier)
    assert MembershipTier.objects.filter(pk=tier.pk).exists()


def test_a_tier_deleted_meanwhile_gives_409_not_a_silent_success(tier: MembershipTier) -> None:
    """The tier row lock finds no row: the run did not delete it, so it must not report a delete (#1840)."""
    from events.exceptions import MembershipTierInUseError
    from events.service import member_register_service

    original = member_register_service.reopen_for_tier_deletion

    def delete_meanwhile(t_: MembershipTier, *, nowait: bool = False) -> int:
        count = original(t_, nowait=nowait)
        MembershipTier.objects.filter(pk=t_.pk).delete()  # another delete commits first
        return count

    with (
        patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=delete_meanwhile),
        pytest.raises(MembershipTierInUseError),
    ):
        organization_service.delete_membership_tier(tier)
