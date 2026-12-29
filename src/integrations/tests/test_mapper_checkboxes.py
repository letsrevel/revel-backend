"""A required checkbox keeps a tier off the external platforms: nobody there could answer it (#2071)."""

from decimal import Decimal

import pytest

from events.models import Event, TicketTier
from integrations.enums import IntegrationErrorCode
from integrations.models import PlatformConnection, TierLink
from integrations.service import connection_service, mapper, sync_service
from integrations.tests.fake_provider import FakeProvider

pytestmark = pytest.mark.django_db

REQUIRED = [{"text": "I accept the rules.", "required": True}]
OPTIONAL = [{"text": "Send me the photos.", "required": False}]


@pytest.fixture
def tier(event: Event) -> TicketTier:
    event.ticket_tiers.all().delete()
    return TicketTier.objects.create(
        event=event, name="GA", price=Decimal("10"), total_quantity=100, payment_method=TicketTier.PaymentMethod.ONLINE
    )


@pytest.mark.parametrize("scope", ["tier", "event"])
def test_required_box_skips_the_tier(event: Event, tier: TicketTier, scope: str) -> None:
    obj = tier if scope == "tier" else event
    obj.checkboxes = REQUIRED
    obj.save()

    mapped = mapper.map_event(event, remote_paused={}, remote_tier_ids={})

    assert mapped.tiers == []
    assert not mapped.has_listable
    assert [(e.tier_name, e.code) for e in mapped.report if e.scope == "tier"] == [
        ("GA", IntegrationErrorCode.TIER_REQUIRED_CHECKBOX)
    ]


def test_optional_boxes_do_not_matter(event: Event, tier: TicketTier) -> None:
    for obj in (event, tier):
        obj.checkboxes = OPTIONAL
        obj.save()

    mapped = mapper.map_event(event, remote_paused={}, remote_tier_ids={})

    assert [m.remote.name for m in mapped.tiers] == ["GA"]


@pytest.mark.parametrize("scope", ["tier", "event"])
def test_box_added_to_a_listed_tier_removes_the_class_on_the_next_push(
    event: Event,
    tier: TicketTier,
    scope: str,
    organization_owner_user: object,
    fake_provider: FakeProvider,
) -> None:
    """As for a tier that starts to grant a membership: the next push removes the unsold class."""
    start = connection_service.begin_connect(event.organization, organization_owner_user, "fake")  # type: ignore[arg-type]
    connected: PlatformConnection = connection_service.complete_connect(start.state, "c")
    link = sync_service.push_link(sync_service.ensure_link(event, connected))
    assert TierLink.objects.filter(event_link=link).count() == 1
    obj = tier if scope == "tier" else event
    obj.checkboxes = REQUIRED
    obj.save()

    link = sync_service.push_link(link)

    assert fake_provider.get_event(connected.token(), link.remote_id).ticket_classes == []
    assert not TierLink.objects.filter(event_link=link).exists()
    assert IntegrationErrorCode.TIER_REQUIRED_CHECKBOX in [e["code"] for e in link.sync_report]
