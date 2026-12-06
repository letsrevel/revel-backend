"""Import: remote → Revel draft with tiers; link created last so auto-sync stays quiet; idempotent."""

import typing as t
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db.models import Manager

from events.models import Event, TicketTier
from integrations.enums import IntegrationErrorCode
from integrations.models import EventLink, PlatformConnection, TierLink
from integrations.providers.base import RemoteEvent, RemoteTicketClass, RemoteVenue
from integrations.service import connection_service, import_service
from integrations.tests.fake_provider import FakeProvider

pytestmark = pytest.mark.django_db
START = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)


@contextmanager
def _force_first_lookup_miss(manager: Manager[t.Any]) -> t.Iterator[None]:
    """Make ``manager.filter(...)`` miss on its first call, then behave normally.

    Mirrors ``common/tests/test_utils.py::force_first_lookup_miss``. Simulates a concurrent
    importer's link already being committed by the time our own create attempt lands, while
    our own pre-check ran too early to see it.
    """
    call_count = 0
    real_filter = manager.filter

    def fake_filter(*args: t.Any, **kwargs: t.Any) -> t.Any:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return manager.none()
        return real_filter(*args, **kwargs)

    with patch.object(manager, "filter", side_effect=fake_filter):
        yield


@pytest.fixture
def connected(organization, organization_owner_user, fake_provider: FakeProvider) -> PlatformConnection:  # type: ignore[no-untyped-def]
    start = connection_service.begin_connect(organization, organization_owner_user, "fake")
    conn = connection_service.complete_connect(start.state, "c")
    conn.auto_sync = True  # prove import does not trigger a push
    conn.save(update_fields=["auto_sync"])
    return conn


@pytest.fixture
def remote(fake_provider: FakeProvider, connected: PlatformConnection) -> str:
    ev = RemoteEvent(
        name="Imported Night",
        summary="Fun.",
        description_html="<p>Come <strong>early</strong>.</p>",
        start=START,
        end=START + timedelta(hours=4),
        timezone="Europe/Vienna",
        currency="EUR",
        venue=RemoteVenue(
            name="Hall", address="Stephansplatz 1", city="Wien", country="AT", latitude=48.2084609, longitude=16.3734547
        ),
    )
    ref = fake_provider.create_event(connected.token(), "acc-1", ev)
    fake_provider.upsert_ticket_class(
        connected.token(),
        ref.remote_id,
        RemoteTicketClass(
            name="Early",
            price=Decimal("12.50"),
            currency="EUR",
            is_free=False,
            quantity_total=40,
            sales_end=START,
            hidden=True,
        ),
    )
    fake_provider.upsert_ticket_class(
        connected.token(),
        ref.remote_id,
        RemoteTicketClass(name="Free", price=Decimal("0"), currency="EUR", is_free=True, quantity_total=10),
    )
    fake_provider.publish_event(connected.token(), ref.remote_id)
    return ref.remote_id


def test_list_remote_events_marks_linked(connected: PlatformConnection, remote: str, organization) -> None:  # type: ignore[no-untyped-def]
    rows = import_service.list_remote_events(organization, "fake")
    assert [(r.remote_id, r.already_linked, r.status) for r in rows] == [(remote, False, "live")]
    import_service.import_remote_event(connected, remote)
    rows = import_service.list_remote_events(organization, "fake")
    assert rows[0].already_linked is True


def test_import_creates_draft_event_tiers_and_link(  # type: ignore[no-untyped-def]
    connected: PlatformConnection, remote: str, django_capture_on_commit_callbacks
) -> None:
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        link = import_service.import_remote_event(connected, remote)
    assert callbacks == []  # link created last → no auto-sync push scheduled
    event = link.event
    assert (event.status, event.event_type, event.requires_ticket, event.is_virtual) == ("draft", "public", True, False)
    assert event.name == "Imported Night" and event.start == START and event.end == START + timedelta(hours=4)
    assert event.description is not None and "**early**" in event.description
    assert event.address == "Stephansplatz 1"
    tiers = {tier.name: tier for tier in event.ticket_tiers.all()}
    assert set(tiers) == {"Early", "Free"}
    assert (
        tiers["Early"].price == Decimal("12.50")
        and tiers["Early"].total_quantity == 40
        and tiers["Early"].visibility == TicketTier.Visibility.UNLISTED
    )
    assert (
        tiers["Free"].payment_method == TicketTier.PaymentMethod.FREE
        and tiers["Free"].visibility == TicketTier.Visibility.PUBLIC
    )
    assert (link.origin, link.remote_status, link.sync_state, link.remote_id) == ("imported", "live", "in_sync", remote)
    assert link.last_pulled_at is not None and link.remote_url.endswith(remote)
    assert TierLink.objects.filter(event_link=link).count() == 2


def test_import_is_idempotent(connected: PlatformConnection, remote: str) -> None:
    first = import_service.import_remote_event(connected, remote)
    second = import_service.import_remote_event(connected, remote)
    assert first.id == second.id and Event.objects.filter(organization=connected.organization).count() == 1


def test_import_resolves_nearest_city(connected: PlatformConnection, remote: str) -> None:
    from django.contrib.gis.geos import Point

    from geo.models import City

    City.objects.create(
        name="Wien",
        ascii_name="Wien",
        country="Austria",
        city_id=99,
        location=Point(16.3734547, 48.2084609, srid=4326),
        timezone="Europe/Vienna",
    )
    link = import_service.import_remote_event(connected, remote)
    assert link.event.city is not None and link.event.city.name == "Wien"


def test_request_import_queues_and_skips_linked(  # type: ignore[no-untyped-def]
    connected: PlatformConnection, remote: str, organization, django_capture_on_commit_callbacks
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        result = import_service.request_import(organization, "fake", [remote, remote])
    assert [j.remote_id for j in result.jobs] == [remote] and result.skipped == []
    link = EventLink.objects.get(connection=connected, remote_id=remote)
    (job,) = import_service.list_import_jobs(organization, "fake", [result.jobs[0].id])
    assert job.status == "done" and job.event_id == link.event_id and job.event_slug == link.event.slug
    result = import_service.request_import(organization, "fake", [remote])
    assert result.jobs == [] and result.skipped == [remote]


def test_import_skips_invalid_tier_and_reports_it(connected: PlatformConnection, fake_provider: FakeProvider) -> None:
    """A ticket class that fails tier validation is skipped and reported; valid ones still import."""
    ev = RemoteEvent(name="Partly Valid", start=START, end=START + timedelta(hours=2), timezone="UTC", currency="EUR")
    ref = fake_provider.create_event(connected.token(), "acc-1", ev)
    fake_provider.upsert_ticket_class(
        connected.token(),
        ref.remote_id,
        RemoteTicketClass(
            name="Bad Window",
            price=Decimal("10"),
            currency="EUR",
            is_free=False,
            quantity_total=5,
            sales_start=START + timedelta(hours=1),  # after the event start → fails _validate_sales_window
        ),
    )
    fake_provider.upsert_ticket_class(
        connected.token(),
        ref.remote_id,
        RemoteTicketClass(name="Good", price=Decimal("5"), currency="EUR", is_free=False, quantity_total=5),
    )

    link = import_service.import_remote_event(connected, ref.remote_id)

    tiers = list(link.event.ticket_tiers.all())
    assert [tier.name for tier in tiers] == ["Good"]
    assert TierLink.objects.filter(event_link=link).count() == 1
    skipped = [e for e in link.sync_report if e["code"] == "provider_rejected"]
    assert len(skipped) == 1
    assert skipped[0]["scope"] == "tier"
    assert skipped[0]["tier_name"] == "Bad Window"
    assert skipped[0]["tier_id"] is None


def test_import_race_returns_winner_link_and_rolls_back_loser_draft(connected: PlatformConnection, remote: str) -> None:
    """Two callers import the same remote_id; the DB constraint picks a winner and the loser's draft rolls back."""
    winner_event = Event.objects.create(
        organization=connected.organization, name="Winner Draft", start=START, end=START + timedelta(hours=1)
    )
    winner = EventLink.objects.create(
        event=winner_event,
        connection=connected,
        remote_id=remote,
        remote_status=EventLink.RemoteStatus.LIVE,
        sync_state=EventLink.SyncState.IN_SYNC,
        origin=EventLink.Origin.IMPORTED,
    )

    with _force_first_lookup_miss(EventLink.objects):
        link = import_service.import_remote_event(connected, remote)

    assert link.id == winner.id
    # Only the winner's event remains; the loser's draft (Event + TicketTiers) was rolled back.
    assert Event.objects.filter(organization=connected.organization).count() == 1


def test_import_truncates_long_address(connected: PlatformConnection, fake_provider: FakeProvider) -> None:
    """A remote address over 255 chars is truncated rather than failing full_clean."""
    ev = RemoteEvent(
        name="Long Address",
        start=START,
        end=START + timedelta(hours=1),
        timezone="UTC",
        currency="EUR",
        venue=RemoteVenue(name="Hall", address="A" * 400, latitude=48.2, longitude=16.3),
    )
    ref = fake_provider.create_event(connected.token(), "acc-1", ev)

    link = import_service.import_remote_event(connected, ref.remote_id)

    assert link.event.address is not None
    assert len(link.event.address) == 255


def test_import_sanitizes_description_html_before_markdown(
    connected: PlatformConnection, fake_provider: FakeProvider
) -> None:
    """A javascript: href is stripped before the HTML is converted to markdown."""
    ev = RemoteEvent(
        name="XSS Attempt",
        start=START,
        end=START + timedelta(hours=1),
        timezone="UTC",
        currency="EUR",
        description_html='<p>Hi <a href="javascript:alert(1)">x</a></p>',
    )
    ref = fake_provider.create_event(connected.token(), "acc-1", ev)

    link = import_service.import_remote_event(connected, ref.remote_id)

    assert link.event.description is not None
    assert "javascript:" not in link.event.description


def test_free_class_without_a_cost_inherits_the_event_currency(
    connected: PlatformConnection, fake_provider: FakeProvider
) -> None:
    """Free Eventbrite classes carry no ``cost``, so the class currency is blank.

    Falling back to the instance default would import the tier in the wrong currency and the next
    push would drop it as a currency mismatch.
    """
    ev = RemoteEvent(
        name="Yen Night",
        start=START,
        end=START + timedelta(hours=2),
        timezone="Asia/Tokyo",
        currency="JPY",
    )
    ref = fake_provider.create_event(connected.token(), "acc-1", ev)
    fake_provider.upsert_ticket_class(
        connected.token(),
        ref.remote_id,
        RemoteTicketClass(name="Free", price=Decimal("0"), currency="", is_free=True, quantity_total=10),
    )

    link = import_service.import_remote_event(connected, ref.remote_id)

    assert link.event.ticket_tiers.get(name="Free").currency == "JPY"


def test_import_reads_structured_content_when_the_legacy_description_is_empty(
    connected: PlatformConnection, fake_provider: FakeProvider
) -> None:
    """The modern editor leaves ``description.html`` null and keeps the body in structured content."""
    ev = RemoteEvent(
        name="Structured",
        description_html="",
        start=START,
        end=START + timedelta(hours=2),
        timezone="Europe/Vienna",
        currency="EUR",
    )
    ref = fake_provider.create_event(connected.token(), "acc-1", ev)
    fake_provider.descriptions[ref.remote_id] = "<p>The <strong>real</strong> body.</p>"

    link = import_service.import_remote_event(connected, ref.remote_id)

    assert link.event.description is not None
    assert "real" in link.event.description
    assert ("get_description", ref.remote_id) in fake_provider.calls


def test_import_refuses_an_event_from_another_account(
    connected: PlatformConnection, fake_provider: FakeProvider
) -> None:
    """``get_event`` is not account-scoped, so a hand-crafted id must not cross the chosen boundary.

    The picker never offers these, but one token can reach every account its owner belongs to.
    """
    from integrations.exceptions import IntegrationError

    ev = RemoteEvent(
        name="Someone else's account",
        start=START,
        end=START + timedelta(hours=2),
        timezone="Europe/Vienna",
        currency="EUR",
    )
    ref = fake_provider.create_event(connected.token(), "acc-OTHER", ev)

    with pytest.raises(IntegrationError) as exc:
        import_service.import_remote_event(connected, ref.remote_id)

    assert exc.value.code == IntegrationErrorCode.ACCOUNT_UNKNOWN
    assert not EventLink.objects.filter(connection=connected, remote_id=ref.remote_id).exists()
    assert not Event.objects.filter(name="Someone else's account").exists()


def test_paid_classes_are_paused_until_stripe_is_connected(connected: PlatformConnection, remote: str) -> None:
    """Without Stripe Connect, imported paid tiers start paused and the report says why; free tiers are untouched."""
    assert connected.organization.is_stripe_connected is False
    link = import_service.import_remote_event(connected, remote)
    tiers = {tier.name: tier for tier in link.event.ticket_tiers.all()}
    assert tiers["Early"].sales_paused is True and tiers["Early"].payment_method == TicketTier.PaymentMethod.ONLINE
    assert tiers["Free"].sales_paused is False
    entries = [e for e in link.sync_report if e["code"] == "stripe_not_connected"]
    assert len(entries) == 1
    assert (
        entries[0]["scope"] == "tier"
        and entries[0]["tier_name"] == "Early"
        and entries[0]["tier_id"] == str(tiers["Early"].id)
    )


def test_paid_classes_are_not_paused_when_stripe_is_connected(connected: PlatformConnection, remote: str) -> None:
    org = connected.organization
    org.stripe_account_id = "acct_test"
    org.stripe_charges_enabled = True
    org.stripe_details_submitted = True
    org.save(update_fields=["stripe_account_id", "stripe_charges_enabled", "stripe_details_submitted"])
    link = import_service.import_remote_event(connected, remote)
    assert all(tier.sales_paused is False for tier in link.event.ticket_tiers.all())
    assert not [e for e in link.sync_report if e["code"] == "stripe_not_connected"]


def _connect_stripe(connected: PlatformConnection) -> None:
    org = connected.organization
    org.stripe_account_id = "acct_test"
    org.stripe_charges_enabled = True
    org.stripe_details_submitted = True
    org.save(update_fields=["stripe_account_id", "stripe_charges_enabled", "stripe_details_submitted"])


def _remote_with_class(fake_provider: FakeProvider, connected: PlatformConnection, price: str) -> str:
    ev = RemoteEvent(name="Cheap Night", start=START, end=START + timedelta(hours=2), timezone="UTC", currency="EUR")
    ref = fake_provider.create_event(connected.token(), "acc-1", ev)
    fake_provider.upsert_ticket_class(
        connected.token(),
        ref.remote_id,
        RemoteTicketClass(
            name="Cheap", price=Decimal(price), currency="EUR", is_free=False, quantity_total=10, sales_end=START
        ),
    )
    return ref.remote_id


def test_class_below_online_minimum_is_paused_with_a_report_entry(
    connected: PlatformConnection, fake_provider: FakeProvider
) -> None:
    """#1649: with Stripe connected, a 0.50 class imports paused and reports tier_below_online_minimum."""
    _connect_stripe(connected)
    link = import_service.import_remote_event(connected, _remote_with_class(fake_provider, connected, "0.50"))
    tier = link.event.ticket_tiers.get(name="Cheap")
    assert tier.payment_method == TicketTier.PaymentMethod.ONLINE
    assert tier.sales_paused is True
    entries = [e for e in link.sync_report if e["code"] == "tier_below_online_minimum"]
    assert len(entries) == 1
    assert entries[0]["tier_id"] == str(tier.id)


def test_class_at_online_minimum_is_not_paused(connected: PlatformConnection, fake_provider: FakeProvider) -> None:
    """#1649: a 1.00 class meets the ONLINE minimum, so it imports unpaused with no entry."""
    _connect_stripe(connected)
    link = import_service.import_remote_event(connected, _remote_with_class(fake_provider, connected, "1.00"))
    assert link.event.ticket_tiers.get(name="Cheap").sales_paused is False
    assert not [e for e in link.sync_report if e["code"] == "tier_below_online_minimum"]


def test_class_below_minimum_without_stripe_reports_minimum_and_stripe(
    connected: PlatformConnection, fake_provider: FakeProvider
) -> None:
    """#1649: without Stripe, a 0.50 class gets both entries for its tier: the minimum and Stripe not connected."""
    link = import_service.import_remote_event(connected, _remote_with_class(fake_provider, connected, "0.50"))
    tier = link.event.ticket_tiers.get(name="Cheap")
    entries = [e for e in link.sync_report if e.get("tier_id") == str(tier.id)]
    assert sorted(e["code"] for e in entries) == ["stripe_not_connected", "tier_below_online_minimum"]


def test_import_never_creates_the_default_tier(connected: PlatformConnection, fake_provider: FakeProvider) -> None:
    """The post-save hook's "General Admission" tier is suppressed during import; a classless remote yields no tiers."""
    from events.models.ticket import DEFAULT_TICKET_TIER_NAME

    ev = RemoteEvent(name="Empty", start=START, end=START + timedelta(hours=1), timezone="UTC", currency="EUR")
    ref = fake_provider.create_event(connected.token(), "acc-1", ev)
    link = import_service.import_remote_event(connected, ref.remote_id)
    assert link.event.ticket_tiers.count() == 0
    assert not TicketTier.objects.filter(event=link.event, name=DEFAULT_TICKET_TIER_NAME).exists()
