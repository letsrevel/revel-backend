"""Tests for the ``bootstrap_events`` management command."""

import typing as t
from unittest.mock import DEFAULT, patch

import pytest
from django.contrib.gis.geos import Point
from django.core.management import call_command

from events.management.commands import bootstrap_events, bootstrap_helpers
from events.models import Organization
from geo.models import City
from webhooks.models import OutboundEvent


@pytest.mark.django_db(transaction=True)
def test_emits_no_webhook_events(settings: t.Any, tmp_path: t.Any) -> None:
    """Real commits: ``user.registered`` is emitted by a commit callback, which must run inside the suppression."""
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

    # Only the steps that emit the events: the full seed is slow and needs more of the data that migrations load.
    stubbed = {
        name: DEFAULT
        for name in bootstrap_helpers.__all__
        if name not in {"BootstrapState", "create_users", "create_organizations"} and hasattr(bootstrap_events, name)
    }
    with patch.multiple(bootstrap_events, **stubbed):
        call_command("bootstrap_events")

    assert Organization.objects.filter(slug="revel-events-collective").exists()
    assert set(OutboundEvent.objects.values_list("type", flat=True)) == set()
