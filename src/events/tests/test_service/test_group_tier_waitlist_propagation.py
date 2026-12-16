"""A series template cannot open the waitlist on an occurrence that has a group tier (#1770)."""

import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from freezegun import freeze_time

from events.models import EventSeries, TicketTier
from events.service import recurrence_service
from events.service.recurrence_service import PropagateScope

pytestmark = pytest.mark.django_db


@freeze_time("2026-04-06 10:00:00")
@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_propagating_waitlist_open_is_refused_for_an_occurrence_with_a_group_tier(
    mock_notify: t.Any, active_series: EventSeries
) -> None:
    """Propagation saves each occurrence, so ``clean()`` runs and the whole batch rolls back."""
    created = recurrence_service.generate_series_events(active_series)
    group_event, other_event = created[1], created[2]  # created[0] starts before the frozen now
    type(group_event).objects.filter(pk=group_event.pk).update(max_tickets_per_user=None)
    TicketTier.objects.create(
        event=group_event,
        name="G",
        price=Decimal("10.00"),
        payment_method=TicketTier.PaymentMethod.OFFLINE,
        people_per_ticket=4,
        total_quantity=20,
    )

    with pytest.raises(ValidationError) as exc_info:
        recurrence_service.propagate_template_changes(
            series=active_series, changed_fields={"waitlist_open": True}, scope=PropagateScope.ALL_FUTURE
        )

    assert "Waitlists are not supported yet" in str(exc_info.value)
    group_event.refresh_from_db()
    other_event.refresh_from_db()
    assert group_event.waitlist_open is False
    assert other_event.waitlist_open is False  # all-or-nothing: the clean occurrence is not left half-updated
