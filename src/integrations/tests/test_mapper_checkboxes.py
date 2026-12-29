"""A required checkbox keeps a tier off the external platforms: nobody there could answer it (#2071)."""

from decimal import Decimal

import pytest

from accounts.models import RevelUser
from events.models import Event, TicketTier
from integrations.enums import IntegrationErrorCode
from integrations.models import EventLink, PlatformConnection, TierLink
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


def _set_required(obj: Event | TicketTier) -> None:
    obj.checkboxes = REQUIRED
    obj.save()


@pytest.fixture
def pushed(
    event: Event, tier: TicketTier, organization_owner_user: RevelUser, fake_provider: FakeProvider
) -> EventLink:
    start = connection_service.begin_connect(event.organization, organization_owner_user, "fake")
    connected: PlatformConnection = connection_service.complete_connect(start.state, "c")
    link = sync_service.push_link(sync_service.ensure_link(event, connected))
    assert TierLink.objects.filter(event_link=link).count() == 1
    return link


def _classes(provider: FakeProvider, link: EventLink) -> list[bool]:
    """The ``hidden`` state of each class on the platform."""
    return [c.hidden for c in provider.get_event(link.connection.token(), link.remote_id).ticket_classes]


def test_box_added_to_a_listed_tier_removes_the_class_on_the_next_push(
    pushed: EventLink, tier: TicketTier, fake_provider: FakeProvider
) -> None:
    """As for a tier that starts to grant a membership: the next push removes the unsold class."""
    _set_required(tier)

    link = sync_service.push_link(pushed)

    assert _classes(fake_provider, link) == []
    assert not TierLink.objects.filter(event_link=link).exists()
    assert IntegrationErrorCode.TIER_REQUIRED_CHECKBOX in [e["code"] for e in link.sync_report]


def test_required_box_of_a_draft_event_removes_the_class_on_the_next_push(
    pushed: EventLink, event: Event, fake_provider: FakeProvider
) -> None:
    """The event-level block does not apply to a draft, so the rule of the tiers does."""
    Event.objects.filter(pk=event.pk).update(status=Event.EventStatus.DRAFT, checkboxes=REQUIRED)
    pushed.refresh_from_db()

    link = sync_service.push_link(pushed)

    assert _classes(fake_provider, link) == []


@pytest.mark.parametrize("scope", ["tier", "draft-event"])
def test_resume_keeps_a_ticket_with_a_required_box_hidden(
    pushed: EventLink, event: Event, tier: TicketTier, fake_provider: FakeProvider, scope: str
) -> None:
    sync_service.set_remote_paused(event, "fake", tier_id=None, paused=True)
    if scope == "tier":
        _set_required(tier)
    else:
        event.status = Event.EventStatus.DRAFT
        _set_required(event)

    sync_service.set_remote_paused(event, "fake", tier_id=None, paused=False)

    assert _classes(fake_provider, pushed) == [True]


def test_resume_without_a_required_box_shows_the_class(
    pushed: EventLink, event: Event, tier: TicketTier, fake_provider: FakeProvider
) -> None:
    for obj in (event, tier):
        obj.checkboxes = OPTIONAL
        obj.save()
    sync_service.set_remote_paused(event, "fake", tier_id=None, paused=True)

    sync_service.set_remote_paused(event, "fake", tier_id=None, paused=False)

    assert _classes(fake_provider, pushed) == [False]
