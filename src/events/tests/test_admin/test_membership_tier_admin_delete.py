"""The Django admin names the ticket tiers that a membership tier delete pauses (#1823)."""

import typing as t

import pytest
from django.contrib import admin
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from accounts.models import RevelUser
from events.admin.organization import MembershipTierAdmin
from events.models import Event, MembershipTier, Organization, TicketTier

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
    superuser: RevelUser, organization: Organization, event: Event
) -> None:
    """One transaction runs all deletes: no ticket tier lock may follow a held membership tier row (#1823)."""
    gold = MembershipTier.objects.create(organization=organization, name="Gold")
    silver = MembershipTier.objects.create(organization=organization, name="Silver")
    gold_tt = _ticket_tier(event, "Gold only", gold)
    silver_tt = _ticket_tier(event, "Silver only", silver)
    model_admin = MembershipTierAdmin(MembershipTier, admin.site)

    request = _request(superuser)
    selection = model_admin.get_queryset(request).filter(pk__in=[gold.pk, silver.pk]).order_by("pk")

    with CaptureQueriesContext(connection) as ctx:
        model_admin.delete_queryset(request, selection)

    sqls = [q["sql"] for q in ctx.captured_queries]
    # The tier row lock of a delete: its main table is the tier table (other locks only use it in a subquery).
    tier_row_locks = [
        i
        for i, sql in enumerate(sqls)
        if sql.startswith('SELECT "events_membershiptier"') and sql.endswith("FOR UPDATE")
    ]
    first_bulk_lock = next(
        i for i, sql in enumerate(sqls) if "FOR NO KEY UPDATE" in sql and 'FROM "events_tickettier"' in sql
    )
    assert tier_row_locks
    assert first_bulk_lock < tier_row_locks[0]
    # The first ticket tier lock is the bulk one: it selects through the restriction table, for the whole selection.
    # A per-tier lock (pk list of one tier's links) would come first without the bulk lock.
    assert '"events_tickettier_restricted_to_membership_tiers"' in sqls[first_bulk_lock]
    # The member and record rows of the whole selection are also locked before the first tier row.
    for table in ('"events_organizationmember"', '"events_membershiprecord"'):
        assert any(table in sql and "FOR UPDATE" in sql for sql in sqls[first_bulk_lock : tier_row_locks[0]]), table
    gold_tt.refresh_from_db()
    silver_tt.refresh_from_db()
    assert gold_tt.sales_paused and silver_tt.sales_paused
