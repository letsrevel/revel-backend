"""The Organization and Event admin apply the org-visibility rule (#1882)."""

import datetime
import typing as t

import pytest
from django.contrib.admin.sites import site
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.admin.organization import OrganizationAdmin
from events.models import Event, Organization

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def _bound_form(rf: t.Any, superuser: RevelUser, org: Organization, visibility: str) -> t.Any:
    """The admin's change form for ``org``, posted with every current value and a new visibility."""
    admin_instance = t.cast(OrganizationAdmin, site._registry[Organization])
    request = rf.post("/")
    request.user = superuser
    form_class = admin_instance.get_form(request, obj=org, change=True)
    unbound = form_class(instance=org)
    data = {name: unbound[name].value() for name in unbound.fields}
    data = {name: value for name, value in data.items() if value is not None}
    data["visibility"] = visibility
    form = form_class(data=data, instance=org)
    form.is_valid()
    return form


def _live_event(org: Organization, *, ended: bool = False) -> Event:
    start = timezone.now() + datetime.timedelta(days=-3 if ended else 3)
    return Event.objects.create(
        organization=org,
        name="Live",
        start=start,
        end=start + datetime.timedelta(hours=2),
        status=Event.EventStatus.OPEN,
        visibility=Event.Visibility.PUBLIC,
    )


def test_admin_refuses_lowering_below_live_events(rf: t.Any, organization: Organization, superuser: RevelUser) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.PUBLIC)
    organization.refresh_from_db()
    _live_event(organization)

    form = _bound_form(rf, superuser, organization, Organization.Visibility.STAFF_ONLY)

    assert "visibility" in form.errors


def test_admin_allows_lowering_when_live_events_ended(
    rf: t.Any, organization: Organization, superuser: RevelUser
) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.PUBLIC)
    organization.refresh_from_db()
    _live_event(organization, ended=True)

    form = _bound_form(rf, superuser, organization, Organization.Visibility.STAFF_ONLY)

    assert "visibility" not in form.errors


def test_admin_offers_no_private_choice(rf: t.Any, organization: Organization, superuser: RevelUser) -> None:
    form = _bound_form(rf, superuser, organization, "private")

    assert "visibility" in form.errors


def _event_form(rf: t.Any, superuser: RevelUser, event: Event, **changes: t.Any) -> t.Any:
    """The event admin's change form for ``event``, posted with every current value plus ``changes``."""
    admin_instance = site._registry[Event]
    request = rf.post("/")
    request.user = superuser
    form_class = admin_instance.get_form(request, obj=event, change=True)
    unbound = form_class(instance=event)
    data = {name: unbound[name].value() for name in unbound.fields}
    data = {name: value for name, value in data.items() if value is not None}
    data.update(changes)
    form = form_class(data=data, instance=event)
    form.is_valid()
    return form


def test_event_admin_refuses_widening_a_live_event_beyond_the_org(
    rf: t.Any, organization: Organization, superuser: RevelUser
) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.STAFF_ONLY)
    event = _live_event(organization)
    Event.objects.filter(pk=event.pk).update(visibility=Event.Visibility.STAFF_ONLY)
    event.refresh_from_db()

    form = _event_form(rf, superuser, event, visibility=Event.Visibility.PUBLIC)

    assert "visibility" in form.errors
    organization.refresh_from_db()
    assert organization.visibility == Organization.Visibility.STAFF_ONLY  # the admin never raises the org


def test_event_admin_allows_an_edit_that_does_not_widen(
    rf: t.Any, organization: Organization, superuser: RevelUser
) -> None:
    """An org that breaks the rule today can still edit its live events, as long as nothing widens."""
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.STAFF_ONLY)
    event = _live_event(organization)

    form = _event_form(rf, superuser, event, name="Renamed")

    assert "visibility" not in form.errors


def test_admin_bulk_open_reports_an_org_that_is_too_low(admin_client: Client, organization: Organization) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.STAFF_ONLY)
    event = _live_event(organization)
    Event.objects.filter(pk=event.pk).update(status=Event.EventStatus.DRAFT)

    response = admin_client.post(
        reverse("admin:events_event_changelist"),
        {"action": "open_events", "_selected_action": [str(event.pk)]},
        follow=True,
    )

    assert response.status_code == 200
    event.refresh_from_db()
    assert event.status == Event.EventStatus.DRAFT
    assert any("at least unlisted" in str(m) for m in response.context["messages"])
