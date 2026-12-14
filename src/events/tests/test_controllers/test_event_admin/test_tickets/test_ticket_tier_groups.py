"""Group tickets, tier rules and API (#1770): ``people_per_ticket`` > 1 sells one ticket for a group."""

import json
import typing as t
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.test.client import Client
from django.urls import reverse

from events.models import Event, EventSeries, MembershipTier, Organization, SeriesPass, SeriesPassTierLink, TicketTier
from events.utils.ticket_tier_groups import validate_group_tier

pytestmark = pytest.mark.django_db


@pytest.fixture
def event(event: Event) -> Event:
    """An event without the default cap of one ticket per user, which would refuse every group tier."""
    Event.objects.filter(pk=event.pk).update(max_tickets_per_user=None)
    event.refresh_from_db()
    return event


def _tier(event: Event, **kw: t.Any) -> TicketTier:
    defaults: dict[str, t.Any] = {
        "name": "Group",
        "price": Decimal("10.00"),
        "payment_method": TicketTier.PaymentMethod.OFFLINE,
    }
    defaults.update(kw)
    return TicketTier.objects.create(event=event, **defaults)


def _error_keys(tier: TicketTier) -> set[str]:
    with pytest.raises(ValidationError) as exc_info:
        validate_group_tier(tier)
    return set(exc_info.value.message_dict)


# --- model rules -----------------------------------------------------------------------------------------------


def test_single_ticket_tier_is_unaffected(event: Event) -> None:
    validate_group_tier(
        TicketTier(event=event, name="S", people_per_ticket=1, total_quantity=7, category_prices={"x": "1"})
    )  # N=1: none of the group rules run


def test_group_tier_saves_when_it_breaks_no_rule(event: Event) -> None:
    tier = _tier(event, people_per_ticket=4, total_quantity=20)
    tier.refresh_from_db()
    assert tier.people_per_ticket == 4
    assert tier.require_guest_names is False


def test_group_refuses_assigned_seating(event: Event) -> None:
    tier = TicketTier(
        event=event, name="G", people_per_ticket=2, seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE
    )
    assert _error_keys(tier) == {"people_per_ticket"}


def test_group_refuses_category_prices(event: Event) -> None:
    tier = TicketTier(event=event, name="G", people_per_ticket=2, category_prices={"x": "1"})
    assert _error_keys(tier) == {"people_per_ticket"}


def test_group_refuses_a_day_membership(event: Event, organization: Organization) -> None:
    granted = MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)
    tier = TicketTier(event=event, name="G", people_per_ticket=2, grants_membership_tier=granted)
    assert _error_keys(tier) == {"people_per_ticket"}


def test_group_refuses_a_series_pass_link(event: Event, event_series: EventSeries) -> None:
    tier = _tier(event, currency="EUR")
    series_pass = SeriesPass.objects.create(
        event_series=event_series,
        name="Pass",
        price=Decimal("5.00"),
        pro_rata_discount=Decimal("0.00"),
        currency="EUR",
        payment_method="offline",
    )
    SeriesPassTierLink.objects.bulk_create([SeriesPassTierLink(series_pass=series_pass, event=event, tier=tier)])
    tier.people_per_ticket = 2
    assert _error_keys(tier) == {"people_per_ticket"}


def test_group_total_quantity_must_be_a_multiple(event: Event) -> None:
    assert _error_keys(TicketTier(event=event, name="G", people_per_ticket=4, total_quantity=10)) == {"total_quantity"}
    validate_group_tier(TicketTier(event=event, name="G", people_per_ticket=4, total_quantity=12))
    validate_group_tier(TicketTier(event=event, name="G", people_per_ticket=4, total_quantity=None))


def test_group_size_cannot_exceed_the_event_cap(event: Event) -> None:
    event.max_tickets_per_user = 3
    event.save()
    assert _error_keys(TicketTier(event=event, name="G", people_per_ticket=4)) == {"people_per_ticket"}
    validate_group_tier(TicketTier(event=event, name="G", people_per_ticket=3))


def test_group_size_is_checked_against_the_committed_event_cap(event: Event) -> None:
    stale_event = Event.objects.get(pk=event.pk)
    Event.objects.filter(pk=event.pk).update(max_tickets_per_user=4)
    stale_event.refresh_from_db()
    Event.objects.filter(pk=event.pk).update(max_tickets_per_user=2)  # lowered after the tier loaded its event
    tier = TicketTier(event=stale_event, name="G", people_per_ticket=4)
    assert tier.event.max_tickets_per_user == 4

    assert _error_keys(tier) == {"people_per_ticket"}


def test_size_change_is_blocked_after_a_sale_in_both_directions(event: Event) -> None:
    group = _tier(event, name="Group", people_per_ticket=2, total_quantity=10)
    single = _tier(event, name="Single", total_quantity=10)
    TicketTier.objects.filter(pk__in=[group.pk, single.pk]).update(quantity_sold=2)

    group.people_per_ticket = 1
    single.people_per_ticket = 2
    assert _error_keys(group) == {"people_per_ticket"}
    assert _error_keys(single) == {"people_per_ticket"}


def test_size_change_is_allowed_while_nothing_is_sold(event: Event) -> None:
    tier = _tier(event, people_per_ticket=2, total_quantity=12)
    tier.people_per_ticket = 3
    tier.save()
    tier.people_per_ticket = 1
    tier.save()
    tier.refresh_from_db()
    assert tier.people_per_ticket == 1


def test_unchanged_size_edits_freely_after_a_sale(event: Event) -> None:
    tier = _tier(event, people_per_ticket=2, total_quantity=10)
    TicketTier.objects.filter(pk=tier.pk).update(quantity_sold=4)
    tier.refresh_from_db()
    tier.name = "Renamed"
    tier.save()


def test_series_pass_link_refuses_a_group_tier(event: Event, event_series: EventSeries) -> None:
    tier = _tier(event, currency="EUR", people_per_ticket=2)
    series_pass = SeriesPass.objects.create(
        event_series=event_series,
        name="Pass",
        price=Decimal("5.00"),
        pro_rata_discount=Decimal("0.00"),
        currency="EUR",
        payment_method="offline",
    )
    with pytest.raises(ValidationError) as exc_info:
        SeriesPassTierLink(series_pass=series_pass, event=event, tier=tier).full_clean()
    assert "tier" in exc_info.value.message_dict


def test_event_cap_below_a_group_tier_is_refused(event: Event) -> None:
    _tier(event, people_per_ticket=5)
    event.max_tickets_per_user = 4
    with pytest.raises(ValidationError) as exc_info:
        event.full_clean()
    assert "max_tickets_per_user" in exc_info.value.message_dict
    event.max_tickets_per_user = 5
    event.full_clean()


def test_event_cap_is_free_without_group_tiers(event: Event) -> None:
    _tier(event)
    event.max_tickets_per_user = 1
    event.full_clean()


# --- API -------------------------------------------------------------------------------------------------------


def _post(client: Client, event: Event, body: dict[str, t.Any]) -> t.Any:
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    return client.post(url, data=json.dumps(body), content_type="application/json")


def _put(client: Client, tier: TicketTier, body: dict[str, t.Any]) -> t.Any:
    url = reverse("api:update_ticket_tier", kwargs={"event_id": tier.event_id, "tier_id": tier.pk})
    return client.put(url, data=json.dumps(body), content_type="application/json")


def test_create_api_makes_a_group_tier_and_reads_it_back(organization_owner_client: Client, event: Event) -> None:
    response = _post(
        organization_owner_client,
        event,
        {
            "name": "Table of 4",
            "price": "40.00",
            "currency": "EUR",
            "payment_method": "offline",
            "total_quantity": 20,
            "people_per_ticket": 4,
            "require_guest_names": True,
        },
    )

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["people_per_ticket"] == 4
    assert body["require_guest_names"] is True
    assert body["groups_available"] == 5
    tier = TicketTier.objects.get(pk=body["id"])
    assert (tier.people_per_ticket, tier.require_guest_names) == (4, True)


def test_create_api_defaults_to_a_single_ticket(organization_owner_client: Client, event: Event) -> None:
    response = _post(
        organization_owner_client,
        event,
        {"name": "Plain", "price": "5.00", "currency": "EUR", "payment_method": "offline", "total_quantity": 7},
    )

    assert response.status_code == 200, response.content
    body = response.json()
    assert (body["people_per_ticket"], body["require_guest_names"], body["groups_available"]) == (1, False, 7)


def test_create_api_refuses_a_broken_group_rule_and_an_out_of_range_size(
    organization_owner_client: Client, event: Event
) -> None:
    base = {"name": "Bad", "price": "5.00", "currency": "EUR", "payment_method": "offline"}

    assert (
        _post(organization_owner_client, event, {**base, "people_per_ticket": 4, "total_quantity": 10}).status_code
        == 400
    )
    assert _post(organization_owner_client, event, {**base, "people_per_ticket": 21}).status_code == 422
    assert _post(organization_owner_client, event, {**base, "people_per_ticket": 0}).status_code == 422
    assert not TicketTier.objects.filter(event=event, name="Bad").exists()


def test_update_api_changes_the_size_until_the_first_sale(organization_owner_client: Client, event: Event) -> None:
    tier = _tier(event, total_quantity=12)

    assert _put(organization_owner_client, tier, {"people_per_ticket": 3}).status_code == 200
    tier.refresh_from_db()
    assert tier.people_per_ticket == 3

    TicketTier.objects.filter(pk=tier.pk).update(quantity_sold=3)
    assert _put(organization_owner_client, tier, {"people_per_ticket": 2}).status_code == 400
    tier.refresh_from_db()
    assert tier.people_per_ticket == 3


def test_update_api_keeps_the_group_fields_when_omitted_or_null(
    organization_owner_client: Client, event: Event
) -> None:
    tier = _tier(event, people_per_ticket=2, require_guest_names=True, total_quantity=10)

    assert _put(organization_owner_client, tier, {"name": "Renamed"}).status_code == 200
    assert (
        _put(organization_owner_client, tier, {"people_per_ticket": None, "require_guest_names": None}).status_code
        == 200
    )

    tier.refresh_from_db()
    assert (tier.people_per_ticket, tier.require_guest_names) == (2, True)


def test_update_api_refuses_a_total_quantity_that_splits_a_group(
    organization_owner_client: Client, event: Event
) -> None:
    tier = _tier(event, people_per_ticket=4, total_quantity=12)

    assert _put(organization_owner_client, tier, {"total_quantity": 10}).status_code == 400
    tier.refresh_from_db()
    assert tier.total_quantity == 12
