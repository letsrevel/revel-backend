"""Revel → neutral mapping: eligibility, summary, tier skip rules, hidden derivation, currency majority."""

from decimal import Decimal

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext

from events.models import Event, MembershipTier, TicketTier, Venue
from integrations.enums import IntegrationErrorCode
from integrations.service import mapper
from integrations.service.mapper import EventNotEligible

pytestmark = pytest.mark.django_db


def _tier(event: Event, name: str, **kw: object) -> TicketTier:
    defaults: dict[str, object] = {
        "price": Decimal("10"),
        "total_quantity": 100,
        "payment_method": TicketTier.PaymentMethod.ONLINE,
    }
    defaults.update(kw)
    return TicketTier.objects.create(event=event, name=name, **defaults)


@pytest.fixture
def clean_event(event: Event) -> Event:
    event.ticket_tiers.all().delete()  # drop the signal-created "General Admission"
    return event


def test_eligibility_rejects_private_open_ended_and_no_tickets(clean_event: Event) -> None:
    clean_event.event_type = Event.EventType.PRIVATE
    with pytest.raises(EventNotEligible) as exc:
        mapper.check_eligible(clean_event)
    assert exc.value.code == IntegrationErrorCode.EVENT_PRIVATE
    clean_event.event_type = Event.EventType.PUBLIC
    clean_event.is_open_ended = True
    with pytest.raises(EventNotEligible) as exc:
        mapper.check_eligible(clean_event)
    assert exc.value.code == IntegrationErrorCode.EVENT_OPEN_ENDED
    clean_event.is_open_ended = False
    clean_event.requires_ticket = False
    with pytest.raises(EventNotEligible) as exc:
        mapper.check_eligible(clean_event)
    assert exc.value.code == IntegrationErrorCode.EVENT_NO_TICKETS
    clean_event.requires_ticket = True
    mapper.check_eligible(clean_event)  # no raise


@pytest.mark.parametrize(
    ("md", "expected"),
    [
        (None, ""),
        # Non-heading blocks (p/li/blockquote) win over headings — a title is a worse
        # public summary than the first real sentence that follows it.
        ("# Title\n\nFirst sentence here. Second one.", "First sentence here."),
        ("**Bold** start! Then more", "Bold start!"),
        ("x" * 200, "x" * 139 + "…"),
        ("## Heading\n- item one\n- item two", "item one"),
        ("## Only a heading", "Only a heading"),
        ("- item one. More\n- item two", "item one."),
        ("plain text\nwith newline", "plain text with newline"),
    ],
)
def test_summary_from_markdown(md: str | None, expected: str) -> None:
    out = mapper.summary_from_markdown(md)
    assert out == expected
    assert len(out) <= mapper.SUMMARY_MAX_CHARS


def test_timezone_prefers_city_then_settings(clean_event: Event) -> None:
    assert mapper.event_timezone(clean_event) == settings.TIME_ZONE
    from django.contrib.gis.geos import Point

    from geo.models import City

    city = City.objects.create(
        name="Wien",
        ascii_name="Wien",
        country="Nowhere",
        city_id=1,
        location=Point(16.37, 48.21, srid=4326),
        timezone="Europe/Vienna",
    )
    clean_event.city = city
    assert mapper.event_timezone(clean_event) == "Europe/Vienna"


def test_map_event_basic_fields_and_venue(clean_event: Event) -> None:
    from django.contrib.gis.geos import Point

    from geo.models import City

    city = City.objects.create(
        name="Wien",
        ascii_name="Wien",
        country="Nowhere",
        iso2="at",
        city_id=2,
        location=Point(16.37, 48.21, srid=4326),
    )
    clean_event.description = "Great **night**. Bring friends."
    clean_event.address = "Stephansplatz 1, 1010 Wien"
    clean_event.city = city
    clean_event.save()
    clean_event.ticket_tiers.all().delete()  # save() with no tiers re-triggers the default-tier signal
    _tier(clean_event, "GA")
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    r = mapped.remote
    assert r.name == clean_event.name and r.start == clean_event.start and r.end == clean_event.end
    assert r.summary == "Great night."
    assert "<strong>night</strong>" in r.description_html
    assert r.currency == "EUR" and r.status == "draft" and r.is_virtual is False
    assert r.venue is not None and r.venue.address == "Stephansplatz 1, 1010 Wien" and r.venue.name == clean_event.name
    assert r.venue.country == "AT"
    assert r.ticket_classes == []
    assert [m.remote.name for m in mapped.tiers] == ["GA"]
    assert [e.code for e in mapped.report] == [IntegrationErrorCode.IMAGE_MISSING]


@pytest.mark.parametrize(
    ("visibility", "listed"),
    [(Event.Visibility.PUBLIC, True), (Event.Visibility.UNLISTED, False), (Event.Visibility.PRIVATE, False)],
)
def test_listed_follows_revel_visibility(clean_event: Event, visibility: str, listed: bool) -> None:
    clean_event.visibility = visibility
    clean_event.save()
    clean_event.ticket_tiers.all().delete()  # save() with no tiers re-triggers the default-tier signal
    _tier(clean_event, "GA")
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert mapped.remote.listed is listed


def test_virtual_event_has_no_venue(clean_event: Event) -> None:
    clean_event.is_virtual = True
    clean_event.save()
    _tier(clean_event, "GA")
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert mapped.remote.is_virtual is True and mapped.remote.venue is None


def test_tier_skip_rules(clean_event: Event) -> None:
    mt = MembershipTier.objects.create(organization=clean_event.organization, name="Gold")
    _tier(clean_event, "PWYC", price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("1"))
    members = _tier(clean_event, "Members")
    members.restricted_to_membership_tiers.add(mt)
    day = MembershipTier.objects.create(
        organization=clean_event.organization, name="Day", kind=MembershipTier.Kind.TEMPORARY
    )
    _tier(clean_event, "Grants", max_tickets_per_user=1, grants_membership_tier=day)
    seated = _tier(clean_event, "Seated")
    # BEST_AVAILABLE requires a sector at the model-validation level; the mapper only cares
    # about the field value, so set it directly via the queryset to skip full_clean().
    TicketTier.objects.filter(pk=seated.pk).update(seat_assignment_mode=TicketTier.SeatAssignmentMode.BEST_AVAILABLE)
    _tier(clean_event, "Door", payment_method=TicketTier.PaymentMethod.AT_THE_DOOR)
    _tier(clean_event, "Unlimited", total_quantity=None)
    _tier(clean_event, "USD", currency="USD")
    _tier(clean_event, "OK")
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert [m.remote.name for m in mapped.tiers] == ["OK"]
    codes = {e.tier_name: e.code for e in mapped.report if e.scope == "tier"}
    assert codes == {
        "PWYC": IntegrationErrorCode.TIER_VARIABLE_PRICE,
        "Members": IntegrationErrorCode.TIER_MEMBERS_ONLY,
        "Grants": IntegrationErrorCode.TIER_GRANTS_MEMBERSHIP,
        "Seated": IntegrationErrorCode.TIER_SEATED,
        "Door": IntegrationErrorCode.TIER_OFFLINE_PAYMENT,
        "Unlimited": IntegrationErrorCode.TIER_NO_CAPACITY,
        "USD": IntegrationErrorCode.TIER_CURRENCY_MISMATCH,
    }
    assert all(e.tier_id is not None for e in mapped.report if e.scope == "tier")


@pytest.mark.parametrize(
    "purchasable_by",
    [
        TicketTier.PurchasableBy.MEMBERS,
        TicketTier.PurchasableBy.INVITED,
        TicketTier.PurchasableBy.INVITED_AND_MEMBERS,
        TicketTier.PurchasableBy.NON_MEMBERS,
    ],
)
def test_purchase_restricted_tiers_are_skipped(clean_event: Event, purchasable_by: TicketTier.PurchasableBy) -> None:
    """The platform cannot check membership or invitations, so only PUBLIC tiers are listed (#1332)."""
    _tier(clean_event, "Restricted", purchasable_by=purchasable_by)
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert mapped.tiers == []
    assert [e.code for e in mapped.report if e.scope == "tier"] == [IntegrationErrorCode.TIER_PURCHASE_RESTRICTED]


def test_public_tier_is_mapped(clean_event: Event) -> None:
    _tier(clean_event, "Open", purchasable_by=TicketTier.PurchasableBy.PUBLIC)
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert [m.remote.name for m in mapped.tiers] == ["Open"]


def test_membership_codes_win_over_purchase_restricted(clean_event: Event) -> None:
    mt = MembershipTier.objects.create(organization=clean_event.organization, name="Gold")
    members = _tier(clean_event, "Members", purchasable_by=TicketTier.PurchasableBy.MEMBERS)
    members.restricted_to_membership_tiers.add(mt)
    day = MembershipTier.objects.create(
        organization=clean_event.organization, name="Day", kind=MembershipTier.Kind.TEMPORARY
    )
    _tier(
        clean_event,
        "Grants",
        max_tickets_per_user=1,
        grants_membership_tier=day,
        purchasable_by=TicketTier.PurchasableBy.NON_MEMBERS,
    )
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    codes = {e.tier_name: e.code for e in mapped.report if e.scope == "tier"}
    assert codes == {
        "Members": IntegrationErrorCode.TIER_MEMBERS_ONLY,
        "Grants": IntegrationErrorCode.TIER_GRANTS_MEMBERSHIP,
    }


def test_public_granting_tier_reports_grants_membership(clean_event: Event) -> None:
    day = MembershipTier.objects.create(
        organization=clean_event.organization, name="Day", kind=MembershipTier.Kind.TEMPORARY
    )
    _tier(clean_event, "Grants", max_tickets_per_user=1, grants_membership_tier=day)
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert mapped.tiers == []
    assert [e.code for e in mapped.report if e.scope == "tier"] == [IntegrationErrorCode.TIER_GRANTS_MEMBERSHIP]


def test_members_only_wins_over_grants_membership(clean_event: Event) -> None:
    mt = MembershipTier.objects.create(organization=clean_event.organization, name="Gold")
    day = MembershipTier.objects.create(
        organization=clean_event.organization, name="Day", kind=MembershipTier.Kind.TEMPORARY
    )
    both = _tier(clean_event, "Both", max_tickets_per_user=1, grants_membership_tier=day)
    both.restricted_to_membership_tiers.add(mt)
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert [e.code for e in mapped.report if e.scope == "tier"] == [IntegrationErrorCode.TIER_MEMBERS_ONLY]


def test_unlimited_tier_uses_max_attendees(clean_event: Event) -> None:
    clean_event.max_attendees = 250
    clean_event.save()
    _tier(clean_event, "Unlimited", total_quantity=None)
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert mapped.tiers[0].remote.quantity_total == 250


@pytest.mark.parametrize(
    ("capacity", "total_quantity", "expected"),
    [(50, 100, 50), (50, 20, 20), (0, 100, 100)],
)
def test_tier_quantity_is_not_above_the_event_capacity(
    clean_event: Event, capacity: int, total_quantity: int, expected: int
) -> None:
    """A tier's own quantity is capped by the effective capacity, as in the Revel checkout (#2115)."""
    clean_event.max_attendees = capacity
    clean_event.save()
    _tier(clean_event, "Capped", total_quantity=total_quantity)
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert [m.remote.quantity_total for m in mapped.tiers] == [expected]


@pytest.mark.parametrize("max_attendees", [250, 0])
def test_unlimited_tier_respects_the_venue_capacity(clean_event: Event, max_attendees: int) -> None:
    """The quantity is the effective capacity, as in the Revel checkout (#2042)."""
    clean_event.venue = Venue.objects.create(organization=clean_event.organization, name="Hall", capacity=100)
    clean_event.max_attendees = max_attendees
    clean_event.save()
    _tier(clean_event, "Unlimited", total_quantity=None)
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert [m.remote.quantity_total for m in mapped.tiers] == [100]
    assert mapped.no_capacity == {}


def test_the_venue_capacity_costs_no_query_per_tier(clean_event: Event) -> None:
    clean_event.venue = Venue.objects.create(organization=clean_event.organization, name="Hall", capacity=100)
    clean_event.save()

    def queries() -> int:
        event = Event.objects.get(pk=clean_event.pk)
        with CaptureQueriesContext(connection) as ctx:
            mapper.map_event(event, remote_paused={}, remote_tier_ids={})
        return len(ctx)

    _tier(clean_event, "A", total_quantity=None)
    one_tier = queries()
    for name in ("B", "C"):
        _tier(clean_event, name, total_quantity=None)
    assert queries() == one_tier


def test_hidden_and_free_and_remote_ids(clean_event: Event) -> None:
    unlisted = _tier(clean_event, "Unlisted", visibility=TicketTier.Visibility.UNLISTED)
    _tier(clean_event, "Paused", sales_paused=True)
    remote_paused = _tier(clean_event, "RemotePaused")
    free = _tier(clean_event, "Free", price=Decimal("0"), payment_method=TicketTier.PaymentMethod.FREE)
    mapped = mapper.map_event(
        clean_event,
        remote_paused={remote_paused.id: True},
        remote_tier_ids={free.id: "tc-9"},
    )
    by_name = {m.remote.name: m.remote for m in mapped.tiers}
    assert by_name["Unlisted"].hidden and by_name["Paused"].hidden and by_name["RemotePaused"].hidden
    assert by_name["Free"].hidden is False and by_name["Free"].is_free is True and by_name["Free"].remote_id == "tc-9"
    assert by_name["Unlisted"].remote_id is None
    assert unlisted.id in {m.tier.id for m in mapped.tiers}


def test_currency_majority_ties_break_toward_first_tier(clean_event: Event) -> None:
    _tier(clean_event, "A", currency="USD", display_order=0)
    _tier(clean_event, "B", currency="EUR", display_order=1)
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert mapped.remote.currency == "USD"
    assert [e.tier_name for e in mapped.report if e.code == IntegrationErrorCode.TIER_CURRENCY_MISMATCH] == ["B"]


def test_currency_majority_ignores_tiers_that_are_skipped_anyway(clean_event: Event) -> None:
    """Two offline USD tiers must not elect USD and starve the one listable EUR tier.

    Counting tiers that fail another rule can pick a currency no survivor uses, so the event maps
    to zero remote classes even though one tier was perfectly listable.
    """
    _tier(clean_event, "Door A", currency="USD", payment_method=TicketTier.PaymentMethod.AT_THE_DOOR, display_order=0)
    _tier(clean_event, "Door B", currency="USD", payment_method=TicketTier.PaymentMethod.AT_THE_DOOR, display_order=1)
    _tier(clean_event, "Online", currency="EUR", display_order=2)

    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})

    assert mapped.remote.currency == "EUR"
    assert [m.tier.name for m in mapped.tiers] == ["Online"]
    assert not [e for e in mapped.report if e.code == IntegrationErrorCode.TIER_CURRENCY_MISMATCH]


def test_only_an_unknown_capacity_leaves_the_class_alone(clean_event: Event) -> None:
    """A tier with a second reason is skipped for that one."""
    clean_event.max_attendees = 0
    # Room for a group. ``save()`` would add the default tier again.
    Event.objects.filter(pk=clean_event.pk).update(max_tickets_per_user=None)
    _tier(clean_event, "Sized", currency="EUR", total_quantity=5)
    unsized = _tier(clean_event, "Unsized", currency="EUR", total_quantity=None)
    _tier(clean_event, "Dollar", currency="USD", total_quantity=None)
    _tier(clean_event, "Door", total_quantity=None, payment_method=TicketTier.PaymentMethod.AT_THE_DOOR)
    _tier(clean_event, "Group", total_quantity=None, people_per_ticket=2)

    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})

    assert mapped.no_capacity == {unsized.id: False}
    codes = {e.tier_name: e.code for e in mapped.report if e.scope == "tier"}
    assert codes == {
        "Unsized": IntegrationErrorCode.TIER_NO_CAPACITY,
        "Dollar": IntegrationErrorCode.TIER_CURRENCY_MISMATCH,
        "Door": IntegrationErrorCode.TIER_OFFLINE_PAYMENT,
        "Group": IntegrationErrorCode.TIER_GROUP,
    }


@pytest.mark.parametrize("on_platform", [True, False])
def test_classes_without_a_known_capacity_vote_for_the_currency(clean_event: Event, on_platform: bool) -> None:
    """A new tier in another currency does not outvote the classes that are on the platform."""
    clean_event.max_attendees = 0
    listed = [_tier(clean_event, name, currency="GBP", total_quantity=None) for name in ("A", "B")]
    _tier(clean_event, "New", currency="EUR", total_quantity=5)

    mapped = mapper.map_event(
        clean_event, remote_paused={}, remote_tier_ids={tier.id: tier.name for tier in listed} if on_platform else {}
    )

    assert mapped.remote.currency == ("GBP" if on_platform else "EUR")
    assert mapped.no_capacity == ({tier.id: False for tier in listed} if on_platform else {})


def test_tier_hidden_covers_visibility_pause_and_remote_pause(clean_event: Event) -> None:
    """The one rule both the push and the remote resume read."""
    tier = _tier(clean_event, "GA")
    assert mapper.tier_hidden(tier, False) is False
    assert mapper.tier_hidden(tier, True) is True
    tier.sales_paused = True
    assert mapper.tier_hidden(tier, False) is True
    assert mapper.tier_hidden(tier, False, paused_by_import=True) is False
    assert mapper.tier_hidden(tier, True, paused_by_import=True) is True
    tier.paused_by_tier_delete = True  # it was for members only until that membership tier was deleted
    assert mapper.tier_hidden(tier, False, paused_by_import=True) is True
    tier.sales_paused = False
    tier.visibility = TicketTier.Visibility.UNLISTED
    assert mapper.tier_hidden(tier, False) is True


def test_summary_ignores_truncation_marker() -> None:
    from common.sanitizers import MAX_RENDER_MARKDOWN_CHARS

    md = "# Heading only\n\n# " + "y" * MAX_RENDER_MARKDOWN_CHARS
    assert mapper.summary_from_markdown(md) == "Heading only"


def test_nearest_city_picks_closest_within_radius_only() -> None:
    """Returns the closest city inside ``max_km`` and nothing beyond it (geodesic metres).

    One degree of latitude is ~111 km, so 0.4° (~44 km) is inside the 50 km default radius and
    0.5° (~56 km) is outside it. Mid-Atlantic so the cities seeded by geo migrations can't interfere.
    """
    from django.contrib.gis.geos import Point

    from geo.models import City

    lat, lon = 0.0, -30.0
    # Far outranks Near on the manager's default -population ordering, so only an explicit
    # distance ordering returns Near.
    near = City.objects.create(
        name="Near",
        ascii_name="Near",
        country="Nowhere",
        city_id=101,
        population=100,
        location=Point(lon, lat + 0.1, srid=4326),
    )
    City.objects.create(
        name="Far",
        ascii_name="Far",
        country="Nowhere",
        city_id=102,
        population=1000,
        location=Point(lon, lat + 0.3, srid=4326),
    )

    assert mapper.nearest_city(lat, lon) == near
    assert mapper.nearest_city(lat - 0.3, lon) == near  # 0.4° (~44 km) from Near
    assert mapper.nearest_city(lat - 0.4, lon) is None  # 0.5° (~56 km) from Near


def test_group_tier_is_skipped_with_its_own_code(clean_event: Event) -> None:
    Event.objects.filter(pk=clean_event.pk).update(max_tickets_per_user=None)  # the default cap of 1 refuses a group
    clean_event.refresh_from_db()
    _tier(clean_event, "Table of 4", people_per_ticket=4, total_quantity=20)
    _tier(clean_event, "OK")
    mapped = mapper.map_event(clean_event, remote_paused={}, remote_tier_ids={})
    assert [m.remote.name for m in mapped.tiers] == ["OK"]
    assert {e.tier_name: e.code for e in mapped.report if e.scope == "tier"} == {
        "Table of 4": IntegrationErrorCode.TIER_GROUP
    }
