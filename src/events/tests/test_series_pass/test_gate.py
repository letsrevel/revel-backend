"""Tests for the series pass enable-time coverage gate (events/service/series_pass_admin_service.py)."""

import typing as t
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError

from events.exceptions import SeriesPassCoverageError
from events.models import Event, EventSeries, OrganizationQuestionnaire, SeriesPass, SeriesPassTierLink, TicketTier
from events.service import series_pass_service

pytestmark = pytest.mark.django_db


def test_event_from_different_series_rejected(event_series: EventSeries, foreign_event: Event) -> None:
    """An event belonging to a different series fails the coverage gate."""
    with pytest.raises(SeriesPassCoverageError, match="does not belong to this series") as exc_info:
        series_pass_service.validate_events_coverable(event_series, [foreign_event])
    assert foreign_event.name not in str(exc_info.value)


def test_admission_questionnaire_on_series_allowed(
    event_series: EventSeries, event: Event, org_questionnaire: OrganizationQuestionnaire
) -> None:
    """A questionnaire-gated series can have passes: purchase enforces the questionnaire."""
    org_questionnaire.event_series.add(event_series)
    series_pass_service.validate_events_coverable(event_series, [event])


def test_tier_from_another_event_rejected(series_pass: SeriesPass, event: Event, other_event_tier: TicketTier) -> None:
    """Linking a tier that belongs to a different event bubbles the model clean() ValidationError."""
    with pytest.raises(ValidationError):
        series_pass_service.add_tier_links(series_pass, [{"event_id": event.id, "tier_id": other_event_tier.id}])


def test_nonexistent_event_id_rejected(series_pass: SeriesPass, ticket_tier: TicketTier) -> None:
    """A random, nonexistent event id is rejected with a clear coverage error (not a 500).

    ``add_tier_links`` used to resolve events via a plain ``pk__in`` filter that
    silently drops unknown ids, so a bogus id never reached the coverage gate at all.
    """
    with pytest.raises(SeriesPassCoverageError, match="do not exist"):
        series_pass_service.add_tier_links(series_pass, [{"event_id": uuid4(), "tier_id": ticket_tier.id}])


def test_currency_mismatch_rejected(series_pass: SeriesPass, event: Event) -> None:
    """Linking a tier whose currency differs from the pass's currency bubbles the model ValidationError."""
    mismatched_tier = TicketTier.objects.create(
        event=event,
        name="USD Tier",
        price=Decimal("10.00"),
        currency="USD",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )
    with pytest.raises(ValidationError):
        series_pass_service.add_tier_links(series_pass, [{"event_id": event.id, "tier_id": mismatched_tier.id}])


# ---- add_tier_links: idempotency (F3) ----


def test_relink_same_tier_is_idempotent_noop(
    series_pass: SeriesPass, event: Event, ticket_tier: TicketTier, django_capture_on_commit_callbacks: t.Any
) -> None:
    """Re-sending an already-linked (event, tier) pair is a silent no-op: no error,
    no new row, no materialization dispatch."""
    SeriesPassTierLink.objects.create(series_pass=series_pass, event=event, tier=ticket_tier)

    with (
        patch("events.service.series_pass_admin_service.materialize_series_pass_holders.delay") as mock_delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        created = series_pass_service.add_tier_links(series_pass, [{"event_id": event.id, "tier_id": ticket_tier.id}])

    assert created == []
    assert SeriesPassTierLink.objects.filter(series_pass=series_pass, event=event).count() == 1
    mock_delay.assert_not_called()


def test_relink_different_tier_rejected(series_pass: SeriesPass, event: Event, ticket_tier: TicketTier) -> None:
    """Re-covering an already-linked event with a DIFFERENT tier is rejected — silently
    repointing coverage could strand tickets already materialized under the old tier."""
    SeriesPassTierLink.objects.create(series_pass=series_pass, event=event, tier=ticket_tier)
    other_tier = TicketTier.objects.create(
        event=event,
        name="Other Tier For Same Event",
        price=Decimal("10.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )

    with pytest.raises(SeriesPassCoverageError, match="different tier"):
        series_pass_service.add_tier_links(series_pass, [{"event_id": event.id, "tier_id": other_tier.id}])
    assert SeriesPassTierLink.objects.get(series_pass=series_pass, event=event).tier_id == ticket_tier.id


def test_mixed_new_and_existing_links_only_new_created_and_dispatched(
    series_pass: SeriesPass,
    event: Event,
    ticket_tier: TicketTier,
    other_event: Event,
    other_event_tier: TicketTier,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A batch mixing an already-linked pair with a genuinely new one only creates
    (and dispatches materialization for) the new one."""
    SeriesPassTierLink.objects.create(series_pass=series_pass, event=event, tier=ticket_tier)

    with (
        patch("events.service.series_pass_admin_service.materialize_series_pass_holders.delay") as mock_delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        created = series_pass_service.add_tier_links(
            series_pass,
            [
                {"event_id": event.id, "tier_id": ticket_tier.id},
                {"event_id": other_event.id, "tier_id": other_event_tier.id},
            ],
        )

    assert [link.event_id for link in created] == [other_event.id]
    assert SeriesPassTierLink.objects.filter(series_pass=series_pass).count() == 2
    mock_delay.assert_called_once_with(str(series_pass.id), [str(other_event.id)])


def test_new_pair_twice_in_one_request_creates_one_link(
    series_pass: SeriesPass, event: Event, ticket_tier: TicketTier, django_capture_on_commit_callbacks: t.Any
) -> None:
    """A new (event, tier) pair repeated in one request is a no-op, as when the link existed before (#1660)."""
    pair: series_pass_service.TierLinkInput = {"event_id": event.id, "tier_id": ticket_tier.id}

    with (
        patch("events.service.series_pass_admin_service.materialize_series_pass_holders.delay") as mock_delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        created = series_pass_service.add_tier_links(series_pass, [pair, pair])

    assert [(link.event_id, link.tier_id) for link in created] == [(event.id, ticket_tier.id)]
    assert SeriesPassTierLink.objects.filter(series_pass=series_pass).count() == 1
    mock_delay.assert_called_once_with(str(series_pass.id), [str(event.id)])


def test_two_tiers_for_one_new_event_in_one_request_rejected(
    series_pass: SeriesPass, event: Event, ticket_tier: TicketTier
) -> None:
    """Two different tiers for one event are refused with the coverage error, also when both are new (#1660)."""
    other_tier = TicketTier.objects.create(
        event=event,
        name="Other Tier For Same Event",
        price=Decimal("10.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )

    with pytest.raises(SeriesPassCoverageError, match="different tier"):
        series_pass_service.add_tier_links(
            series_pass,
            [{"event_id": event.id, "tier_id": ticket_tier.id}, {"event_id": event.id, "tier_id": other_tier.id}],
        )
