"""Every writer of a series pass link applies the coverage gate, the Django admin included (#1617).

``SeriesPassTierLink.clean`` runs the per-event part of ``validate_events_coverable`` for a new link and for a link
whose event, tier or pass changes. An existing link is not checked again, so it stays saveable.
"""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.admin.sites import site
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, EventSeries, SeriesPass, SeriesPassTierLink, TicketTier
from events.tests.test_series_pass.covered_events import cover

pytestmark = pytest.mark.django_db


def _event_and_tier(series: EventSeries, slug: str, **fields: t.Any) -> tuple[Event, TicketTier]:
    """A coverable event (PUBLIC, OPEN, ticketed) and its FREE tier, with ``fields`` set after the create."""
    event = Event.objects.create(
        organization=series.organization,
        name=f"Event {slug}",
        slug=slug,
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        event_series=series,
        start=timezone.now() + timedelta(days=5),
        status=Event.EventStatus.OPEN,
        requires_ticket=True,
    )
    if fields:
        Event.objects.filter(pk=event.pk).update(**fields)
        event.refresh_from_db()
    tier = TicketTier.objects.create(
        event=event, name=f"Tier {slug}", price=Decimal("0.00"), payment_method=TicketTier.PaymentMethod.FREE
    )
    return event, tier


REFUSED = [
    pytest.param({"event_type": Event.EventType.PRIVATE}, "invitation-only or members-only", id="private"),
    pytest.param({"event_type": Event.EventType.MEMBERS_ONLY}, "invitation-only or members-only", id="members-only"),
    pytest.param({"status": Event.EventStatus.DRAFT}, "is not open", id="draft"),
    pytest.param({"status": Event.EventStatus.CLOSED}, "is not open", id="closed"),
    pytest.param({"status": Event.EventStatus.CANCELLED}, "is not open", id="cancelled"),
    pytest.param({"requires_ticket": False}, "does not require a ticket", id="rsvp-only"),
]


@pytest.mark.parametrize(("fields", "message"), REFUSED)
def test_a_new_link_to_an_event_outside_the_gate_is_refused(
    series_pass: SeriesPass, fields: dict[str, t.Any], message: str
) -> None:
    event, tier = _event_and_tier(series_pass.event_series, "refused", **fields)

    with pytest.raises(ValidationError) as exc:
        SeriesPassTierLink(series_pass=series_pass, event=event, tier=tier).full_clean()

    assert message in str(exc.value.message_dict["event"])


def test_a_new_link_to_a_coverable_event_is_accepted(series_pass: SeriesPass) -> None:
    event, tier = _event_and_tier(series_pass.event_series, "ok")

    SeriesPassTierLink(series_pass=series_pass, event=event, tier=tier).full_clean()


def test_a_pass_of_a_recurring_series_cannot_link(recurring_series: EventSeries) -> None:
    series_pass = SeriesPass.objects.create(
        event_series=recurring_series,
        name="Recurring pass",
        price=Decimal("0.00"),
        pro_rata_discount=Decimal("0.00"),
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    event, tier = _event_and_tier(recurring_series, "recurring")

    with pytest.raises(ValidationError) as exc:
        SeriesPassTierLink(series_pass=series_pass, event=event, tier=tier).full_clean()

    assert "recurring series" in str(exc.value.message_dict["event"])


def test_an_existing_link_stays_saveable_after_its_event_leaves_the_gate(series_pass: SeriesPass) -> None:
    """A covered event can close or be cancelled (D1); a re-save of its link (admin inlines re-clean rows) works."""
    event, _tier = cover(series_pass, "later-closed", days=5, status=Event.EventStatus.CLOSED)
    link = SeriesPassTierLink.objects.get(event=event)

    link.full_clean()


def test_a_link_moved_to_an_event_outside_the_gate_is_refused(series_pass: SeriesPass) -> None:
    _event, _tier = cover(series_pass, "first", days=5)
    link = SeriesPassTierLink.objects.get(event=_event)
    private, private_tier = _event_and_tier(series_pass.event_series, "moved", event_type=Event.EventType.PRIVATE)
    link.event, link.tier = private, private_tier

    with pytest.raises(ValidationError) as exc:
        link.full_clean()

    assert "event" in exc.value.message_dict


def test_the_admin_link_add_form_refuses_an_event_outside_the_gate(
    rf: t.Any, superuser: RevelUser, series_pass: SeriesPass
) -> None:
    event, tier = _event_and_tier(series_pass.event_series, "admin-private", event_type=Event.EventType.MEMBERS_ONLY)
    request = rf.get("/")
    request.user = superuser
    form_class = site._registry[SeriesPassTierLink].get_form(request, None)

    form = form_class(data={"series_pass": series_pass.pk, "event": event.pk, "tier": tier.pk})

    assert not form.is_valid()
    assert "event" in form.errors
    assert not SeriesPassTierLink.objects.filter(event=event).exists()


def test_a_loaded_link_whose_row_was_deleted_is_checked_as_new(series_pass: SeriesPass) -> None:
    """A save of a loaded link whose row is gone INSERTs it again, so the gate applies."""
    event, _tier = cover(series_pass, "deleted-row", days=5)
    link = SeriesPassTierLink.objects.get(event=event)
    SeriesPassTierLink.objects.filter(pk=link.pk).delete()
    Event.objects.filter(pk=event.pk).update(status=Event.EventStatus.CLOSED)
    link.event.refresh_from_db()

    with pytest.raises(ValidationError) as exc:
        link.full_clean()

    assert "is not open" in str(exc.value.message_dict["event"])
