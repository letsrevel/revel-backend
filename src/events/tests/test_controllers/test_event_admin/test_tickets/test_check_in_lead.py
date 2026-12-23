"""Check-in opens ``check_in_lead_minutes`` before the start when no opening time is set (#1996)."""

import json
import typing as t
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier
from events.tasks import build_attendee_visibility_flags
from events.tests.test_admin.test_event_admin_lock_order_1618 import _change_post_data
from events.tests.test_controllers.test_event_admin.test_tickets.test_check_in_tier_window import _vienna
from events.utils import format_event_datetime

pytestmark = pytest.mark.django_db

HOUR = timedelta(hours=1)


@pytest.fixture
def future_event(event: Event) -> Event:
    """The generic event, moved to start in two days."""
    event.start = timezone.now() + timedelta(days=2)
    event.end = event.start + 4 * HOUR
    event.save()
    return event


def _put(client: Client, event: Event, payload: dict[str, t.Any]) -> t.Any:
    url = reverse("api:edit_event", kwargs={"event_id": event.pk})
    body = {"name": event.name, **payload}
    return client.put(url, data=json.dumps(body, default=datetime.isoformat), content_type="application/json")


def _create(client: Client, organization: Organization, payload: dict[str, t.Any]) -> t.Any:
    url = reverse("api:create_event", kwargs={"slug": organization.slug})
    start = timezone.now() + timedelta(days=2)
    body = {"name": "Lead event", "start": start, "end": start + 4 * HOUR} | {
        "event_type": "public",
        "visibility": "public",
        **payload,
    }
    return client.post(url, data=json.dumps(body, default=datetime.isoformat), content_type="application/json")


def _check_in(client: Client, event: Event, ticket: Ticket, force: bool = False) -> t.Any:
    url = reverse("api:check_in_ticket", kwargs={"event_id": event.pk, "code": ticket.pk})
    return client.post(url, data=json.dumps({"force": force}), content_type="application/json")


def _closes_only_tier(event: Event, offset: timedelta) -> TicketTier:
    return TicketTier.objects.create(event=event, name="Early birds", check_in_closes_offset=offset)


def _update(event: Event, **values: t.Any) -> None:
    """Write past validation, as an old row was written."""
    Event.objects.filter(pk=event.pk).update(**values)
    event.refresh_from_db()


# --- Order of the fallbacks ---


@pytest.mark.parametrize(
    "offset,explicit,lead,opens",
    [
        (-3 * HOUR, -2 * HOUR, 30, -3 * HOUR),
        (None, -2 * HOUR, 30, -2 * HOUR),
        (None, None, 30, -timedelta(minutes=30)),
        (None, None, None, -HOUR),  # default lead
    ],
)
def test_opening_order(
    future_event: Event,
    event_ticket_tier: TicketTier,
    offset: timedelta | None,
    explicit: timedelta | None,
    lead: int | None,
    opens: timedelta,
) -> None:
    future_event.check_in_starts_at = future_event.start + explicit if explicit else None
    if lead is not None:
        future_event.check_in_lead_minutes = lead
    future_event.save()
    event_ticket_tier.event = future_event
    event_ticket_tier.check_in_opens_offset = offset

    assert event_ticket_tier.effective_check_in_window()[0] == future_event.start + opens


@pytest.mark.parametrize("minutes_to_start,status", [(30, 200), (90, 400)])
def test_api_check_in_around_the_lead_opening(
    organization_owner_client: Client,
    event: Event,
    active_online_ticket: Ticket,
    minutes_to_start: int,
    status: int,
) -> None:
    event.start = timezone.now() + timedelta(minutes=minutes_to_start)
    event.end = event.start + 4 * HOUR
    event.save()

    response = _check_in(organization_owner_client, event, active_online_ticket)

    assert response.status_code == status, response.content
    if status == 400:
        assert response.json()["code"] == "check_in_not_open"
        assert datetime.fromisoformat(response.json()["opens_at"]) == event.start - HOUR


# --- Limits ---


@pytest.mark.parametrize("lead,status", [(0, 200), (1440, 200), (-1, 422), (1441, 422), (None, 422)])
def test_put_lead_limits(organization_owner_client: Client, future_event: Event, lead: int | None, status: int) -> None:
    response = _put(organization_owner_client, future_event, {"check_in_lead_minutes": lead})

    assert response.status_code == status, response.content
    future_event.refresh_from_db()
    assert future_event.check_in_lead_minutes == (lead if status == 200 else 60)


@pytest.mark.parametrize("lead,status", [(0, 200), (1440, 200), (-1, 422), (1441, 422)])
def test_create_lead_limits(
    organization_owner_client: Client, organization: Organization, lead: int, status: int
) -> None:
    response = _create(organization_owner_client, organization, {"check_in_lead_minutes": lead})

    assert response.status_code == status, response.content
    if status == 200:
        assert response.json()["check_in_lead_minutes"] == lead


def test_model_save_refuses_lead_over_the_maximum(future_event: Event) -> None:
    future_event.check_in_lead_minutes = 1441
    with pytest.raises(ValidationError) as exc:
        future_event.save()
    assert "check_in_lead_minutes" in exc.value.message_dict


def test_database_refuses_lead_over_the_maximum(future_event: Event) -> None:
    with pytest.raises(IntegrityError, match="event_check_in_lead_max"), transaction.atomic():
        Event.objects.filter(pk=future_event.pk).update(check_in_lead_minutes=1441)


def test_database_default_serves_inserts_without_the_column() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'events_event' AND column_name = 'check_in_lead_minutes'"
        )
        assert cursor.fetchone() == ("60",)


def test_put_without_the_field_keeps_the_stored_lead(organization_owner_client: Client, future_event: Event) -> None:
    _update(future_event, check_in_lead_minutes=120)

    response = _put(organization_owner_client, future_event, {"name": "Renamed"})

    assert response.status_code == 200, response.content
    assert response.json()["check_in_lead_minutes"] == 120
    future_event.refresh_from_db()
    assert future_event.check_in_lead_minutes == 120


# --- New input that leaves no time to check in ---


@pytest.mark.parametrize("before_start", [2 * HOUR, HOUR], ids=["earlier", "equal"])
@pytest.mark.parametrize("via", ["create", "put"])
def test_closing_not_after_lead_opening_is_refused(
    organization_owner_client: Client,
    organization: Organization,
    future_event: Event,
    via: str,
    before_start: timedelta,
) -> None:
    start = future_event.start
    window = {"start": start, "end": future_event.end, "check_in_ends_at": start - before_start}

    if via == "create":
        response = _create(organization_owner_client, organization, window)
    else:
        response = _put(organization_owner_client, future_event, window)

    assert response.status_code == 400, response.content
    message = " ".join(response.json()["errors"]["check_in_ends_at"])
    assert format_event_datetime(start - before_start, future_event) in message
    assert format_event_datetime(start - HOUR, future_event) in message
    assert not Event.objects.filter(check_in_ends_at__isnull=False).exists()
    assert not Event.objects.filter(name="Lead event").exists()


@pytest.mark.parametrize("extra", [{"check_in_starts_before": 3 * HOUR}, {"check_in_lead_minutes": 180}])
def test_early_closing_with_an_earlier_opening_is_accepted(
    organization_owner_client: Client, future_event: Event, extra: dict[str, t.Any]
) -> None:
    payload = dict(extra)
    if before := payload.pop("check_in_starts_before", None):
        payload["check_in_starts_at"] = future_event.start - before
    payload["check_in_ends_at"] = future_event.start - 2 * HOUR

    response = _put(organization_owner_client, future_event, payload)

    assert response.status_code == 200, response.content


def test_start_moved_past_the_closing_time_is_refused(organization_owner_client: Client, future_event: Event) -> None:
    start = future_event.start
    future_event.check_in_ends_at = start - timedelta(minutes=30)
    future_event.save()

    response = _put(organization_owner_client, future_event, {"start": start + 2 * HOUR, "end": start + 6 * HOUR})

    assert response.status_code == 400, response.content
    assert "check_in_ends_at" in response.json()["errors"]
    future_event.refresh_from_db()
    assert future_event.start == start


# --- Tier with only a closing offset ---


@pytest.mark.parametrize(
    "lead,explicit_opening", [(15, False), (30, False), (15, True)], ids=["lower-lead", "equal", "clear-opening"]
)
def test_edit_that_empties_a_tier_window_is_refused(
    organization_owner_client: Client, future_event: Event, lead: int, explicit_opening: bool
) -> None:
    payload: dict[str, t.Any] = {"check_in_lead_minutes": lead}
    if explicit_opening:
        future_event.check_in_starts_at = future_event.start - 2 * HOUR
        future_event.check_in_lead_minutes = 15
        payload = {"check_in_starts_at": None}
    future_event.save()
    _closes_only_tier(future_event, -timedelta(minutes=30))  # valid: opens before start - 30 min

    response = _put(organization_owner_client, future_event, payload)

    assert response.status_code == 400, response.content
    assert "Early birds" in " ".join(response.json()["errors"]["check_in_lead_minutes"])


def test_edit_that_keeps_a_tier_window_is_accepted(organization_owner_client: Client, future_event: Event) -> None:
    _closes_only_tier(future_event, -timedelta(minutes=30))

    response = _put(organization_owner_client, future_event, {"check_in_lead_minutes": 45})

    assert response.status_code == 200, response.content
    assert response.json()["check_in_lead_minutes"] == 45


def test_clearing_the_opening_before_an_early_closing_is_refused(
    organization_owner_client: Client, future_event: Event
) -> None:
    future_event.check_in_starts_at = future_event.start - 3 * HOUR
    future_event.check_in_ends_at = future_event.start - 2 * HOUR
    future_event.save()

    response = _put(organization_owner_client, future_event, {"check_in_starts_at": None})

    assert response.status_code == 400, response.content
    assert "check_in_ends_at" in response.json()["errors"]


@pytest.mark.parametrize("other_tier,status", [(False, 200), (True, 400)])
def test_early_closing_when_tiers_have_their_own_opening(
    organization_owner_client: Client, future_event: Event, other_tier: bool, status: int
) -> None:
    """The lead-time opening applies to no tier, so it refuses nothing; one tier without its own opening is enough."""
    future_event.ticket_tiers.update(check_in_opens_offset=-3 * HOUR)
    if other_tier:
        TicketTier.objects.create(event=future_event, name="Regular")

    response = _put(organization_owner_client, future_event, {"check_in_ends_at": future_event.start - 2 * HOUR})

    assert response.status_code == status, response.content


def test_event_without_tiers_uses_its_own_window(organization_owner_client: Client, future_event: Event) -> None:
    future_event.ticket_tiers.all().delete()

    response = _put(organization_owner_client, future_event, {"check_in_ends_at": future_event.start - 2 * HOUR})

    assert response.status_code == 400, response.content
    assert "check_in_ends_at" in response.json()["errors"]


@pytest.mark.parametrize("opens,status", [(-3 * HOUR, 200), (-2 * HOUR, 400), (-HOUR, 400)])
def test_early_closing_is_judged_for_a_tier_with_only_an_opening(
    organization_owner_client: Client, future_event: Event, opens: timedelta, status: int
) -> None:
    """The tier has its own opening, but it still closes with the event."""
    future_event.ticket_tiers.update(check_in_opens_offset=opens)

    response = _put(organization_owner_client, future_event, {"check_in_ends_at": future_event.start - 2 * HOUR})

    assert response.status_code == status, response.content
    if status == 400:
        assert "General" in " ".join(response.json()["errors"]["check_in_ends_at"])


@pytest.fixture
def early_closing_event(future_event: Event) -> Event:
    """Accepted: check-in ends 2 hours before the start, and the only tier opens 3 hours before it."""
    future_event.ticket_tiers.update(check_in_opens_offset=-3 * HOUR)
    future_event.check_in_ends_at = future_event.start - 2 * HOUR
    future_event.save()
    return future_event


def test_tier_without_its_own_opening_is_refused_after_an_early_closing(
    organization_owner_client: Client, early_closing_event: Event
) -> None:
    url = reverse("api:create_ticket_tier", kwargs={"event_id": early_closing_event.pk})
    body = {"name": "Regular", "price": "0.00", "payment_method": "free"}

    response = organization_owner_client.post(url, data=json.dumps(body), content_type="application/json")

    assert response.status_code == 400, response.content
    message = " ".join(response.json()["errors"]["check_in_closes_offset"])
    assert "Regular" in message
    assert format_event_datetime(early_closing_event.start - HOUR, early_closing_event) in message


def test_removing_the_opening_of_a_tier_is_refused_after_an_early_closing(
    organization_owner_client: Client, early_closing_event: Event
) -> None:
    tier = early_closing_event.ticket_tiers.get()
    url = reverse("api:update_ticket_tier", kwargs={"event_id": early_closing_event.pk, "tier_id": tier.pk})

    response = organization_owner_client.put(
        url, data=json.dumps({"check_in_opens_offset": None}), content_type="application/json"
    )

    assert response.status_code == 400, response.content
    assert "check_in_closes_offset" in response.json()["errors"]
    tier.refresh_from_db()
    assert tier.check_in_opens_offset == -3 * HOUR


@pytest.mark.parametrize("closes", [None, -2 * HOUR])
def test_old_tier_with_an_empty_window_can_be_edited(
    organization_owner_client: Client, old_event: Event, closes: timedelta | None
) -> None:
    tier = old_event.ticket_tiers.get()
    TicketTier.objects.filter(pk=tier.pk).update(check_in_closes_offset=closes)
    url = reverse("api:update_ticket_tier", kwargs={"event_id": old_event.pk, "tier_id": tier.pk})

    response = organization_owner_client.put(url, data=json.dumps({"name": "New"}), content_type="application/json")

    assert response.status_code == 200, response.content


def test_shorter_event_that_empties_a_tier_window_is_refused(
    organization_owner_client: Client, future_event: Event
) -> None:
    """Without a check-in end time the tier closes with the event, so the event end is the field to correct."""
    future_event.ticket_tiers.update(check_in_opens_offset=2 * HOUR)

    response = _put(organization_owner_client, future_event, {"end": future_event.start + HOUR})

    assert response.status_code == 400, response.content
    assert "General" in " ".join(response.json()["errors"]["end"])


def test_lead_is_never_shorter_on_a_clock_change_night(future_event: Event) -> None:
    """Vienna enters CEST on 2027-03-28: 60 minutes before 03:30 is 01:30, as for a tier without offsets."""
    future_event.city = _vienna()
    future_event.start = datetime(2027, 3, 28, 1, 30, tzinfo=UTC)
    future_event.end = future_event.start + 4 * HOUR
    future_event.save()

    opens_at, _ = _closes_only_tier(future_event, HOUR).effective_check_in_window()

    assert opens_at.astimezone(UTC) == datetime(2027, 3, 28, 0, 30, tzinfo=UTC)


def test_lead_is_kept_in_autumn_when_the_tier_window_is_open(future_event: Event) -> None:
    """Vienna leaves CEST on 2027-10-31 at 03:00: 60 minutes before 03:30 CET is 01:30 UTC, not 00:30 UTC."""
    future_event.city = _vienna()
    future_event.start = datetime(2027, 10, 31, 2, 30, tzinfo=UTC)
    future_event.end = future_event.start + 4 * HOUR
    future_event.save()

    opens_at, _ = _closes_only_tier(future_event, HOUR).effective_check_in_window()

    assert opens_at.astimezone(UTC) == datetime(2027, 10, 31, 1, 30, tzinfo=UTC)


def test_lead_is_elapsed_time_for_a_start_in_local_time() -> None:
    """The admin form gives a start in the local timezone, not in UTC as the database does."""
    event = Event(start=datetime(2027, 3, 28, 3, 30, tzinfo=ZoneInfo("Europe/Vienna")))

    assert event.check_in_opens_at.astimezone(UTC) == datetime(2027, 3, 28, 0, 30, tzinfo=UTC)


def test_lead_zero_is_refused_when_the_event_ends_at_its_start(
    organization_owner_client: Client, future_event: Event
) -> None:
    """The event end closes check-in, and the lead is the field to correct."""
    future_event.end = future_event.start
    future_event.save()  # valid: check-in is open for 1 hour before the start

    response = _put(organization_owner_client, future_event, {"check_in_lead_minutes": 0})

    assert response.status_code == 400, response.content
    assert "check_in_lead_minutes" in response.json()["errors"]


def test_end_before_the_start_names_only_the_end(organization_owner_client: Client, future_event: Event) -> None:
    response = _put(organization_owner_client, future_event, {"end": future_event.start - 3 * HOUR})

    assert response.status_code == 400, response.content
    assert list(response.json()["errors"]) == ["end"]


def test_open_ended_event_without_an_end_accepts_lead_zero(
    organization_owner_client: Client, organization: Organization
) -> None:
    payload = {"end": None, "is_open_ended": True, "check_in_lead_minutes": 0}

    response = _create(organization_owner_client, organization, payload)

    assert response.status_code == 200, response.content
    event = Event.objects.get(pk=response.json()["id"])
    assert _put(organization_owner_client, event, {"check_in_lead_minutes": 0, "end": None}).status_code == 200


def test_tier_is_accepted_when_the_event_opens_after_its_end(
    organization_owner_client: Client, future_event: Event
) -> None:
    """Two explicit times are not a matter of the lead time: this stays as it was before #1996."""
    _update(future_event, check_in_starts_at=future_event.end + HOUR)

    TicketTier.objects.create(event=future_event, name="Regular")

    assert _put(organization_owner_client, future_event, {"name": "Renamed"}).status_code == 200


def test_lead_and_tier_closing_use_the_same_clock(future_event: Event) -> None:
    """Vienna leaves CEST on 2027-10-31 at 03:00: a window that is open every other week is open on that night too."""
    vienna = ZoneInfo("Europe/Vienna")
    future_event.city = _vienna()
    future_event.start = datetime(2027, 10, 31, 3, 0, tzinfo=vienna)
    future_event.end = future_event.start + 4 * HOUR
    future_event.save()
    future_event.refresh_from_db()

    opens_at, closes_at = _closes_only_tier(future_event, -timedelta(minutes=15)).effective_check_in_window()

    assert opens_at.astimezone(UTC) < closes_at.astimezone(UTC)


# --- Old rows with an empty window ---


@pytest.fixture
def old_event(future_event: Event) -> Event:
    _update(future_event, check_in_ends_at=future_event.start - 2 * HOUR)
    return future_event


@pytest.mark.parametrize("resend_window", [False, True])
def test_old_row_can_be_edited(organization_owner_client: Client, old_event: Event, resend_window: bool) -> None:
    payload: dict[str, t.Any] = {"name": "Renamed"}
    if resend_window:
        payload |= {
            "start": old_event.start,
            "end": old_event.end,
            "check_in_starts_at": None,
            "check_in_ends_at": old_event.check_in_ends_at,
            "check_in_lead_minutes": 60,
        }

    response = _put(organization_owner_client, old_event, payload)

    assert response.status_code == 200, response.content
    old_event.refresh_from_db()
    assert old_event.name == "Renamed"


def test_old_row_with_empty_tier_window_can_be_edited(organization_owner_client: Client, future_event: Event) -> None:
    _closes_only_tier(future_event, -timedelta(minutes=30))
    _update(future_event, check_in_lead_minutes=15)

    response = _put(organization_owner_client, future_event, {"name": "Renamed", "check_in_lead_minutes": 15})

    assert response.status_code == 200, response.content


@pytest.mark.parametrize(
    "from_status,to_status",
    [(Event.EventStatus.DRAFT, Event.EventStatus.OPEN), (Event.EventStatus.OPEN, Event.EventStatus.CANCELLED)],
)
def test_old_row_can_change_status(
    organization_owner_client: Client,
    old_event: Event,
    from_status: Event.EventStatus,
    to_status: Event.EventStatus,
) -> None:
    _update(old_event, status=from_status)
    Organization.objects.filter(pk=old_event.organization_id).update(visibility=Organization.Visibility.PUBLIC)
    url = reverse("api:update_event_status", kwargs={"event_id": old_event.pk, "status": to_status})

    response = organization_owner_client.post(url, content_type="application/json")

    assert response.status_code == 200, response.content
    old_event.refresh_from_db()
    assert old_event.status == to_status


@pytest.mark.parametrize("action", ["rename", "publish", "cancel", "task"])
def test_old_row_without_tiers_can_be_saved(organization_owner_client: Client, old_event: Event, action: str) -> None:
    """The save creates the default tier again, which has the same empty window."""
    status = Event.EventStatus.DRAFT if action == "publish" else Event.EventStatus.OPEN
    _update(old_event, status=status)
    Organization.objects.filter(pk=old_event.organization_id).update(visibility=Organization.Visibility.PUBLIC)
    old_event.ticket_tiers.all().delete()

    if action == "task":
        build_attendee_visibility_flags(str(old_event.pk))
    elif action == "rename":
        assert _put(organization_owner_client, old_event, {"name": "Renamed"}).status_code == 200
    else:
        target = Event.EventStatus.OPEN if action == "publish" else Event.EventStatus.CANCELLED
        url = reverse("api:update_event_status", kwargs={"event_id": old_event.pk, "status": target})
        response = organization_owner_client.post(url, content_type="application/json")
        assert response.status_code == 200, response.content

    assert old_event.ticket_tiers.count() == 1


@pytest.mark.parametrize("force,status", [(False, 400), (True, 200)])
def test_old_row_check_in_needs_force(
    organization_owner_client: Client, event: Event, active_online_ticket: Ticket, force: bool, status: int
) -> None:
    """Now is after the lead-time opening, so only the early closing keeps the door shut."""
    start = timezone.now() + timedelta(minutes=30)
    _update(event, start=start, end=start + HOUR, check_in_ends_at=start - 2 * HOUR)

    response = _check_in(organization_owner_client, event, active_online_ticket, force=force)

    assert response.status_code == status, response.content
    if not force:
        assert response.json()["code"] == "check_in_closed"


@pytest.mark.parametrize(
    "payload_key,status", [("lead", 200), ("closing", 400)], ids=["lead-still-empty", "new-empty-closing"]
)
def test_old_row_refuses_only_a_new_closing(
    organization_owner_client: Client, old_event: Event, payload_key: str, status: int
) -> None:
    payloads: dict[str, dict[str, t.Any]] = {
        "lead": {"check_in_lead_minutes": 90},
        "closing": {"check_in_ends_at": old_event.start - 5 * HOUR},
    }

    response = _put(organization_owner_client, old_event, payloads[payload_key])

    assert response.status_code == status, response.content


# --- Moved start ---


@pytest.mark.parametrize("explicit", [False, True])
def test_moved_start(organization_owner_client: Client, future_event: Event, explicit: bool) -> None:
    opening = future_event.start - 3 * HOUR
    if explicit:
        future_event.check_in_starts_at = opening
        future_event.save()
    new_start = future_event.start + timedelta(days=1)

    response = _put(organization_owner_client, future_event, {"start": new_start, "end": new_start + HOUR})

    assert response.status_code == 200, response.content
    future_event.refresh_from_db()
    assert future_event.check_in_opens_at == (opening if explicit else new_start - HOUR)


# --- Admin ---


@pytest.mark.usefixtures("no_manifest_storage")
def test_admin_shows_a_form_error_for_an_empty_window(
    client: Client, superuser: RevelUser, future_event: Event
) -> None:
    client.force_login(superuser)
    data = _change_post_data(client, future_event)
    closes = timezone.localtime(future_event.start - 2 * HOUR)
    data["check_in_ends_at_0"] = closes.date().isoformat()
    data["check_in_ends_at_1"] = closes.strftime("%H:%M:%S")

    response = client.post(reverse("admin:events_event_change", args=[future_event.pk]), data)

    assert response.status_code == 200
    assert "check_in_ends_at" in response.context["adminform"].form.errors
    future_event.refresh_from_db()
    assert future_event.check_in_ends_at is None


@pytest.mark.usefixtures("no_manifest_storage")
@pytest.mark.parametrize("missing", ["start", "end"])
def test_admin_add_event_without_a_time_shows_a_form_error(client: Client, superuser: RevelUser, missing: str) -> None:
    client.force_login(superuser)
    url = reverse("admin:events_event_add")
    prefixes = [formset.formset.prefix for formset in client.get(url).context["inline_admin_formsets"]]
    data = {f"{prefix}-{name}": "0" for prefix in prefixes for name in ("TOTAL_FORMS", "INITIAL_FORMS")}
    data |= {"ticket_tiers-TOTAL_FORMS": "1", "ticket_tiers-0-name": "Regular", "check_in_lead_minutes": "60"}
    if missing == "start":
        data |= {"check_in_ends_at_0": "2030-01-01", "check_in_ends_at_1": "10:00:00"}
    else:
        data |= {"start_0": "2030-01-01", "start_1": "10:00:00"}

    response = client.post(url, data)

    assert response.status_code == 200
    assert missing in response.context["adminform"].form.errors


@pytest.mark.usefixtures("no_manifest_storage")
def test_admin_add_tier_without_an_event_shows_a_form_error(client: Client, superuser: RevelUser) -> None:
    client.force_login(superuser)

    response = client.post(reverse("admin:events_tickettier_add"), {"name": "Regular"})

    assert response.status_code == 200
    assert "event" in response.context["adminform"].form.errors


@pytest.fixture
def no_manifest_storage(settings: t.Any) -> None:
    """The change page renders unfold's static files, which have no manifest in tests."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
