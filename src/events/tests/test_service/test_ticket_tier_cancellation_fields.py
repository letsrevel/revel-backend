"""Unit tests for tier admin endpoints accepting cancellation/refund-policy fields."""

import typing as t
from decimal import Decimal

import pytest

from events.models import Event, TicketTier
from events.schema import TicketTierCreateSchema, TicketTierUpdateSchema
from events.service import ticket_service

pytestmark = pytest.mark.django_db


def test_create_ticket_tier_persists_cancellation_fields(event: Event) -> None:
    """create_ticket_tier should persist allow_user_cancellation, cancellation_deadline_hours, and refund_policy."""
    payload = TicketTierCreateSchema.model_validate(
        {
            "name": "VIP",
            "price": Decimal("50"),
            "allow_user_cancellation": True,
            "cancellation_deadline_hours": 24,
            "refund_policy": {
                "tiers": [{"hours_before_event": 24, "refund_percentage": "50"}],
                "flat_fee": "0",
            },
        }
    )
    tier = ticket_service.create_ticket_tier(event=event, payload=payload)
    tier.refresh_from_db()
    assert tier.allow_user_cancellation is True
    assert tier.cancellation_deadline_hours == 24
    assert tier.refund_policy is not None
    assert tier.refund_policy["tiers"][0]["refund_percentage"] == "50"


def test_create_ticket_tier_appends_at_bottom(event: Event) -> None:
    """New tiers should append at the bottom of the list, not jump to the top (#514)."""
    first = ticket_service.create_ticket_tier(
        event=event, payload=TicketTierCreateSchema.model_validate({"name": "Append First", "price": Decimal("10")})
    )
    second = ticket_service.create_ticket_tier(
        event=event, payload=TicketTierCreateSchema.model_validate({"name": "Append Second", "price": Decimal("20")})
    )

    assert second.display_order > first.display_order
    ordered = list(TicketTier.objects.filter(event=event).values_list("name", flat=True))
    assert ordered.index("Append First") < ordered.index("Append Second")


def test_create_ticket_tier_respects_explicit_display_order(event: Event) -> None:
    """An explicit display_order is honoured instead of being overwritten by the append default (#514)."""
    tier = ticket_service.create_ticket_tier(
        event=event,
        payload=TicketTierCreateSchema.model_validate({"name": "Pinned", "price": Decimal("10"), "display_order": 0}),
    )
    assert tier.display_order == 0


def test_update_ticket_tier_clears_refund_policy(tier_factory: t.Callable[..., TicketTier]) -> None:
    """update_ticket_tier should clear refund_policy when explicitly set to None."""
    tier = tier_factory(
        refund_policy={
            "tiers": [{"hours_before_event": 0, "refund_percentage": "50"}],
            "flat_fee": "0",
        }
    )
    payload = TicketTierUpdateSchema.model_validate({"refund_policy": None})
    ticket_service.update_ticket_tier(tier=tier, payload=payload)
    tier.refresh_from_db()
    assert tier.refund_policy is None


# --- #1768: minute precision, with the hours column kept in step ---


def _create(event: Event, **fields: t.Any) -> TicketTier:
    payload = TicketTierCreateSchema.model_validate({"name": "Minutes", "price": Decimal("10"), **fields})
    tier = ticket_service.create_ticket_tier(event=event, payload=payload)
    tier.refresh_from_db()
    return tier


def test_create_with_minutes_derives_hours(event: Event) -> None:
    tier = _create(event, cancellation_deadline_minutes=1110)
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (1110, 18)


def test_create_with_hours_only_derives_minutes(event: Event) -> None:
    tier = _create(event, cancellation_deadline_hours=24)
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (1440, 24)


def test_create_with_both_lets_minutes_win(event: Event) -> None:
    tier = _create(event, cancellation_deadline_minutes=90, cancellation_deadline_hours=48)
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (90, 1)


def test_create_without_deadline_stays_null(event: Event) -> None:
    tier = _create(event)
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (None, None)


def test_create_stores_both_units_in_each_refund_bracket(event: Event) -> None:
    tier = _create(event, refund_policy={"tiers": [{"minutes_before_event": 90, "refund_percentage": "50"}]})
    assert tier.refund_policy is not None
    assert tier.refund_policy["tiers"][0]["minutes_before_event"] == 90
    assert tier.refund_policy["tiers"][0]["hours_before_event"] == 1


def test_update_with_minutes_derives_hours(tier_factory: t.Callable[..., TicketTier]) -> None:
    tier = tier_factory(cancellation_deadline_minutes=60, cancellation_deadline_hours=1)
    ticket_service.update_ticket_tier(
        tier=tier, payload=TicketTierUpdateSchema.model_validate({"cancellation_deadline_minutes": 150})
    )
    tier.refresh_from_db()
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (150, 2)


def test_update_with_hours_only_overwrites_a_stored_minutes_value(tier_factory: t.Callable[..., TicketTier]) -> None:
    """A stale minutes value must never shadow a fresh edit of the deprecated hours field."""
    tier = tier_factory(cancellation_deadline_minutes=90, cancellation_deadline_hours=1)
    ticket_service.update_ticket_tier(
        tier=tier, payload=TicketTierUpdateSchema.model_validate({"cancellation_deadline_hours": 5})
    )
    tier.refresh_from_db()
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (300, 5)


def test_update_with_both_lets_minutes_win(tier_factory: t.Callable[..., TicketTier]) -> None:
    tier = tier_factory()
    payload = TicketTierUpdateSchema.model_validate(
        {"cancellation_deadline_minutes": 125, "cancellation_deadline_hours": 40}
    )
    ticket_service.update_ticket_tier(tier=tier, payload=payload)
    tier.refresh_from_db()
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (125, 2)


def test_update_with_null_minutes_clears_both(tier_factory: t.Callable[..., TicketTier]) -> None:
    tier = tier_factory(cancellation_deadline_minutes=90, cancellation_deadline_hours=1)
    ticket_service.update_ticket_tier(
        tier=tier, payload=TicketTierUpdateSchema.model_validate({"cancellation_deadline_minutes": None})
    )
    tier.refresh_from_db()
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (None, None)


def test_update_without_deadline_keeps_both(tier_factory: t.Callable[..., TicketTier]) -> None:
    tier = tier_factory(cancellation_deadline_minutes=90, cancellation_deadline_hours=1)
    ticket_service.update_ticket_tier(tier=tier, payload=TicketTierUpdateSchema.model_validate({"name": "Renamed"}))
    tier.refresh_from_db()
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (90, 1)


def test_update_with_unchanged_hours_only_keeps_minute_precision(tier_factory: t.Callable[..., TicketTier]) -> None:
    """An hours-only client (the web form) re-sends hours on every save: equal to stored minutes // 60 = no edit."""
    tier = tier_factory(cancellation_deadline_minutes=90, cancellation_deadline_hours=1)
    payload = TicketTierUpdateSchema.model_validate({"cancellation_deadline_hours": 1, "name": "Renamed"})
    ticket_service.update_ticket_tier(tier=tier, payload=payload)
    tier.refresh_from_db()
    assert (tier.name, tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == ("Renamed", 90, 1)


def test_update_with_null_hours_only_clears_both(tier_factory: t.Callable[..., TicketTier]) -> None:
    tier = tier_factory(cancellation_deadline_minutes=90, cancellation_deadline_hours=1)
    ticket_service.update_ticket_tier(
        tier=tier, payload=TicketTierUpdateSchema.model_validate({"cancellation_deadline_hours": None})
    )
    tier.refresh_from_db()
    assert (tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours) == (None, None)
