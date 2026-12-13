"""The Organization and Event admin apply the org-visibility rule (#1882)."""

import datetime
import typing as t
from unittest.mock import patch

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


def test_org_admin_save_keeps_a_visibility_raised_meanwhile(
    rf: t.Any, organization: Organization, superuser: RevelUser
) -> None:
    """A publish raises the org after the admin loaded it: a save that leaves visibility alone must not undo it."""
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.STAFF_ONLY)
    organization.refresh_from_db()  # the instance holds staff-only
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.UNLISTED)
    form = _bound_form(rf, superuser, organization, Organization.Visibility.STAFF_ONLY)
    assert "visibility" not in form.changed_data
    form.data = {**form.data, "description": "Changed"}
    admin_instance = t.cast(OrganizationAdmin, site._registry[Organization])
    request = rf.post("/")
    request.user = superuser

    form.instance.description = "Changed"
    with patch("events.admin.organization.messages"):
        admin_instance.save_model(request, form.instance, form, True)

    row = Organization.objects.get(pk=organization.pk)
    assert row.visibility == Organization.Visibility.UNLISTED
    assert row.description == "Changed"


def test_event_admin_uses_the_stored_row_as_before(rf: t.Any, organization: Organization, superuser: RevelUser) -> None:
    """The instance is stale (public, live): the stored row needs nothing, so a save that keeps it live widens."""
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.PUBLIC)
    event = _live_event(organization)  # the instance: live, public
    Event.objects.filter(pk=event.pk).update(visibility=Event.Visibility.STAFF_ONLY)
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.STAFF_ONLY)

    form = _event_form(rf, superuser, event)  # values from the stale instance: visibility public

    assert "visibility" in form.errors


def _add_post_data(admin_client: Client, url_name: str, **values: t.Any) -> dict[str, t.Any]:
    """POST data for an admin add form: the GET form's initial values, no inline rows, plus ``values``."""
    response = admin_client.get(reverse(url_name))
    assert response.status_code == 200
    data: dict[str, t.Any] = {}
    form = response.context["adminform"].form
    for name in form.fields:
        value = form[name].value()
        if value is not None:
            data[name] = value
    for formset in response.context["inline_admin_formsets"]:
        management = formset.formset.management_form
        for name in management.fields:
            data[f"{management.prefix}-{name}"] = management[name].value()
        data[f"{management.prefix}-TOTAL_FORMS"] = 0  # no inline rows
    data.update(values)
    return data


def _event_add_values(org: Organization) -> dict[str, t.Any]:
    start = timezone.now() + datetime.timedelta(days=3)
    return {
        "organization": str(org.pk),
        "name": "Admin added",
        "slug": "admin-added",
        "start_0": start.strftime("%Y-%m-%d"),
        "start_1": start.strftime("%H:%M:%S"),
        "end_0": (start + datetime.timedelta(hours=2)).strftime("%Y-%m-%d"),
        "end_1": (start + datetime.timedelta(hours=2)).strftime("%H:%M:%S"),
        "status": Event.EventStatus.OPEN,
        "visibility": Event.Visibility.PUBLIC,
        "event_type": Event.EventType.PUBLIC,
    }


def test_event_admin_add_refuses_a_live_event_in_an_org_that_is_too_low(
    admin_client: Client, organization: Organization
) -> None:
    """The add form must apply the rule: an unsaved event already has its UUID pk (#1882)."""
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.STAFF_ONLY)
    data = _add_post_data(admin_client, "admin:events_event_add", **_event_add_values(organization))

    response = admin_client.post(reverse("admin:events_event_add"), data)

    assert response.status_code == 200
    assert response.context["adminform"].form.errors
    assert not Event.objects.filter(organization=organization, name="Admin added").exists()


def test_event_admin_add_accepts_a_live_event_in_a_public_org(admin_client: Client, organization: Organization) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.PUBLIC)
    data = _add_post_data(admin_client, "admin:events_event_add", **_event_add_values(organization))

    response = admin_client.post(reverse("admin:events_event_add"), data)

    assert response.status_code == 302, response.context["adminform"].form.errors if response.context else None
    assert Event.objects.filter(organization=organization, name="Admin added").exists()


def test_org_admin_add_accepts_a_staff_only_visibility(admin_client: Client, superuser: RevelUser) -> None:
    """The add form has no stored row to lower from: it must not run the lowering check (#1882)."""
    data = _add_post_data(
        admin_client,
        "admin:events_organization_add",
        name="Admin Org",
        slug="admin-org",
        owner=str(superuser.pk),
        visibility=Organization.Visibility.STAFF_ONLY,
    )

    response = admin_client.post(reverse("admin:events_organization_add"), data)

    assert response.status_code == 302, (
        response.context["adminform"].form.errors,
        [(fs.formset.prefix, fs.formset.errors) for fs in response.context["inline_admin_formsets"]],
    )
    assert Organization.objects.get(slug="admin-org").visibility == Organization.Visibility.STAFF_ONLY


def test_org_admin_add_form_with_a_preassigned_pk_skips_the_lowering_check(
    rf: t.Any, superuser: RevelUser, organization: Organization
) -> None:
    """An unsaved organization can hold a UUID pk: only ``_state.adding`` tells an add from an edit (#1882)."""
    admin_instance = t.cast(OrganizationAdmin, site._registry[Organization])
    request = rf.post("/")
    request.user = superuser
    form_class = admin_instance.get_form(request, obj=None, change=False)
    unbound = form_class(instance=Organization())
    assert unbound.instance.pk is not None
    data = {name: unbound[name].value() for name in unbound.fields}
    data = {name: value for name, value in data.items() if value is not None}
    data.update(name="Pre-assigned", slug="pre-assigned", owner=str(superuser.pk), visibility="staff-only")

    form = form_class(data=data, instance=Organization())
    form.is_valid()  # raised Organization.DoesNotExist before the fix

    assert "visibility" not in form.errors


def test_event_admin_add_form_with_a_preassigned_pk_applies_the_rule(
    rf: t.Any, superuser: RevelUser, organization: Organization
) -> None:
    """An unsaved event can already hold its UUID pk: only ``_state.adding`` tells an add from an edit (#1882)."""
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.STAFF_ONLY)
    request = rf.post("/")
    request.user = superuser
    form_class = site._registry[Event].get_form(request, obj=None, change=False)
    unbound = form_class(instance=Event())
    assert unbound.instance.pk is not None
    data = {name: unbound[name].value() for name in unbound.fields}
    data = {name: value for name, value in data.items() if value is not None}
    data.update(_event_add_values(organization))

    form = form_class(data=data, instance=Event())

    assert not form.is_valid()
    assert "visibility" in form.errors
