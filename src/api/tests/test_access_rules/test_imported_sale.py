"""An event that was imported from an outside platform keeps its sale there when it is published in Revel."""

import typing as t
from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse

from api.tests.helpers.access import act, run_job
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import Event
from events.tests.access_helpers import client_for
from integrations import registry
from integrations.enums import IntegrationErrorCode as Code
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


def _import(organizer: Organizer, platform: FakeProvider, *, listed: bool = True, auto_sync: bool = True) -> Event:
    """Import an event with a free and a paid ticket class, both on sale on the platform."""
    start = connection_service.begin_connect(organizer.organization, organizer.owner, "fake")
    connection_service.complete_connect(start.state, "code")
    organizer.do("PATCH", "integration_update", {"auto_sync": auto_sync}, slug=organizer.slug, provider="fake")
    organizer.take_online_payments()
    begins = organizer.event().start
    token = TokenSet(access_token="x")
    remote = RemoteEvent(
        name="Over there",
        start=begins,
        end=begins.replace(year=begins.year + 1),
        timezone="UTC",
        currency="EUR",
        listed=listed,
    )
    remote_id = platform.create_event(token, "acc-1", remote).remote_id
    for name, price in (("Door", "10"), ("Free", "0")):
        ticket_class = RemoteTicketClass(
            name=name, price=Decimal(price), currency="EUR", is_free=price == "0", quantity_total=20
        )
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
        start = event.start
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
