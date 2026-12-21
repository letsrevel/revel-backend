"""The Django admin names the ticket tiers that a membership tier delete pauses (#1823)."""

import html
import re
import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import connection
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
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    TicketTier,
)
from events.service.organization_service import membership_tier_delete
from events.service.organization_service.membership_tier_delete import (
    TIER_HAS_APPLICATIONS_MESSAGE,
    TIER_HAS_SUBSCRIPTIONS_MESSAGE,
    refused_membership_tiers,
)

pytestmark = pytest.mark.django_db


def _request(superuser: RevelUser) -> t.Any:
    request: t.Any = RequestFactory().post("/")
    request.user = superuser
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def _ticket_tier(event: Event, name: str, *restricted_to: MembershipTier) -> TicketTier:
    ticket_tier = TicketTier.objects.create(event=event, name=name, payment_method=TicketTier.PaymentMethod.FREE)
    ticket_tier.restricted_to_membership_tiers.set(restricted_to)
    return ticket_tier


def test_admin_delete_names_the_paused_ticket_tiers(
    superuser: RevelUser, organization: Organization, event: Event
) -> None:
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    other = MembershipTier.objects.create(organization=organization, name="Silver")
    paused = _ticket_tier(event, "Gold only", tier)
    kept = _ticket_tier(event, "Gold or Silver", tier, other)
    request = _request(superuser)

    MembershipTierAdmin(MembershipTier, admin.site).delete_model(request, tier)

    warnings = [str(m) for m in get_messages(request)]
    assert len(warnings) == 1
    assert f"{event.name}: {paused.name}" in warnings[0]
    assert kept.name not in warnings[0]
    paused.refresh_from_db()
    assert paused.sales_paused is True
    assert not MembershipTier.objects.filter(pk=tier.pk).exists()


def test_admin_delete_without_sole_restricted_tiers_sends_no_warning(
    superuser: RevelUser, organization: Organization, event: Event
) -> None:
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    other = MembershipTier.objects.create(organization=organization, name="Silver")
    _ticket_tier(event, "Gold or Silver", tier, other)
    request = _request(superuser)

    MembershipTierAdmin(MembershipTier, admin.site).delete_model(request, tier)

    assert list(get_messages(request)) == []
    assert not MembershipTier.objects.filter(pk=tier.pk).exists()


def test_admin_bulk_delete_locks_every_linked_ticket_tier_before_the_first_tier_row(
    superuser: RevelUser, organization: Organization, event: Event, revel_user_factory: t.Any
) -> None:
    """One transaction runs all deletes: no ticket tier lock may follow a held membership tier row (#1823)."""
    gold = MembershipTier.objects.create(organization=organization, name="Gold")
    silver = MembershipTier.objects.create(organization=organization, name="Silver")
    gold_tt = _ticket_tier(event, "Gold only", gold)
    silver_tt = _ticket_tier(event, "Silver only", silver)
    for tier in (gold, silver):
        # An ACTIVE member gets an open register record through the mirror signal.
        OrganizationMember.objects.create(organization=organization, user=revel_user_factory(), tier=tier)
    assert MembershipRecord.objects.filter(tier__in=[gold, silver]).count() == 2
    model_admin = MembershipTierAdmin(MembershipTier, admin.site)

    request = _request(superuser)
    selection = model_admin.get_queryset(request).filter(pk__in=[gold.pk, silver.pk]).order_by("pk")

    with CaptureQueriesContext(connection) as ctx:
        model_admin.delete_queryset(request, selection)

    sqls = [q["sql"] for q in ctx.captured_queries]
    # The tier row lock of a delete: its main table is the tier table (other locks only use it in a subquery).
    tier_row_locks = [
        i for i, sql in enumerate(sqls) if sql.startswith('SELECT "events_membershiptier"') and "FOR UPDATE" in sql
    ]
    first_bulk_lock = next(
        i for i, sql in enumerate(sqls) if "FOR NO KEY UPDATE" in sql and 'FROM "events_tickettier"' in sql
    )
    assert tier_row_locks
    assert first_bulk_lock < tier_row_locks[0]
    # The first ticket tier lock is the bulk one: it selects through the restriction table, for the whole selection.
    # A per-tier lock (pk list of one tier's links) would come first without the bulk lock.
    assert '"events_tickettier_restricted_to_membership_tiers"' in sqls[first_bulk_lock]
    assert re.search(r'\) ORDER BY (1|"events_tickettier"\."id") ASC FOR NO KEY UPDATE', sqls[first_bulk_lock])
    # The member and record rows of the whole selection are also locked before the first tier row. The first lock of
    # each is the bulk one (a subquery over the selection), not the per-tier one (one tier id).
    for table in ('"events_organizationmember"', '"events_membershiprecord"'):
        first = next(i for i, sql in enumerate(sqls) if f"FROM {table}" in sql and "FOR UPDATE" in sql)
        assert first < tier_row_locks[0], table
        assert "IN (SELECT" in sqls[first], table
        assert re.search(r'\) ORDER BY (1|"\w+"\."id") ASC FOR UPDATE', sqls[first]), table
    gold_tt.refresh_from_db()
    silver_tt.refresh_from_db()
    assert gold_tt.sales_paused and silver_tt.sales_paused


# --- The delete page and the bulk action refuse a tier that the service refuses (#1840) ---


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


def _plan(tier: MembershipTier, name: str = "Monthly") -> MembershipSubscriptionPlan:
    return MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name=name,
        price=Decimal("10.00"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        period_count=1,
    )


def _application(
    organization: Organization,
    user: RevelUser,
    tier: MembershipTier | None = None,
    plan: MembershipSubscriptionPlan | None = None,
) -> OrganizationMembershipRequest:
    return OrganizationMembershipRequest.objects.create(organization=organization, user=user, tier=tier, plan=plan)


def _subscription(
    organization: Organization,
    user: RevelUser,
    plan: MembershipSubscriptionPlan,
    pending_plan: MembershipSubscriptionPlan | None = None,
) -> MembershipSubscription:
    return MembershipSubscription.objects.create(
        user=user, organization=organization, plan=plan, pending_plan=pending_plan
    )


def _bulk_delete(client: Client, *tiers: MembershipTier) -> t.Any:
    return client.post(
        reverse("admin:events_membershiptier_changelist"),
        {"action": "delete_selected", "_selected_action": [str(tier.pk) for tier in tiers], "post": "yes"},
        follow=True,
    )


def _deletion_logs() -> int:
    return LogEntry.objects.filter(action_flag=DELETION).count()


def _messages(response: t.Any) -> list[str]:
    return [str(m) for m in response.context["messages"]]


def test_bulk_delete_with_a_tier_that_has_applications_refuses_the_whole_selection(
    admin_client: Client, organization: Organization, member_user: RevelUser
) -> None:
    free = MembershipTier.objects.create(organization=organization, name="Free")
    applied = MembershipTier.objects.create(organization=organization, name="Applied")
    _application(organization, member_user, tier=applied)

    response = _bulk_delete(admin_client, free, applied)

    page = html.unescape(response.content.decode())
    assert str(TIER_HAS_APPLICATIONS_MESSAGE) in page
    assert str(applied) in page
    assert MembershipTier.objects.filter(pk__in=[free.pk, applied.pk]).count() == 2
    assert _deletion_logs() == 0
    assert not any("Successfully deleted" in m for m in _messages(response))


def test_bulk_delete_with_a_tier_that_has_subscriptions_refuses_the_whole_selection(
    admin_client: Client, organization: Organization, member_user: RevelUser
) -> None:
    free = MembershipTier.objects.create(organization=organization, name="Free")
    paid = MembershipTier.objects.create(organization=organization, name="Paid")
    _subscription(organization, member_user, _plan(paid))

    response = _bulk_delete(admin_client, free, paid)

    page = html.unescape(response.content.decode())
    assert str(TIER_HAS_SUBSCRIPTIONS_MESSAGE) in page
    assert str(paid) in page
    assert MembershipTier.objects.filter(pk__in=[free.pk, paid.pk]).count() == 2
    assert _deletion_logs() == 0
    assert not any("Successfully deleted" in m for m in _messages(response))


def test_bulk_delete_of_deletable_tiers_deletes_logs_and_reports_them(
    admin_client: Client, organization: Organization
) -> None:
    first = MembershipTier.objects.create(organization=organization, name="First")
    second = MembershipTier.objects.create(organization=organization, name="Second")

    response = _bulk_delete(admin_client, first, second)

    assert not MembershipTier.objects.filter(pk__in=[first.pk, second.pk]).exists()
    assert _deletion_logs() == 2
    assert any("Successfully deleted 2" in m for m in _messages(response))


def test_delete_view_lists_a_refused_tier_as_protected(
    admin_client: Client, organization: Organization, member_user: RevelUser
) -> None:
    applied = MembershipTier.objects.create(organization=organization, name="Applied")
    _application(organization, member_user, tier=applied)

    response = admin_client.post(reverse("admin:events_membershiptier_delete", args=[applied.pk]), {"post": "yes"})

    assert response.status_code == 200
    assert str(TIER_HAS_APPLICATIONS_MESSAGE) in html.unescape(response.content.decode())
    assert MembershipTier.objects.filter(pk=applied.pk).exists()
    assert _deletion_logs() == 0


def test_refused_membership_tiers_names_each_refusal(
    organization: Organization, member_user: RevelUser, revel_user_factory: t.Any
) -> None:
    clean = MembershipTier.objects.create(organization=organization, name="Clean")
    applied = MembershipTier.objects.create(organization=organization, name="Applied")
    plan_applied = MembershipTier.objects.create(organization=organization, name="Plan applied")
    subscribed = MembershipTier.objects.create(organization=organization, name="Subscribed")
    pending = MembershipTier.objects.create(organization=organization, name="Pending")
    both = MembershipTier.objects.create(organization=organization, name="Both")
    _application(organization, member_user, tier=applied)
    _application(organization, member_user, plan=_plan(plan_applied))
    _subscription(organization, revel_user_factory(), _plan(subscribed))
    _subscription(organization, revel_user_factory(), _plan(clean, "Other"), pending_plan=_plan(pending))
    _application(organization, member_user, tier=both)
    _subscription(organization, revel_user_factory(), _plan(both))

    tiers = list(MembershipTier.objects.filter(organization=organization))
    with CaptureQueriesContext(connection) as ctx:
        refused = refused_membership_tiers(tiers)

    assert len(ctx.captured_queries) == 2
    applications, subscriptions = str(TIER_HAS_APPLICATIONS_MESSAGE), str(TIER_HAS_SUBSCRIPTIONS_MESSAGE)
    # The pending plan sits on the "clean" tier's subscription: that tier is refused too (its plan is subscribed).
    assert {tier.name: message for tier, message in refused.items()} == {
        "Applied": applications,
        "Plan applied": applications,
        "Subscribed": subscriptions,
        "Pending": subscriptions,
        "Clean": subscriptions,
        "Both": applications,
    }
    assert refused_membership_tiers(MembershipTier.objects.none()) == {}


def test_bulk_delete_logs_and_counts_only_the_tiers_the_service_deleted(
    admin_client: Client, organization: Organization
) -> None:
    """A tier refused after the protected check (a race) gets no log entry and is not counted as deleted (#1840)."""
    kept = MembershipTier.objects.create(organization=organization, name="Busy")
    gone = MembershipTier.objects.create(organization=organization, name="Gone")
    original = membership_tier_delete.delete_membership_tier

    def refuse_busy(tier: MembershipTier, **kwargs: t.Any) -> t.Any:
        if tier.pk == kept.pk:
            raise MembershipTierInUseError("busy")
        return original(tier, **kwargs)

    with patch.object(membership_tier_delete, "delete_membership_tier", side_effect=refuse_busy):
        response = _bulk_delete(admin_client, kept, gone)

    assert MembershipTier.objects.filter(pk=kept.pk).exists()
    assert not MembershipTier.objects.filter(pk=gone.pk).exists()
    logs = LogEntry.objects.filter(action_flag=DELETION)
    assert [log.object_id for log in logs] == [str(gone.pk)]
    messages_ = _messages(response)
    assert any("busy" in m for m in messages_)
    assert any("Successfully deleted 1 " in m for m in messages_)
    assert not any("Successfully deleted 2" in m for m in messages_)


def test_delete_view_does_not_log_or_report_a_tier_the_service_refuses(
    admin_client: Client, organization: Organization
) -> None:
    """A refusal that appears after the delete page (e.g. a subscription made meanwhile): no log, no success (#1840)."""
    from unittest.mock import patch

    from events.exceptions import MembershipTierInUseError
    from events.service.organization_service import membership_tier_delete

    tier = MembershipTier.objects.create(organization=organization, name="Raced")
    with patch.object(
        membership_tier_delete, "delete_membership_tier", side_effect=MembershipTierInUseError("refused meanwhile")
    ):
        response = admin_client.post(
            reverse("admin:events_membershiptier_delete", args=[tier.pk]), {"post": "yes"}, follow=True
        )

    assert MembershipTier.objects.filter(pk=tier.pk).exists()
    assert _deletion_logs() == 0
    messages_ = _messages(response)
    assert any("refused meanwhile" in m for m in messages_)
    assert not any("deleted successfully" in m for m in messages_)


def test_delete_view_logs_a_deleted_tier(admin_client: Client, organization: Organization) -> None:
    tier = MembershipTier.objects.create(organization=organization, name="Plain")

    admin_client.post(reverse("admin:events_membershiptier_delete", args=[tier.pk]), {"post": "yes"})

    assert not MembershipTier.objects.filter(pk=tier.pk).exists()
    assert _deletion_logs() == 1
