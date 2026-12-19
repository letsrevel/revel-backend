"""Check-in outside the window (#1959): a coded 400 with the window times, then ``force=true`` gets past it.

``force`` covers the check-in window ONLY. Event status, ticket status and the price rules still apply.
"""

import json
import typing as t
from datetime import timedelta

import pytest
from django.db import transaction
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models import RevelUser
from events.exceptions import CheckInWindowError
from events.models import Event, OrganizationMember, Ticket, TicketTier
from events.service import check_in_service
from events.tests.test_service.group_ticket_helpers import buy_group, make_event, make_tier

pytestmark = pytest.mark.django_db


def _post(client: Client, event: Event, code: t.Any, body: dict[str, t.Any] | None = None) -> t.Any:
    url = reverse("api:check_in_ticket", kwargs={"event_id": event.pk, "code": code})
    return client.post(url, data=json.dumps(body) if body is not None else None, content_type="application/json")


def _close_window_in_future(event: Event) -> None:
    now = timezone.now()
    event.check_in_starts_at = now + timedelta(hours=1)
    event.check_in_ends_at = now + timedelta(hours=2)
    event.save()


def _close_window_in_past(event: Event) -> None:
    now = timezone.now()
    event.check_in_starts_at = now - timedelta(hours=2)
    event.check_in_ends_at = now - timedelta(hours=1)
    event.save()


def test_not_open_returns_code_and_window(
    organization_owner_client: Client, event: Event, active_online_ticket: Ticket
) -> None:
    _close_window_in_future(event)

    response = _post(organization_owner_client, event, active_online_ticket.pk)

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "check_in_not_open"
    assert "Check-in is not open yet" in body["detail"]
    assert event.check_in_starts_at and event.check_in_ends_at
    assert body["opens_at"] == event.check_in_starts_at.isoformat().replace("+00:00", "Z")
    assert body["closes_at"] == event.check_in_ends_at.isoformat().replace("+00:00", "Z")
    assert body["tier_name"] is None


def test_closed_returns_code(organization_owner_client: Client, event: Event, active_online_ticket: Ticket) -> None:
    _close_window_in_past(event)

    response = _post(organization_owner_client, event, active_online_ticket.pk)

    assert response.status_code == 400
    assert response.json()["code"] == "check_in_closed"


def test_tier_window_names_the_tier(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier, active_online_ticket: Ticket
) -> None:
    event_ticket_tier.check_in_opens_offset = timedelta(hours=1)
    event_ticket_tier.check_in_closes_offset = timedelta(hours=2)
    event_ticket_tier.save()

    response = _post(organization_owner_client, event, active_online_ticket.pk)

    assert response.status_code == 400
    assert response.json()["tier_name"] == event_ticket_tier.name


def test_force_checks_in_outside_the_window_and_logs(
    organization_owner_client: Client,
    event: Event,
    active_online_ticket: Ticket,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    _close_window_in_past(event)

    # The log is an on_commit callback; pytest-django rolls the test transaction back, so run it by hand.
    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        response = _post(organization_owner_client, event, active_online_ticket.pk, {"force": True})

    assert response.status_code == 200, response.content
    active_online_ticket.refresh_from_db()
    assert active_online_ticket.status == Ticket.TicketStatus.CHECKED_IN
    overridden = [log for log in logs if log["event"] == "check_in_window_overridden"]
    assert len(overridden) == 1
    assert overridden[0]["ticket_id"] == str(active_online_ticket.pk)
    assert overridden[0]["checked_in_by_id"]
    assert overridden[0]["event_id"] == str(event.pk)


def test_override_log_is_dropped_when_the_request_rolls_back(
    event: Event,
    active_online_ticket: Ticket,
    organization_owner_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """ATOMIC_REQUESTS: a failure after the service returns rolls the check-in back, so no override is logged."""
    _close_window_in_past(event)

    class _Boom(Exception):
        pass

    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(_Boom), transaction.atomic():
            check_in_service.check_in_ticket(event, active_online_ticket.pk, organization_owner_user, force=True)
            raise _Boom

    active_online_ticket.refresh_from_db()
    assert active_online_ticket.status == Ticket.TicketStatus.ACTIVE
    assert not callbacks
    assert not [log for log in logs if log["event"] == "check_in_window_overridden"]


def test_force_inside_the_window_is_not_logged(
    organization_owner_client: Client,
    event: Event,
    active_online_ticket: Ticket,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        response = _post(organization_owner_client, event, active_online_ticket.pk, {"force": True})

    assert response.status_code == 200, response.content
    assert not [log for log in logs if log["event"] == "check_in_window_overridden"]


def test_force_false_still_refuses(
    organization_owner_client: Client, event: Event, active_online_ticket: Ticket
) -> None:
    _close_window_in_past(event)

    response = _post(organization_owner_client, event, active_online_ticket.pk, {"force": False})

    assert response.status_code == 400
    assert response.json()["code"] == "check_in_closed"


def test_force_does_not_skip_event_status(
    organization_owner_client: Client, event: Event, active_online_ticket: Ticket
) -> None:
    _close_window_in_past(event)
    event.status = Event.EventStatus.CLOSED
    event.save()

    response = _post(organization_owner_client, event, active_online_ticket.pk, {"force": True})

    assert response.status_code == 400
    assert "code" not in response.json()
    active_online_ticket.refresh_from_db()
    assert active_online_ticket.status == Ticket.TicketStatus.ACTIVE


def test_force_does_not_skip_cancelled_ticket(
    organization_owner_client: Client, event: Event, active_online_ticket: Ticket
) -> None:
    _close_window_in_past(event)
    active_online_ticket.status = Ticket.TicketStatus.CANCELLED
    active_online_ticket.save()

    response = _post(organization_owner_client, event, active_online_ticket.pk, {"force": True})

    assert response.status_code == 400
    assert "cancelled" in response.json()["detail"]


def test_force_does_not_skip_pending_payment(
    organization_owner_client: Client,
    event: Event,
    active_online_ticket: Ticket,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    _close_window_in_past(event)
    active_online_ticket.status = Ticket.TicketStatus.PENDING
    active_online_ticket.save()

    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        response = _post(organization_owner_client, event, active_online_ticket.pk, {"force": True})

    assert response.status_code == 400
    assert "code" not in response.json()
    active_online_ticket.refresh_from_db()
    assert active_online_ticket.status == Ticket.TicketStatus.PENDING
    assert not [log for log in logs if log["event"] == "check_in_window_overridden"]


def test_force_does_not_skip_price_rules(
    organization_owner_client: Client,
    event: Event,
    active_online_ticket: Ticket,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    _close_window_in_past(event)

    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        response = _post(organization_owner_client, event, active_online_ticket.pk, {"force": True, "price_paid": "5"})

    assert response.status_code == 400
    assert "Price paid is not allowed" in response.json()["detail"]
    active_online_ticket.refresh_from_db()
    assert active_online_ticket.status == Ticket.TicketStatus.ACTIVE
    assert not [log for log in logs if log["event"] == "check_in_window_overridden"]


def test_force_does_not_skip_already_checked_in(
    organization_owner_client: Client, event: Event, active_online_ticket: Ticket
) -> None:
    _close_window_in_past(event)
    assert _post(organization_owner_client, event, active_online_ticket.pk, {"force": True}).status_code == 200

    response = _post(organization_owner_client, event, active_online_ticket.pk, {"force": True})

    assert response.status_code == 400
    assert "already been checked in" in response.json()["detail"]


def test_force_with_member_code(
    organization_owner_client: Client,
    event: Event,
    event_ticket_tier: TicketTier,
    organization_membership: OrganizationMember,
) -> None:
    ticket = Ticket.objects.create(
        user=organization_membership.user, event=event, tier=event_ticket_tier, status=Ticket.TicketStatus.ACTIVE
    )
    _close_window_in_past(event)
    code = f"{OrganizationMember.QR_PREFIX}{organization_membership.pk}"

    refused = _post(organization_owner_client, event, code)
    forced = _post(organization_owner_client, event, code, {"force": True})

    assert refused.status_code == 400
    assert refused.json()["code"] == "check_in_closed"
    assert forced.status_code == 200, forced.content
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.CHECKED_IN


def test_force_checks_in_a_whole_group(
    organization: t.Any, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    event = make_event(organization)
    now = timezone.now()
    event.check_in_starts_at = now - timedelta(hours=2)
    event.check_in_ends_at = now - timedelta(hours=1)
    event.save()
    tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.FREE, price=0), member_user)
    lead = next(tk for tk in tickets if tk.group_id is None or tk.pk == tk.group_id)

    with pytest.raises(CheckInWindowError):
        check_in_service.check_in_ticket(event, lead.pk, organization_owner_user)
    check_in_service.check_in_ticket(event, lead.pk, organization_owner_user, force=True)

    assert set(Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).values_list("status", flat=True)) == {
        Ticket.TicketStatus.CHECKED_IN
    }
