"""An event that was imported from an outside platform keeps its sale there when it is published in Revel."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from api.tests.helpers.access import act, run_job
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import Event, TicketTier
from events.tests.access_helpers import client_for
from integrations import registry
from integrations.enums import IntegrationErrorCode as Code
from integrations.exceptions import ProviderError
from integrations.models import EventLink, PlatformConnection
from integrations.providers.base import RemoteEvent, RemoteTicketClass, TokenSet
from integrations.service import connection_service, import_service
from integrations.tests.fake_provider import FakeProvider

pytestmark = pytest.mark.django_db


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    """The fake outside platform, registered as ``fake``."""
    provider = FakeProvider()
    monkeypatch.setattr(registry, "PROVIDERS", {"fake": provider})
    return provider


def _import(
    organizer: Organizer,
    platform: FakeProvider,
    *,
    listed: bool = True,
    auto_sync: bool = True,
    stripe: bool = True,
    price: str = "10",
    quantity: int = 20,
    sold: int = 0,
    only_door: bool = False,
) -> Event:
    """Import an event with a free and a paid ticket class ("Door"), both on sale on the platform."""
    start = connection_service.begin_connect(organizer.organization, organizer.owner, "fake")
    connection_service.complete_connect(start.state, "code")
    organizer.do("PATCH", "integration_update", {"auto_sync": auto_sync}, slug=organizer.slug, provider="fake")
    if stripe:
        organizer.take_online_payments()
    begins = organizer.event().start
    token = TokenSet(access_token="x")
    remote = RemoteEvent(
        name="Over there",
        start=begins,
        end=begins + timedelta(days=365),
        timezone="UTC",
        currency="EUR",
        listed=listed,
    )
    remote_id = platform.create_event(token, "acc-1", remote).remote_id
    door = RemoteTicketClass(
        name="Door", price=Decimal(price), currency="EUR", is_free=False, quantity_total=quantity, quantity_sold=sold
    )
    free = RemoteTicketClass(name="Free", price=Decimal("0"), currency="EUR", is_free=True, quantity_total=20)
    for ticket_class in (door,) if only_door else (door, free):
        platform.upsert_ticket_class(token, remote_id, ticket_class)
    platform.publish_event(token, remote_id)
    return import_service.import_remote_event(PlatformConnection.objects.get(), remote_id).event


def _hidden(platform: FakeProvider) -> dict[str, bool]:
    (listing,) = platform.events.values()
    assert listing.status == "live"
    return {c.name: c.hidden for c in listing.ticket_classes}


def _names(viewer: t.Any, url_name: str, **query: str) -> list[str]:
    client = client_for(viewer) if viewer else Client()
    response = client.get(reverse(f"api:{url_name}"), query)
    assert response.status_code == 200, response.content
    body = response.json()
    return [row["name"] for row in (body["results"] if isinstance(body, dict) else body)]


@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
@pytest.mark.parametrize(("listed", "visibility"), [(True, "public"), (False, "unlisted")], ids=["listed", "unlisted"])
def test_an_imported_event_that_is_published_stays_on_sale_outside(
    organizer: Organizer, platform: FakeProvider, listed: bool, visibility: str, auto_sync: bool
) -> None:
    """The import takes the visibility from the platform, so nobody has to choose one before the publication."""
    event = _import(organizer, platform, listed=listed, auto_sync=auto_sync)
    assert (event.status, event.event_type, event.visibility) == ("draft", "public", visibility)

    organizer.set_status(event, "open")
    run_job("integrations.reconcile_counts")
    assert _hidden(platform) == {"Door": False, "Free": False}

    pushed = act(organizer.owner, "POST", "event_integration_push", event_id=event.pk, provider="fake")
    assert pushed.status_code == 202, pushed.content
    assert _hidden(platform) == {"Door": False, "Free": False}
    assert [e.listed for e in platform.events.values()] == [listed]


@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
def test_an_imported_event_that_the_organizer_makes_private_stops_selling_outside(
    organizer: Organizer, platform: FakeProvider, auto_sync: bool
) -> None:
    """The draft still sells. The sale stops when the event is published with the visibility that was chosen."""
    event = _import(organizer, platform, auto_sync=auto_sync)
    organizer.do("PUT", "edit_event", {"name": event.name, "visibility": "private"}, event_id=event.pk)
    assert _hidden(platform) == {"Door": False, "Free": False}

    organizer.set_status(event, "open")

    assert _hidden(platform) == {"Door": True, "Free": True}
    codes = [entry["code"] for entry in EventLink.objects.get(event=event).sync_report]
    assert codes == [Code.EVENT_HIDDEN.value, Code.SALE_STOPPED.value]


@pytest.mark.parametrize("signed_in", [True, False])
@pytest.mark.parametrize("listed", [True, False], ids=["listed", "unlisted"])
def test_an_imported_draft_is_not_public(
    organizer: Organizer, platform: FakeProvider, listed: bool, signed_in: bool
) -> None:
    """Lists, search, the calendar and direct links do not show it before the publication."""
    event = _import(organizer, platform, listed=listed)
    viewer = person("visitor") if signed_in else None
    link = organizer.link(event)

    def seen() -> dict[str, t.Any]:
        slugs = {"org_slug": organizer.slug, "event_slug": event.slug}
        start = timezone.localtime(event.start)  # the calendar matches local dates
        return {
            "list": _names(viewer, "list_events"),
            "search": _names(viewer, "list_events", search="Over there"),
            "calendar": _names(viewer, "calendar_events", year=str(start.year), month=str(start.month)),
            "by id": act(viewer, "GET", "get_event", event_id=event.pk).status_code,
            "by slug": act(viewer, "GET", "get_event_by_slug", **slugs).status_code,
            "tiers": act(viewer, "GET", "tier_list", event_id=event.pk).status_code,
            "with a link": act(viewer, "GET", "get_event", link=link, event_id=event.pk).status_code,
        }

    draft = seen()
    assert [event.name in draft[place] for place in ("list", "search", "calendar")] == [False] * 3
    assert [draft[place] for place in ("by id", "by slug", "tiers", "with a link")] == [404] * 4

    organizer.set_status(event, "open")

    opened = seen()
    assert [event.name in opened[place] for place in ("list", "search", "calendar")] == [listed] * 3
    assert [opened[place] for place in ("by id", "by slug", "tiers", "with a link")] == [200] * 4


# ---- a pause that the import sets ----


_ON_SALE = {"Door": False, "Free": False}
_CANNOT_SELL: dict[str, dict[str, t.Any]] = {"no-stripe": {"stripe": False}, "below-minimum": {"price": "0.50"}}


def _step(organizer: Organizer, event: Event, step: str, payload: t.Any = None) -> None:
    cache.clear()  # the debounce: a queued push runs 30 seconds later and reads this change
    response = act(organizer.owner, "POST", f"event_integration_{step}", payload, event_id=event.pk, provider="fake")
    assert response.status_code in (200, 202), response.content


def _paused_at_import(
    organizer: Organizer, platform: FakeProvider, why: str, **fields: t.Any
) -> tuple[Event, TicketTier]:
    event = _import(organizer, platform, **_CANNOT_SELL[why], **fields)
    door = TicketTier.objects.get(event=event, name="Door")
    assert door.sales_paused and _hidden(platform) == _ON_SALE
    return event, door


@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
@pytest.mark.parametrize("why", _CANNOT_SELL)
def test_a_ticket_type_that_the_import_paused_stays_on_sale_outside(
    organizer: Organizer, platform: FakeProvider, why: str, auto_sync: bool
) -> None:
    """Revel cannot sell it. That is no reason to stop the sale on the platform, as a draft or published."""
    event, door = _paused_at_import(organizer, platform, why, auto_sync=auto_sync)

    organizer.do("PUT", "edit_event", {"name": event.name, "description": "Doors at eight."}, event_id=event.pk)
    assert _hidden(platform) == _ON_SALE
    _step(organizer, event, "push")
    assert _hidden(platform) == _ON_SALE
    cache.clear()
    organizer.set_status(event, "open")
    assert _hidden(platform) == _ON_SALE
    cache.clear()
    with TestCase.captureOnCommitCallbacks(execute=True):
        door.description = "At the door."
        door.save()
        door.sales_paused = False  # an old value in memory, which this save does not write
        door.save(update_fields=["quantity_sold"])
        TicketTier.objects.get(event=event, name="Free").save()  # not paused: it says nothing about "Door"
    for step in ("push", "resume", "push"):
        _step(organizer, event, step)
        assert _hidden(platform) == _ON_SALE, step
    run_job("integrations.reconcile_counts")
    assert _hidden(platform) == _ON_SALE
    door.refresh_from_db()
    assert door.sales_paused


def test_a_listing_with_a_ticket_type_that_the_import_paused_is_published(
    organizer: Organizer, platform: FakeProvider
) -> None:
    """The import of a draft listing: publish puts every class on sale."""
    event, _ = _paused_at_import(organizer, platform, "no-stripe", auto_sync=False)
    (listing,) = platform.events.values()
    listing.status = "draft"
    EventLink.objects.filter(event=event).update(remote_status=EventLink.RemoteStatus.DRAFT)

    _step(organizer, event, "push")
    _step(organizer, event, "publish")

    assert _hidden(platform) == _ON_SALE


@pytest.mark.parametrize("path", ["api", "save", "save-field"])
@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
def test_a_later_pause_by_the_organizer_hides_the_class(
    organizer: Organizer, platform: FakeProvider, path: str, auto_sync: bool
) -> None:
    """The organizer resumes the ticket type and pauses it again: the second pause is theirs, whatever saves it."""
    event, door = _paused_at_import(organizer, platform, "no-stripe", auto_sync=auto_sync)
    organizer.take_online_payments()

    def set_paused(paused: bool) -> None:
        cache.clear()
        if path == "api":
            organizer.do("PUT", "update_ticket_tier", {"sales_paused": paused}, event_id=event.pk, tier_id=door.pk)
            return
        tier = TicketTier.objects.get(pk=door.pk)
        tier.sales_paused = paused
        with TestCase.captureOnCommitCallbacks(execute=True):
            tier.save(update_fields=["sales_paused"] if path == "save-field" else None)

    set_paused(False)
    _step(organizer, event, "push")
    assert _hidden(platform) == _ON_SALE

    set_paused(True)
    _step(organizer, event, "push")
    assert _hidden(platform) == {"Door": True, "Free": False}


@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
def test_the_pause_of_the_listing_hides_a_ticket_type_that_the_import_paused(
    organizer: Organizer, platform: FakeProvider, auto_sync: bool
) -> None:
    """The way to stop such a class outside. A push keeps it hidden, and resume puts it back."""
    event, door = _paused_at_import(organizer, platform, "no-stripe", auto_sync=auto_sync)

    _step(organizer, event, "pause", {"tier_id": str(door.pk)})
    assert _hidden(platform) == {"Door": True, "Free": False}
    _step(organizer, event, "push")
    assert _hidden(platform) == {"Door": True, "Free": False}

    _step(organizer, event, "resume")
    assert _hidden(platform) == _ON_SALE


# ---- a ticket class without a quantity ----


def _without_quantity(
    organizer: Organizer, platform: FakeProvider, *, sold: int = 0, **fields: t.Any
) -> tuple[Event, TicketTier]:
    """The platform sends no quantity for "Door", so Revel cannot size it. The maximum of the event is not set."""
    event = _import(organizer, platform, quantity=0, sold=sold, **fields)
    door = TicketTier.objects.get(event=event, name="Door")
    assert (door.total_quantity, event.max_attendees) == (None, 0)
    return event, door


def _codes(event: Event) -> list[str]:
    return [entry["code"] for entry in EventLink.objects.get(event=event).sync_report]


@pytest.mark.parametrize("stripe", [True, False], ids=["stripe", "paused-by-import"])
@pytest.mark.parametrize("sold", [0, 3], ids=["unsold", "sold"])
@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
def test_a_class_without_a_quantity_stays_on_sale_outside(
    organizer: Organizer, platform: FakeProvider, auto_sync: bool, sold: int, stripe: bool
) -> None:
    """A push leaves the class as the platform has it. The report still asks for a quantity."""
    event, door = _without_quantity(organizer, platform, sold=sold, auto_sync=auto_sync, stripe=stripe)
    assert door.sales_paused is not stripe
    (listing,) = platform.events.values()
    before = [c.model_copy(deep=True) for c in listing.ticket_classes if c.name == "Door"]

    organizer.do("PUT", "edit_event", {"name": event.name, "description": "Doors at eight."}, event_id=event.pk)
    assert _hidden(platform) == _ON_SALE
    _step(organizer, event, "push")
    assert _hidden(platform) == _ON_SALE
    cache.clear()
    organizer.set_status(event, "open")
    _step(organizer, event, "push")

    assert _hidden(platform) == _ON_SALE
    (listing,) = platform.events.values()
    assert [c for c in listing.ticket_classes if c.name == "Door"] == before
    assert Code.TIER_NO_CAPACITY.value in _codes(event)


@pytest.mark.parametrize("sold", [0, 3], ids=["unsold", "sold"])
def test_a_class_without_a_quantity_follows_the_other_rules(
    organizer: Organizer, platform: FakeProvider, sold: int
) -> None:
    """A pause in Revel, a pause of the listing, a stop and a cancelled event hide it. A push or resume shows it."""
    event, door = _without_quantity(organizer, platform, sold=sold, auto_sync=False)
    organizer.set_status(event, "open")

    for paused in (True, False):
        organizer.do("PUT", "update_ticket_tier", {"sales_paused": paused}, event_id=event.pk, tier_id=door.pk)
        _step(organizer, event, "push")
        assert _hidden(platform) == {"Door": paused, "Free": False}

    _step(organizer, event, "pause")
    _step(organizer, event, "push")
    assert _hidden(platform) == {"Door": True, "Free": True}
    _step(organizer, event, "resume")
    assert _hidden(platform) == _ON_SALE

    organizer.set_status(event, "closed")
    assert _hidden(platform) == {"Door": True, "Free": True}
    organizer.set_status(event, "draft")
    _step(organizer, event, "push")
    assert _hidden(platform) == {"Door": True, "Free": True}
    assert Code.SALE_STOPPED.value in _codes(event)
    _step(organizer, event, "resume")
    _step(organizer, event, "push")
    assert _hidden(platform) == _ON_SALE
    organizer.set_status(event, "closed")
    organizer.set_status(event, "open")
    _step(organizer, event, "push")
    assert _hidden(platform) == _ON_SALE

    platform.fail["cancel_event"] = ProviderError(Code.PROVIDER_REJECTED, "has orders")
    Event.objects.filter(pk=event.pk).update(status=Event.EventStatus.CANCELLED)
    platform.calls.clear()
    _step(organizer, event, "push")
    assert _hidden(platform) == {"Door": True, "Free": True}
    calls = [call[0] for call in platform.calls]
    assert calls.index("set_ticket_class_paused") < calls.index("cancel_event")


def test_only_a_class_without_a_quantity_is_visible_on_a_draft(organizer: Organizer, platform: FakeProvider) -> None:
    """It counts as a class on sale: the report does not say that sales are stopped, and a new tier joins it."""
    event, _ = _without_quantity(organizer, platform, auto_sync=False)
    (listing,) = platform.events.values()
    next(c for c in listing.ticket_classes if c.name == "Free").hidden = True

    _step(organizer, event, "push")
    assert _hidden(platform) == {"Door": False, "Free": True}
    assert Code.SALE_STOPPED.value not in _codes(event)

    organizer.tier(event, name="Late", total_quantity=5)
    _step(organizer, event, "push")
    assert _hidden(platform) == {"Door": False, "Free": True, "Late": False}


@pytest.mark.parametrize(("sold", "left"), [(0, {"Free": False}), (3, {"Door": True, "Free": False})])
def test_a_deleted_tier_without_a_quantity_leaves_the_platform(
    organizer: Organizer, platform: FakeProvider, sold: int, left: dict[str, bool]
) -> None:
    """A tier that is really gone: an unsold class is deleted outside, a sold one is hidden."""
    event, door = _without_quantity(organizer, platform, sold=sold, auto_sync=False)

    with TestCase.captureOnCommitCallbacks(execute=True):
        door.delete()
    _step(organizer, event, "push")

    assert _hidden(platform) == left


def test_a_tier_without_a_quantity_is_not_created_outside(organizer: Organizer, platform: FakeProvider) -> None:
    """Neither a new tier, nor one whose class was deleted on the platform, until it has a quantity."""
    event, door = _without_quantity(organizer, platform, auto_sync=False)
    organizer.tier(event, name="Late")
    (listing,) = platform.events.values()
    listing.ticket_classes = [c for c in listing.ticket_classes if c.name != "Door"]

    _step(organizer, event, "push")
    assert _hidden(platform) == {"Free": False}

    organizer.do("PUT", "update_ticket_tier", {"total_quantity": 5}, event_id=event.pk, tier_id=door.pk)
    _step(organizer, event, "push")
    assert _hidden(platform) == {"Free": False, "Door": False}


# ---- a ticket class without a fixed price ----


@pytest.mark.parametrize("stripe", [True, False], ids=["stripe", "no-stripe"])
def test_a_class_without_a_fixed_price_is_not_imported(
    organizer: Organizer, platform: FakeProvider, stripe: bool
) -> None:
    """It is not free and has no price. Revel makes no tier for it, says so, and leaves it alone on the platform."""
    event = _import(organizer, platform, price="0", stripe=stripe, auto_sync=False)

    link = EventLink.objects.get(event=event)
    assert [tier.name for tier in event.ticket_tiers.all()] == ["Free"]
    assert [tier_link.tier.name for tier_link in link.tier_links.all() if tier_link.tier] == ["Free"]
    (row,) = link.sync_report
    assert (row["code"], row["scope"], row["tier_name"], row["tier_id"]) == (
        Code.TIER_VARIABLE_PRICE.value,
        "tier",
        "Door",
        None,
    )
    assert "Door" in row["detail"]

    (listing,) = platform.events.values()
    (door,) = [c for c in listing.ticket_classes if c.name == "Door"]
    before = door.model_copy(deep=True)
    platform.calls.clear()
    _step(organizer, event, "push")
    organizer.set_status(event, "open")
    _step(organizer, event, "push")
    assert not [call for call in platform.calls if door.remote_id in call]
    assert Code.REMOTE_ONLY_TIER.value in _codes(event)

    organizer.set_status(event, "closed")
    assert not [call for call in platform.calls if door.remote_id in call]
    assert _hidden(platform) == {"Door": False, "Free": True}
    assert _codes(event) == [Code.EVENT_CLOSED.value, Code.SALE_STOPPED.value, Code.REMOTE_ONLY_TIER.value]
    (listing,) = platform.events.values()
    assert [c for c in listing.ticket_classes if c.name == "Door"] == [before]


def test_an_event_with_only_such_a_class_is_imported(organizer: Organizer, platform: FakeProvider) -> None:
    """The event has no tier then, and no default tier either."""
    event = _import(organizer, platform, price="0", only_door=True)

    assert event.status == "draft" and not event.ticket_tiers.exists()
    assert _codes(event) == [Code.TIER_VARIABLE_PRICE.value]
    assert _hidden(platform) == {"Door": False}


def test_the_default_tier_does_not_change_the_currency_outside(organizer: Organizer, platform: FakeProvider) -> None:
    """A save gives the event the default tier. That tier cannot be listed, so its currency does not count."""
    event = _import(organizer, platform, price="0", only_door=True, auto_sync=False)
    (listing,) = platform.events.values()
    listing.currency = "GBP"

    event.save()
    assert [tier.currency for tier in event.ticket_tiers.all()] == ["EUR"]
    _step(organizer, event, "push")

    (listing,) = platform.events.values()
    assert [call for call in platform.calls if call[0] == "update_event"]
    assert listing.currency == "GBP"
