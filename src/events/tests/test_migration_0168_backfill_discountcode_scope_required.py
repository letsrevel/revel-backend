"""Data migration 0168 marks every scoped discount code as ``scope_required`` (#1812)."""

import typing as t
from decimal import Decimal

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

BEFORE = [("events", "0167_discountcode_scope_required")]
AFTER = [("events", "0168_backfill_discountcode_scope_required")]


def _migrate(targets: list[tuple[str, str]]) -> t.Any:
    MigrationExecutor(connection).migrate(targets)
    return MigrationExecutor(connection).loader.project_state(targets).apps


@pytest.mark.django_db(transaction=True)
def test_backfill_marks_only_codes_with_a_link() -> None:
    """Migrate back to 0167, create codes, migrate to 0168 and check the flags.

    ``transaction=True`` is required because the test runs schema migrations. The ``finally`` restores the latest leaf.
    """
    try:
        apps = _migrate(BEFORE)
        Organization = apps.get_model("events", "Organization")
        Event = apps.get_model("events", "Event")
        EventSeries = apps.get_model("events", "EventSeries")
        TicketTier = apps.get_model("events", "TicketTier")
        DiscountCode = apps.get_model("events", "DiscountCode")
        User = apps.get_model("accounts", "RevelUser")

        owner = User.objects.create(username="mig-owner@example.com", email="mig-owner@example.com")
        org = Organization.objects.create(name="Mig Org", slug="mig-org", owner=owner)
        series = EventSeries.objects.create(organization=org, name="S", slug="s")
        event = Event.objects.create(organization=org, name="E", slug="e", start=timezone.now(), end=timezone.now())
        tier = TicketTier.objects.create(event=event, name="T", price=Decimal("1"))

        def code(name: str) -> t.Any:
            return DiscountCode.objects.create(
                code=name, organization=org, discount_type="percentage", discount_value=Decimal("10")
            )

        by_series, by_event, by_tier, _ = code("A"), code("B"), code("C"), code("D")
        by_series.series.add(series)
        by_event.events.add(event)
        by_tier.tiers.add(tier)

        apps = _migrate(AFTER)
        DiscountCode = apps.get_model("events", "DiscountCode")

        flags = dict(DiscountCode.objects.values_list("code", "scope_required"))
        assert flags == {"A": True, "B": True, "C": True, "D": False}
    finally:
        _migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
