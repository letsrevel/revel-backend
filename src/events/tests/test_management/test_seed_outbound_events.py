"""The seed commands notify no operator webhook destination about seed data (#1985, #2018).

Real commits: ``user.registered`` is emitted by a commit callback, which must run inside the suppression.
Only the steps that emit the events run: the full seeds are slow and need more of the data that migrations load.
"""

import typing as t
from unittest.mock import DEFAULT, patch

import pytest
from django.contrib.gis.geos import Point
from django.core.management import call_command

from accounts.models import RevelUser
from events.management.commands import (
    bootstrap_events,
    bootstrap_helpers,
    bootstrap_perf_tests,
    bootstrap_test_events,
)
from events.models import Organization
from geo.models import City
from webhooks.models import OutboundEvent

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def seed_environment(settings: t.Any, tmp_path: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
    settings.MEDIA_ROOT = tmp_path
    # The flush of an earlier transactional test removes the cities that a migration loads.
    for index, (name, country, iso2, iso3) in enumerate(
        [
            ("Vienna", "Austria", "AT", "AUT"),
            ("New York", "United States", "US", "USA"),
            ("London", "United Kingdom", "GB", "GBR"),
            ("Berlin", "Germany", "DE", "DEU"),
            ("Tokyo", "Japan", "JP", "JPN"),
        ]
    ):
        if not City.objects.filter(name=name, country=country).exists():
            City.objects.create(
                name=name, country=country, iso2=iso2, iso3=iso3, city_id=-1 - index, location=Point(16.37, 48.21)
            )


def test_bootstrap_events_emits_no_webhook_events() -> None:
    stubbed = {
        name: DEFAULT
        for name in bootstrap_helpers.__all__
        if name not in {"BootstrapState", "create_users", "create_organizations"} and hasattr(bootstrap_events, name)
    }
    with patch.multiple(bootstrap_events, **stubbed):
        call_command("bootstrap_events")

    assert Organization.objects.filter(slug="revel-events-collective").exists()
    assert set(OutboundEvent.objects.values_list("type", flat=True)) == set()


@pytest.mark.parametrize(
    ("module", "kept"),
    [
        (bootstrap_test_events, {"_create_users", "_create_organization"}),
        (bootstrap_perf_tests, {"_create_admin_users", "_create_preseeded_users", "_create_organization"}),
    ],
    ids=["bootstrap_test_events", "bootstrap_perf_tests"],
)
def test_test_seeds_emit_no_webhook_events(monkeypatch: pytest.MonkeyPatch, module: t.Any, kept: set[str]) -> None:
    monkeypatch.setattr(bootstrap_perf_tests, "NUM_PRESEEDED_USERS", 1)
    steps = {name for name in vars(module.Command) if name.startswith(("_create_", "_enable_", "_print_"))}
    with patch.multiple(module.Command, **dict.fromkeys(steps - kept, DEFAULT)):
        call_command(module.__name__.rsplit(".", 1)[-1])

    assert RevelUser.objects.exists() and Organization.objects.exists()
    assert set(OutboundEvent.objects.values_list("type", flat=True)) == set()
