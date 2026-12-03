"""Tests for the read-only webhook delivery admin."""

import typing as t

import pytest
from django.contrib import admin
from django.test import RequestFactory, override_settings
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from revel.settings.unfold import UNFOLD
from webhooks.models import Delivery
from webhooks.tests.helpers import SECRET, make_delivery, make_destination

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("no_manifest_storage"),
]

CHANGELIST = "admin:webhooks_delivery_changelist"


@pytest.fixture
def no_manifest_storage() -> t.Iterator[None]:
    """Render admin pages without a collected staticfiles manifest."""
    with override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    ):
        yield


@pytest.fixture
def admin_client(client: Client, superuser: RevelUser) -> Client:
    """A client logged in as a superuser."""
    client.force_login(superuser)
    return client


def _sidebar_links() -> list[tuple[str, str]]:
    """Return every (title, link) pair of the unfold sidebar."""
    links: list[tuple[str, str]] = []

    def walk(items: t.Iterable[dict[str, t.Any]]) -> None:
        for item in items:
            if "link" in item:
                links.append((str(item.get("title")), str(item["link"])))
            walk(item.get("items", []))

    walk(t.cast(dict[str, t.Any], UNFOLD["SIDEBAR"])["navigation"])
    return links


def test_changelist_renders_and_hides_secrets(admin_client: Client) -> None:
    """The list shows the delivery, and neither credentials nor payload appear."""
    destination = make_destination(name="ops-hook")
    make_delivery(destination, message="PAYLOAD_MARKER_xyz")

    response = admin_client.get(reverse(CHANGELIST))

    assert response.status_code == 200
    html = response.content.decode()
    assert "test.ping" in html
    assert "ops-hook" in html
    assert SECRET not in html
    assert "PAYLOAD_MARKER_xyz" not in html


def test_detail_hides_secrets(admin_client: Client) -> None:
    """The detail view shows only safe columns."""
    delivery = make_delivery(make_destination(), message="PAYLOAD_MARKER_xyz")

    response = admin_client.get(reverse("admin:webhooks_delivery_change", args=[delivery.pk]))

    assert response.status_code == 200
    html = response.content.decode()
    assert SECRET not in html
    assert "PAYLOAD_MARKER_xyz" not in html


def test_add_change_delete_refused(admin_client: Client, superuser: RevelUser) -> None:
    """Even a superuser cannot add, change or delete a delivery."""
    delivery = make_delivery(make_destination())
    model_admin = admin.site._registry[Delivery]
    request = RequestFactory().get("/")
    request.user = superuser

    assert model_admin.has_add_permission(request) is False
    assert model_admin.has_change_permission(request, delivery) is False
    assert model_admin.has_delete_permission(request, delivery) is False
    assert admin_client.get(reverse("admin:webhooks_delivery_add")).status_code == 403
    assert admin_client.get(reverse("admin:webhooks_delivery_delete", args=[delivery.pk])).status_code == 403


def test_sidebar_link_points_at_delivery_admin() -> None:
    """The sidebar link resolves to the delivery changelist."""
    links = _sidebar_links()

    assert ("Webhook Deliveries", reverse(CHANGELIST)) in links
    assert [link for title, link in links if title == "Webhook Deliveries"] == [reverse(CHANGELIST)]
