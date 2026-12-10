"""The Django admin refuses to delete an upcoming event, or its series, with a YES or MAYBE RSVP (#1817)."""

import html
import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.admin.models import DELETION, LogEntry
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.admin.event import EventAdmin, EventSeriesAdmin
from events.models import Event, EventRSVP, EventSeries
from events.service.sold_ticket_guard import EVENT_HAS_RSVPS_MESSAGE, SERIES_HAS_RSVPS_MESSAGE

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


@pytest.fixture
def upcoming(event: Event, event_series: EventSeries) -> Event:
    Event.objects.filter(pk=event.pk).update(
        event_series=event_series, start=timezone.now() + timedelta(days=1), end=timezone.now() + timedelta(days=2)
    )
    event.refresh_from_db()
    return event


def _delete(client: Client, model: str, pk: t.Any) -> t.Any:
    return client.post(reverse(f"admin:events_{model}_delete", args=[pk]), {"post": "yes"})


@pytest.mark.parametrize("via", ["delete_view", "delete_selected"])
@pytest.mark.parametrize(
    ("model", "attr", "message"),
    [
        ("event", "pk", EVENT_HAS_RSVPS_MESSAGE),
        ("eventseries", "event_series_id", SERIES_HAS_RSVPS_MESSAGE),
    ],
)
def test_delete_page_lists_an_upcoming_event_with_a_maybe_rsvp_as_protected(
    admin_client: Client, upcoming: Event, member_user: RevelUser, model: str, attr: str, message: t.Any, via: str
) -> None:
    EventRSVP.objects.create(event=upcoming, user=member_user, status=EventRSVP.RsvpStatus.MAYBE)
    pk = getattr(upcoming, attr)

    if via == "delete_view":
        response = _delete(admin_client, model, pk)
    else:
        data = {"action": "delete_selected", "_selected_action": [str(pk)], "post": "yes"}
        response = admin_client.post(reverse(f"admin:events_{model}_changelist"), data, follow=True)

    assert html.escape(str(message)) in response.content.decode()
    assert Event.objects.filter(pk=upcoming.pk).exists()
    assert EventRSVP.objects.filter(event=upcoming).exists()


@pytest.mark.parametrize(
    ("model", "admin_cls", "attr"),
    [("event", EventAdmin, "pk"), ("eventseries", EventSeriesAdmin, "event_series_id")],
)
def test_rsvp_after_the_confirmation_page_still_refuses_the_delete(
    admin_client: Client, upcoming: Event, member_user: RevelUser, model: str, admin_cls: t.Any, attr: str
) -> None:
    """An RSVP that commits after the protected check: 403, and the deletion LogEntry rolls back."""
    EventRSVP.objects.create(event=upcoming, user=member_user, status=EventRSVP.RsvpStatus.YES)
    pk = getattr(upcoming, attr)
    with patch.object(admin_cls, "get_deleted_objects", return_value=([], {}, set(), [])):
        response = _delete(admin_client, model, pk)

    assert response.status_code == 403
    assert Event.objects.filter(pk=upcoming.pk).exists()
    assert not LogEntry.objects.filter(object_id=str(pk), action_flag=DELETION).exists()


def test_a_no_rsvp_does_not_block_the_admin_delete(
    admin_client: Client, upcoming: Event, member_user: RevelUser
) -> None:
    EventRSVP.objects.create(event=upcoming, user=member_user, status=EventRSVP.RsvpStatus.NO)

    response = _delete(admin_client, "event", upcoming.pk)

    assert response.status_code == 302
    assert not Event.objects.filter(pk=upcoming.pk).exists()
