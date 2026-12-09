"""The perf seed sells from the default tier, also on a rerun without --reset (#1766)."""

import pytest
from django.utils import timezone

from events.management.commands.bootstrap_perf_tests import Command
from events.models import DEFAULT_TICKET_TIER_NAME, Event, Organization

pytestmark = pytest.mark.django_db


def test_free_default_tier_is_on_sale_when_the_signal_recreated_it_paused(organization: Organization) -> None:
    """A rerun keeps the event; the signal gives it a paused default tier, which the seed must open."""
    events = {
        key: Event.objects.create(organization=organization, name=key, start=timezone.now(), requires_ticket=True)
        for key in ("ticket_free", "ticket_pwyc")
    }
    assert events["ticket_free"].ticket_tiers.get(name=DEFAULT_TICKET_TIER_NAME).sales_paused is True
    command = Command()
    command.events = events

    command._create_ticket_tiers()

    assert events["ticket_free"].ticket_tiers.get(name=DEFAULT_TICKET_TIER_NAME).sales_paused is False
