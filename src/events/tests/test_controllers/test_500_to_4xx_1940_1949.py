"""A far UTC offset in a body datetime and a huge refund bracket answer 422, never 500 (#1940, #1949)."""

import json
import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import Event, TicketTier
from events.utils.refund_policy import MAX_CANCELLATION_DEADLINE_MINUTES

pytestmark = pytest.mark.django_db

FAR_OFFSET = "2030-01-01T10:00:00+23:00"
OK_OFFSET = "2030-01-01T10:00:00+02:00"


def _send(client: Client, method: str, url: str, payload: dict[str, t.Any]) -> t.Any:
    return getattr(client, method)(url, data=json.dumps(payload), content_type="application/json")


@pytest.mark.parametrize(
    ("route", "method", "field"),
    [
        ("edit_event", "put", "start"),
        ("edit_event", "put", "rsvp_before"),
        ("create_ticket_tier", "post", "sales_start_at"),
        ("update_waitlist_settings", "patch", "waitlist_cutoff_date"),
    ],
)
def test_far_offset_in_event_admin_body_is_422(
    organization_owner_client: Client, event: Event, route: str, method: str, field: str
) -> None:
    """``+23:00`` is a valid ISO offset but Postgres cannot store it: 422 instead of a DB error."""
    url = reverse(f"api:{route}", kwargs={"event_id": event.pk})
    payload = {"name": "T", field: OK_OFFSET} if route == "create_ticket_tier" else {field: OK_OFFSET}
    if route == "edit_event":
        payload["name"] = event.name

    # Negative control: the same body with a normal offset is not refused for its datetime.
    assert _send(organization_owner_client, method, url, payload).status_code != 422

    payload[field] = FAR_OFFSET
    response = _send(organization_owner_client, method, url, payload)
    assert response.status_code == 422, response.content
    assert "UTC offset" in response.content.decode()


def test_far_offset_in_ticket_tier_update_is_422(organization_owner_client: Client, event: Event) -> None:
    tier = TicketTier.objects.create(event=event, name="GA")
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": tier.pk})
    assert _send(organization_owner_client, "put", url, {"name": "GA", "sales_end_at": OK_OFFSET}).status_code == 200
    response = _send(organization_owner_client, "put", url, {"name": "GA", "sales_end_at": FAR_OFFSET})
    assert response.status_code == 422, response.content


def _policy(**bracket: t.Any) -> dict[str, t.Any]:
    return {"tiers": [{"refund_percentage": 100, **bracket}], "flat_fee": "0"}


@pytest.mark.parametrize(
    "bracket",
    [
        {"minutes_before_event": MAX_CANCELLATION_DEADLINE_MINUTES + 1},
        {"hours_before_event": MAX_CANCELLATION_DEADLINE_MINUTES // 60 + 1},
        {"minutes_before_event": 10**15},
    ],
)
def test_huge_refund_bracket_is_422_on_tier_create(
    organization_owner_client: Client, event: Event, bracket: dict[str, int]
) -> None:
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    base = {"name": "GA", "payment_method": "offline", "price": "20", "allow_user_cancellation": True}

    accepted = _send(organization_owner_client, "post", url, {**base, "refund_policy": _policy(hours_before_event=24)})
    assert accepted.status_code == 200, accepted.content

    response = _send(organization_owner_client, "post", url, {**base, "refund_policy": _policy(**bracket)})
    assert response.status_code == 422, response.content


def test_refund_bracket_at_the_bound_is_accepted(organization_owner_client: Client, event: Event) -> None:
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    policy = _policy(minutes_before_event=MAX_CANCELLATION_DEADLINE_MINUTES)
    body = {"name": "GA", "payment_method": "offline", "price": "20", "refund_policy": policy}
    assert _send(organization_owner_client, "post", url, body).status_code == 200


def test_huge_refund_bracket_is_422_on_tier_update(organization_owner_client: Client, event: Event) -> None:
    tier = TicketTier.objects.create(event=event, name="GA")
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": tier.pk})
    response = _send(
        organization_owner_client,
        "put",
        url,
        {"name": "GA", "refund_policy": _policy(minutes_before_event=10**15)},
    )
    assert response.status_code == 422, response.content
