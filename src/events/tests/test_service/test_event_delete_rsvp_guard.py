"""An upcoming event with a YES or MAYBE RSVP cannot be deleted (#1817); a held series pass message (#1815)."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.exceptions import EventHasRSVPsError, SeriesPassHasHoldersError
from events.models import Event, EventRSVP, EventSeries, HeldSeriesPass, Organization, SeriesPass, TicketTier
from events.service.event_series_service import delete_event_series
from events.service.event_update_service import delete_event

pytestmark = pytest.mark.django_db

Status = EventRSVP.RsvpStatus


def _upcoming(event: Event) -> Event:
    Event.objects.filter(pk=event.pk).update(
        start=timezone.now() + timedelta(days=1), end=timezone.now() + timedelta(days=2)
    )
    event.refresh_from_db()
    return event


def _past(event: Event) -> Event:
    Event.objects.filter(pk=event.pk).update(
        start=timezone.now() - timedelta(days=2), end=timezone.now() - timedelta(days=1)
    )
    event.refresh_from_db()
    return event


@pytest.fixture
def organization_owner_client(organization_owner_user: RevelUser) -> Client:
    refresh = RefreshToken.for_user(organization_owner_user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def free_event(organization: Organization, event_series: EventSeries) -> Event:
    return Event.objects.create(
        organization=organization,
        name="Free",
        slug="free-in-series-2",
        event_series=event_series,
        start=timezone.now() + timedelta(days=5),
    )


class TestDeleteEventRSVPs:
    @pytest.mark.parametrize("status", [Status.YES, Status.MAYBE])
    def test_upcoming_event_with_yes_or_maybe_is_refused(
        self, event: Event, member_user: RevelUser, status: EventRSVP.RsvpStatus
    ) -> None:
        _upcoming(event)
        EventRSVP.objects.create(event=event, user=member_user, status=status)

        with pytest.raises(EventHasRSVPsError):
            delete_event(event)

        assert Event.objects.filter(pk=event.pk).exists()
        assert EventRSVP.objects.filter(event=event).exists()

    def test_upcoming_event_with_only_no_is_deleted(self, event: Event, member_user: RevelUser) -> None:
        _upcoming(event)
        EventRSVP.objects.create(event=event, user=member_user, status=Status.NO)

        delete_event(event)

        assert not Event.objects.filter(pk=event.pk).exists()

    def test_past_event_with_yes_is_deleted(self, event: Event, member_user: RevelUser) -> None:
        _past(event)
        EventRSVP.objects.create(event=event, user=member_user, status=Status.YES)

        delete_event(event)

        assert not Event.objects.filter(pk=event.pk).exists()


class TestDeleteSeriesRSVPs:
    def test_series_with_a_guarded_event_deletes_nothing(
        self, event_series: EventSeries, event: Event, free_event: Event, member_user: RevelUser
    ) -> None:
        _upcoming(event)
        rsvp = EventRSVP.objects.create(event=event, user=member_user, status=Status.YES)

        with pytest.raises(EventHasRSVPsError):
            delete_event_series(event_series)

        assert EventSeries.objects.filter(pk=event_series.pk).exists()
        assert Event.objects.filter(pk__in=[event.pk, free_event.pk]).count() == 2
        assert EventRSVP.objects.filter(pk=rsvp.pk).exists()

    def test_series_whose_only_yes_is_on_a_past_event_is_deleted(
        self, event_series: EventSeries, event: Event, member_user: RevelUser
    ) -> None:
        _past(event)
        EventRSVP.objects.create(event=event, user=member_user, status=Status.YES)

        delete_event_series(event_series)

        assert not EventSeries.objects.filter(pk=event_series.pk).exists()

    def test_held_pass_uses_the_new_message(self, event_series: EventSeries, member_user: RevelUser) -> None:
        series_pass = SeriesPass.objects.create(
            event_series=event_series,
            name="Season",
            price=Decimal("0.00"),
            pro_rata_discount=Decimal("6.00"),
            currency="EUR",
            payment_method=TicketTier.PaymentMethod.FREE,
        )
        HeldSeriesPass.objects.create(
            series_pass=series_pass,
            user=member_user,
            status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED,
            price_paid=series_pass.price,
        )

        with pytest.raises(SeriesPassHasHoldersError) as exc:
            delete_event_series(event_series)

        assert str(exc.value) == (
            "This series cannot be deleted because one of its series passes was held. Cancel its events instead."
        )


class TestDeleteRoutes:
    def test_delete_event_returns_409(
        self, organization_owner_client: Client, event: Event, member_user: RevelUser
    ) -> None:
        _upcoming(event)
        EventRSVP.objects.create(event=event, user=member_user, status=Status.YES)

        response = organization_owner_client.delete(reverse("api:delete_event", kwargs={"event_id": event.pk}))

        assert response.status_code == 409, response.content
        assert response.json()["detail"] == "This event has RSVPs and cannot be deleted. Cancel the event instead."

    def test_delete_series_returns_409(
        self, organization_owner_client: Client, event_series: EventSeries, event: Event, member_user: RevelUser
    ) -> None:
        _upcoming(event)
        EventRSVP.objects.create(event=event, user=member_user, status=Status.MAYBE)

        response = organization_owner_client.delete(
            reverse("api:delete_event_series", kwargs={"series_id": event_series.pk})
        )

        assert response.status_code == 409, response.content
        assert "upcoming events with RSVPs" in response.json()["detail"]
        assert EventSeries.objects.filter(pk=event_series.pk).exists()
