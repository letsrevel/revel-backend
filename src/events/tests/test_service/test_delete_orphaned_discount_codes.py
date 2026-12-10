"""Deleting the only scope targets of a discount code deactivates it instead of making it org-wide (#1812)."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.exceptions import EventHasRSVPsError, EventHasTicketsError
from events.models import Event, EventRSVP, EventSeries, Organization, Ticket, TicketTier
from events.models.discount_code import DiscountCode
from events.service.event_series_service import delete_event_series
from events.service.event_update_service import delete_event
from events.service.ticket_tier_deletion_service import delete_ticket_tier

pytestmark = pytest.mark.django_db


def _code(
    organization: Organization,
    name: str,
    *,
    events: t.Sequence[Event] = (),
    series: t.Sequence[EventSeries] = (),
    tiers: t.Sequence[TicketTier] = (),
    is_active: bool = True,
) -> DiscountCode:
    code = DiscountCode.objects.create(
        code=name,
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
        is_active=is_active,
    )
    code.events.set(events)
    code.series.set(series)
    code.tiers.set(tiers)
    return code


def _assert_deactivated(code: DiscountCode) -> None:
    code.refresh_from_db()
    assert code.is_active is False
    assert not (code.events.exists() or code.series.exists() or code.tiers.exists())


@pytest.fixture
def other_event(organization: Organization) -> Event:
    return Event.objects.create(organization=organization, name="Other", slug="other-event", start=timezone.now())


class TestEventDelete:
    def test_code_scoped_only_to_the_event_is_deactivated(self, organization: Organization, event: Event) -> None:
        code = _code(organization, "ONLY", events=[event])

        delete_event(event)

        _assert_deactivated(code)

    def test_code_scoped_to_the_event_and_another_stays_active(
        self, organization: Organization, event: Event, other_event: Event
    ) -> None:
        code = _code(organization, "TWO", events=[event, other_event])

        delete_event(event)

        code.refresh_from_db()
        assert code.is_active is True
        assert list(code.events.all()) == [other_event]

    def test_code_scoped_only_to_a_tier_of_the_event_is_deactivated(
        self, organization: Organization, event: Event
    ) -> None:
        tier = TicketTier.objects.create(event=event, name="VIP", price=0)
        code = _code(organization, "TIER", tiers=[tier])

        delete_event(event)

        _assert_deactivated(code)

    def test_code_with_a_tier_of_another_event_stays_active(
        self, organization: Organization, event: Event, other_event: Event
    ) -> None:
        tier = TicketTier.objects.create(event=other_event, name="VIP", price=0)
        code = _code(organization, "MIX", events=[event], tiers=[tier])

        delete_event(event)

        code.refresh_from_db()
        assert code.is_active is True

    def test_code_with_a_series_scope_stays_active(
        self, organization: Organization, event: Event, event_series: EventSeries
    ) -> None:
        code = _code(organization, "EVSER", events=[event], series=[event_series])

        delete_event(event)

        code.refresh_from_db()
        assert code.is_active is True
        assert list(code.series.all()) == [event_series]

    def test_inactive_code_is_untouched(self, organization: Organization, event: Event) -> None:
        code = _code(organization, "OFF", events=[event], is_active=False)
        before = DiscountCode.objects.get(pk=code.pk).updated_at

        delete_event(event)

        code.refresh_from_db()
        assert code.is_active is False
        assert code.updated_at == before

    def test_deactivation_bumps_updated_at(self, organization: Organization, event: Event) -> None:
        code = _code(organization, "ETAG", events=[event])
        before = code.updated_at

        delete_event(event)

        code.refresh_from_db()
        assert code.updated_at > before

    def test_refused_delete_keeps_the_code_active(
        self, organization: Organization, event: Event, member_user: RevelUser
    ) -> None:
        tier = TicketTier.objects.filter(event=event).first() or TicketTier.objects.create(
            event=event, name="S", price=0
        )
        Ticket.objects.create(
            event=event, tier=tier, user=member_user, status=Ticket.TicketStatus.ACTIVE, guest_name="H"
        )
        code = _code(organization, "KEEP", events=[event])

        with pytest.raises(EventHasTicketsError):
            delete_event(event)

        code.refresh_from_db()
        assert code.is_active is True
        assert code.events.filter(pk=event.pk).exists()

    def test_rsvp_refused_delete_keeps_the_code_active(
        self, organization: Organization, event: Event, member_user: RevelUser
    ) -> None:
        Event.objects.filter(pk=event.pk).update(end=timezone.now() + timedelta(days=2))
        event.refresh_from_db()
        EventRSVP.objects.create(event=event, user=member_user, status=EventRSVP.RsvpStatus.YES)
        code = _code(organization, "KEEP2", events=[event])

        with pytest.raises(EventHasRSVPsError):
            delete_event(event)

        code.refresh_from_db()
        assert code.is_active is True


class TestSeriesDelete:
    def test_code_scoped_only_to_the_series_is_deactivated(
        self, organization: Organization, event_series: EventSeries
    ) -> None:
        code = _code(organization, "SER", series=[event_series])

        delete_event_series(event_series)

        _assert_deactivated(code)

    def test_code_linked_to_the_series_after_the_lock_read_is_deactivated(
        self, organization: Organization, event_series: EventSeries
    ) -> None:
        """A series is locked FOR NO KEY UPDATE, so a link to it can commit after the codes were read and locked."""
        code = _code(organization, "LATE", series=[event_series])

        # The read under the locks misses the code, as if its link committed just after it.
        with patch("events.service.event_series_service.codes_scoped_to", return_value=DiscountCode.objects.none()):
            delete_event_series(event_series)

        _assert_deactivated(code)

    def test_code_scoped_to_two_events_of_the_series_is_deactivated(
        self, organization: Organization, event_series: EventSeries, event: Event
    ) -> None:
        second = Event.objects.create(
            organization=organization, name="Second", slug="second", event_series=event_series, start=timezone.now()
        )
        code = _code(organization, "EVS", events=[event, second])

        delete_event_series(event_series)

        _assert_deactivated(code)

    def test_code_scoped_to_a_tier_of_a_series_event_is_deactivated(
        self, organization: Organization, event_series: EventSeries, event: Event
    ) -> None:
        tier = TicketTier.objects.create(event=event, name="VIP", price=0)
        code = _code(organization, "SERTIER", tiers=[tier])

        delete_event_series(event_series)

        _assert_deactivated(code)

    def test_code_with_an_event_outside_the_series_stays_active(
        self, organization: Organization, event_series: EventSeries, other_event: Event
    ) -> None:
        code = _code(organization, "OUT", series=[event_series], events=[other_event])

        delete_event_series(event_series)

        code.refresh_from_db()
        assert code.is_active is True

    def test_inactive_code_is_untouched(self, organization: Organization, event_series: EventSeries) -> None:
        code = _code(organization, "OFF", series=[event_series], is_active=False)

        delete_event_series(event_series)

        code.refresh_from_db()
        assert code.is_active is False

    def test_refused_delete_keeps_the_code_active(
        self, organization: Organization, event_series: EventSeries, event: Event, member_user: RevelUser
    ) -> None:
        tier = TicketTier.objects.filter(event=event).first() or TicketTier.objects.create(
            event=event, name="S", price=0
        )
        Ticket.objects.create(
            event=event, tier=tier, user=member_user, status=Ticket.TicketStatus.ACTIVE, guest_name="H"
        )
        code = _code(organization, "KEEP", series=[event_series])

        with pytest.raises(EventHasTicketsError):
            delete_event_series(event_series)

        code.refresh_from_db()
        assert code.is_active is True


class TestTierDelete:
    def test_code_scoped_only_to_the_tier_is_deactivated(self, organization: Organization, event: Event) -> None:
        tier = TicketTier.objects.create(event=event, name="VIP", price=0)
        code = _code(organization, "T1", tiers=[tier])

        delete_ticket_tier(tier)

        _assert_deactivated(code)

    def test_code_with_another_tier_stays_active(self, organization: Organization, event: Event) -> None:
        tier = TicketTier.objects.create(event=event, name="VIP", price=0)
        other = TicketTier.objects.create(event=event, name="GA", price=0)
        code = _code(organization, "T2", tiers=[tier, other])

        delete_ticket_tier(tier)

        code.refresh_from_db()
        assert code.is_active is True
        assert list(code.tiers.all()) == [other]

    def test_code_with_an_event_scope_stays_active(self, organization: Organization, event: Event) -> None:
        tier = TicketTier.objects.create(event=event, name="VIP", price=0)
        code = _code(organization, "T3", events=[event], tiers=[tier])

        delete_ticket_tier(tier)

        code.refresh_from_db()
        assert code.is_active is True

    def test_code_with_a_series_scope_stays_active(
        self, organization: Organization, event: Event, event_series: EventSeries
    ) -> None:
        tier = TicketTier.objects.create(event=event, name="VIP", price=0)
        code = _code(organization, "T5", tiers=[tier], series=[event_series])

        delete_ticket_tier(tier)

        code.refresh_from_db()
        assert code.is_active is True

    def test_inactive_code_is_untouched(self, organization: Organization, event: Event) -> None:
        tier = TicketTier.objects.create(event=event, name="VIP", price=0)
        code = _code(organization, "T4", tiers=[tier], is_active=False)

        delete_ticket_tier(tier)

        code.refresh_from_db()
        assert code.is_active is False

    def test_refused_delete_keeps_the_code_active(
        self, organization: Organization, event: Event, member_user: RevelUser
    ) -> None:
        tier = TicketTier.objects.create(event=event, name="VIP", price=0)
        Ticket.objects.create(
            event=event, tier=tier, user=member_user, status=Ticket.TicketStatus.ACTIVE, guest_name="H"
        )
        code = _code(organization, "T5", tiers=[tier])

        with pytest.raises(Exception):  # TicketTierHasTicketsError
            delete_ticket_tier(tier)

        code.refresh_from_db()
        assert code.is_active is True
