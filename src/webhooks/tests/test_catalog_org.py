"""Tests for the organization event types, the attendee-name gate, internal fields and the settings cast."""

import datetime
import typing as t

import pytest
from django.core.exceptions import ImproperlyConfigured

from accounts.models import RevelUser
from events.models import Organization
from revel.settings.webhooks import aware_datetime_or_none
from webhooks import catalog_org
from webhooks.catalog import CATALOG, build_envelope, render
from webhooks.models import AttendeeNameObjection, Destination, OutboundEvent
from webhooks.service import org_destinations
from webhooks.service.erasure import redact_user_payloads

pytestmark = pytest.mark.django_db

UTC = datetime.UTC
NOTICE = datetime.datetime(2026, 12, 1, tzinfo=UTC)
ENABLED = datetime.datetime(2026, 12, 5, tzinfo=UTC)
AFTER = "2026-12-10T10:00:00+00:00"
USER_ID = "11111111-1111-1111-1111-111111111111"
NAME = "Zelda Attendee"
EMAIL = "zelda@example.com"
EVENT = {"id": "e1", "name": "Big Party", "slug": "big-party"}
ATTENDEE = {
    "attendee_name": NAME,
    "user_id": USER_ID,
    "registered_at": AFTER,
    "dashboard_url": "https://app.example/dash",
}
UPCOMING = [
    {"name": f"Ev{i}", "starts_at": "2026-12-10T23:30:00+00:00", "attending": i, "capacity": None if i == 0 else 50}
    for i in range(12)
]
PAYLOADS: dict[str, dict[str, t.Any]] = {
    catalog_org.TICKET_SOLD: {
        **ATTENDEE,
        "event": EVENT,
        "lines": [{"tier": "A", "quantity": 2, "amount": "30.00"}, {"tier": "B", "quantity": 1, "amount": "15.00"}],
        "quantity": 3,
        "places": 5,
        "total": "45.00",
        "currency": "EUR",
        "source": "online",
    },
    catalog_org.TICKET_CANCELLED: {
        **ATTENDEE,
        "event": EVENT,
        "tier": "A",
        "source": "online",
        "refund_amount": "10.00",
        "currency": "EUR",
    },
    catalog_org.TICKET_REFUNDED: {
        **ATTENDEE,
        "event": EVENT,
        "tier": "A",
        "amount": "10.00",
        "currency": "EUR",
        "partial": True,
    },
    catalog_org.PAYMENT_DISPUTED: {
        "phase": "opened",
        "status": "needs_response",
        "reason": "fraudulent",
        "amount": "45.00",
        "currency": "EUR",
        "evidence_due_by": "2026-12-20T12:00:00+00:00",
        "event": EVENT,
        "dashboard_url": "https://app.example/dash",
    },
    catalog_org.SERIES_PASS_SOLD: {
        "dashboard_url": "https://app.example/dash",
        "series_name": "Series",
        "pass_name": "Season",
        "amount": "99.00",
        "currency": "EUR",
        "ticket_count": 5,
    },
    catalog_org.RSVP_UPDATED: {**ATTENDEE, "event": EVENT, "status": "yes", "previous_status": "maybe"},
    catalog_org.MEMBERSHIP_REQUEST_CREATED: {"dashboard_url": "https://app.example/dash", "tier": "Gold"},
    catalog_org.CONTACT_MESSAGE_RECEIVED: {"dashboard_url": "https://app.example/dash"},
    catalog_org.ORGANIZATION_SUMMARY: {
        "cadence": "weekly",
        "period_start": "2026-12-01T23:00:00+00:00",
        "period_end": "2026-12-08T23:00:00+00:00",
        "timezone": "Europe/Vienna",
        "tickets_sold": 7,
        "gross": [{"currency": "EUR", "amount": "100.00"}],
        "refunds": 1,
        "refunded": [{"currency": "EUR", "amount": "10.00"}],
        "rsvps_yes": 3,
        "rsvps_no": 2,
        "rsvps_maybe": 1,
        "membership_requests": 4,
        "pending_evaluations": 2,
        "upcoming": UPCOMING,
        "dashboard_url": "https://app.example/dash",
    },
}
ATTENDEE_TYPES = [name for name in PAYLOADS if "attendee_name" in PAYLOADS[name]]


@pytest.fixture(autouse=True)
def _flags(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
    settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE = NOTICE


def _dest(organization: Organization, provider: str = Destination.Provider.DISCORD, **kwargs: t.Any) -> Destination:
    fields: dict[str, t.Any] = {
        "scope": Destination.Scope.ORGANIZATION,
        "organization": organization,
        "provider": provider,
        "name": "d",
        "include_pii": True,
        "attendee_names_enabled_at": ENABLED,
        "attendee_names_terms_version": "2026-12",
    }
    fields.update(kwargs)
    return Destination(**fields)


def _event(organization: Organization, type: str, payload: dict[str, t.Any] | None = None) -> OutboundEvent:
    return OutboundEvent.objects.create(
        type=type,
        organization=organization,
        payload=PAYLOADS[type] if payload is None else payload,
        dedup_key=f"k-{type}-{OutboundEvent.objects.count()}",
    )


def _text(organization: Organization, type: str, provider: str, **dest: t.Any) -> str:
    item = render(_event(organization, type), _dest(organization, provider, **dest))
    return "\n".join([item.title, item.description, *(f"{k}{v}" for k, v in item.fields)])


def test_subscribable_types_are_the_eight() -> None:
    """The subscribable types are the eight, without the summary and test.ping."""
    expected = {t_ for t_ in PAYLOADS if t_ != catalog_org.ORGANIZATION_SUMMARY}
    assert org_destinations.subscribable_org_event_types() == frozenset(expected)
    assert len(expected) == 8
    assert catalog_org.ORGANIZATION_SUMMARY not in org_destinations.subscribable_org_event_types()


@pytest.mark.parametrize("type", list(PAYLOADS))
@pytest.mark.parametrize("provider", list(Destination.Provider))
def test_every_type_renders_without_name_email_or_internal_values(
    organization: Organization, type: str, provider: str
) -> None:
    """A full payload renders for every provider, with no email, no internal value and no name by default."""
    text = _text(organization, type, provider, include_pii=False, attendee_names_enabled_at=None)
    assert text.strip()
    assert NAME not in text
    assert EMAIL not in text
    assert USER_ID not in text
    assert AFTER not in text
    assert CATALOG[type].payload_schema.model_validate(PAYLOADS[type])


def test_payloads_validate_against_the_schemas() -> None:
    """Every full test payload fits its pydantic schema."""
    for type, payload in PAYLOADS.items():
        CATALOG[type].payload_schema.model_validate(payload)


@pytest.mark.parametrize("type", ATTENDEE_TYPES)
def test_name_appears_when_every_condition_holds(organization: Organization, type: str) -> None:
    """With every gate condition met, the name is in the rendered text."""
    user = RevelUser.objects.create_user(username="u@example.com", email="u@example.com", password="x")
    payload = {**PAYLOADS[type], "user_id": str(user.id)}
    item = render(_event(organization, type, payload), _dest(organization))
    assert NAME in item.description
    assert str(user.id) not in item.description


def _no_flag(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    settings.WEBHOOKS_ORG_ENABLED = False


def _no_notice(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE = None


def _no_pii(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    dest["include_pii"] = False


def _no_enabled_at(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    dest["attendee_names_enabled_at"] = None


def _before_enabled(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    payload["registered_at"] = "2026-12-04T00:00:00+00:00"


def _before_notice(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    dest["attendee_names_enabled_at"] = datetime.datetime(2026, 11, 1, tzinfo=UTC)
    payload["registered_at"] = "2026-11-15T00:00:00+00:00"


def _no_registered_at(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    del payload["registered_at"]


def _no_user_id(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    del payload["user_id"]


def _objection(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    AttendeeNameObjection.objects.create(user=user)


def _stale_terms(settings: t.Any, dest: dict[str, t.Any], payload: dict[str, t.Any], user: RevelUser) -> None:
    settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION = "2027-01"


@pytest.mark.parametrize(
    "breaker",
    [
        _stale_terms,
        _no_flag,
        _no_notice,
        _no_pii,
        _no_enabled_at,
        _before_enabled,
        _before_notice,
        _no_registered_at,
        _no_user_id,
        _objection,
    ],
)
def test_name_is_absent_when_one_condition_fails(organization: Organization, settings: t.Any, breaker: t.Any) -> None:
    """Each failing gate condition keeps the name out of the rendered text."""
    user = RevelUser.objects.create_user(username="u@example.com", email="u@example.com", password="x")
    payload = {**PAYLOADS[catalog_org.TICKET_SOLD], "user_id": str(user.id)}
    dest_kwargs: dict[str, t.Any] = {}
    breaker(settings, dest_kwargs, payload, user)
    item = render(_event(organization, catalog_org.TICKET_SOLD, payload), _dest(organization, **dest_kwargs))
    assert NAME not in item.description


def test_name_is_absent_for_an_operator_destination(organization: Organization) -> None:
    """An operator-scope destination never gets the org types' name through the org gate."""
    from webhooks.attendee_names import may_share_attendee_name

    dest = _dest(organization, scope=Destination.Scope.OPERATOR)
    assert may_share_attendee_name(dest, PAYLOADS[catalog_org.TICKET_SOLD]) is False


@pytest.mark.parametrize("scope", list(Destination.Scope))
def test_envelope_never_has_internal_fields(organization: Organization, scope: str) -> None:
    """build_envelope drops the internal fields for organization and operator destinations."""
    dest = _dest(organization, scope=scope)
    data = build_envelope(_event(organization, catalog_org.TICKET_SOLD), dest)["data"]
    assert "user_id" not in data
    assert "registered_at" not in data


def test_erasure_removes_name_and_internal_fields(organization: Organization) -> None:
    """Erasure removes attendee_name, user_id and registered_at from the payload."""
    event = _event(organization, catalog_org.TICKET_SOLD)
    assert redact_user_payloads(t.cast(t.Any, USER_ID), []) == 1
    event.refresh_from_db()
    for key in ("attendee_name", "user_id", "registered_at"):
        assert key not in event.payload
    assert event.payload["quantity"] == 3


def test_summary_text_shape(organization: Organization) -> None:
    """The summary lists the period in local dates and caps the upcoming list."""
    item = render(_event(organization, catalog_org.ORGANIZATION_SUMMARY), _dest(organization))
    assert item.standalone
    assert "Period: 2026-12-02 to 2026-12-09 (Europe/Vienna)" in item.description
    assert "Ev0, 2026-12-11, 0/-" in item.description
    assert "Ev9, 2026-12-11, 9/50" in item.description
    assert "Ev10" not in item.description
    assert "and 2 more" in item.description


def test_settings_cast() -> None:
    """Empty gives None, an aware ISO value parses, a naive value raises."""
    assert aware_datetime_or_none("") is None
    assert aware_datetime_or_none("2026-12-01T00:00:00+01:00") == datetime.datetime(2026, 11, 30, 23, tzinfo=UTC)
    with pytest.raises(ImproperlyConfigured):
        aware_datetime_or_none("2026-12-01T00:00:00")
