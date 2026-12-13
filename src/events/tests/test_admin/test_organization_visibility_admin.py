"""The Organization admin form applies the org-visibility lowering rule (#1882)."""

import datetime
import typing as t

import pytest
from django.contrib.admin.sites import site
from django.utils import timezone

from accounts.models import RevelUser
from events.admin.organization import OrganizationAdmin
from events.models import Event, Organization

pytestmark = pytest.mark.django_db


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


def test_admin_refuses_lowering_below_live_events(
    rf: t.Any, organization: Organization, superuser: RevelUser
) -> None:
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
