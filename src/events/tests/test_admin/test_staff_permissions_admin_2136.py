"""An admin save keeps staff permissions that changed after the page was opened (#2136)."""

import copy
import json
import threading
import time
import typing as t
import uuid
from html.parser import HTMLParser

import pytest
from django.contrib.auth.models import Permission
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Organization, OrganizationStaff, PermissionMap

pytestmark = pytest.mark.django_db

STALE = "This value changed since you opened the page"
SHOWN = "staff_memberships-0-shown_default"
CREATE_EVENT = "staff_memberships-0-default_create_event"
OVERRIDES = {str(uuid.uuid4()): PermissionMap(manage_event=False).model_dump(mode="json")}
Page = t.Literal["organization", "staff"]


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def admin(client: Client, superuser: RevelUser) -> Client:
    client.force_login(superuser)
    return client


class _PostData(HTMLParser):
    """The values that a browser posts for an unchanged page."""

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[str, list[str]] = {}
        self._select = ""
        self._textarea = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        name = a.get("name") or ""
        if tag == "select":
            self._select = name
        elif tag == "option" and self._select and "selected" in a:
            self.data.setdefault(self._select, []).append(a.get("value") or "")
        elif tag == "textarea" and name:
            self._textarea = name
            self.data[name] = [""]
        elif tag == "input" and name and a.get("type") not in ("submit", "button", "file"):
            if a.get("type") not in ("checkbox", "radio") or "checked" in a:
                self.data.setdefault(name, []).append(a.get("value") or ("on" if a.get("type") == "checkbox" else ""))

    def handle_data(self, data: str) -> None:
        if self._textarea:
            self.data[self._textarea][0] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._select = ""
        elif tag == "textarea":
            self.data[self._textarea][0] = self.data[self._textarea][0].removeprefix("\n")
            self._textarea = ""


def _parse(response: t.Any) -> dict[str, list[str]]:
    parser = _PostData()
    parser.feed(response.content.decode())
    return parser.data


def _url(page: Page, staff: OrganizationStaff) -> str:
    if page == "organization":
        return reverse("admin:events_organization_change", args=[staff.organization_id])
    return reverse("admin:events_organizationstaff_change", args=[staff.pk])


def _errors(response: t.Any) -> str:
    """The form errors of a page that is shown again."""
    context = response.context
    forms = [context["adminform"].form, *(f for i in context["inline_admin_formsets"] for f in i.formset.forms)]
    return " ".join(str(form.errors) for form in forms if form.errors)


def _store(staff: OrganizationStaff, *, overrides: dict[str, t.Any] | None = None, **default: bool) -> dict[str, t.Any]:
    """Another save changes the stored permissions."""
    permissions: dict[str, t.Any] = copy.deepcopy(staff.permissions)
    permissions["default"].update(default)
    if overrides is not None:
        permissions["event_overrides"] = overrides
    OrganizationStaff.objects.filter(pk=staff.pk).update(permissions=permissions)
    return permissions


def _stored(staff: OrganizationStaff) -> dict[str, t.Any]:
    return t.cast(dict[str, t.Any], OrganizationStaff.objects.values_list("permissions", flat=True).get(pk=staff.pk))


# ---- The organization page ----


def test_organization_page_keeps_overrides_that_changed_after_it_was_opened(
    admin: Client, staff_member: OrganizationStaff
) -> None:
    url = _url("organization", staff_member)
    data = _parse(admin.get(url))
    _store(staff_member, overrides=OVERRIDES)

    response = admin.post(url, {**data, CREATE_EVENT: "on"})

    assert response.status_code == 302, _errors(response)
    assert _stored(staff_member)["default"]["create_event"] is True
    assert _stored(staff_member)["event_overrides"] == OVERRIDES


def test_organization_page_refuses_an_edited_row_with_old_general_permissions(
    admin: Client, staff_member: OrganizationStaff
) -> None:
    url = _url("organization", staff_member)
    data = _parse(admin.get(url))
    newer = _store(staff_member, manage_tickets=False)

    response = admin.post(url, {**data, CREATE_EVENT: "on"})

    assert response.status_code == 200
    assert STALE in _errors(response)
    assert _stored(staff_member) == newer

    # The page that is shown again keeps the first shown value: a second save without a reload is refused too.
    again = _parse(response)
    assert again[SHOWN] == data[SHOWN]
    assert admin.post(url, again).status_code == 200
    assert _stored(staff_member) == newer


def test_organization_page_does_not_write_an_untouched_row(admin: Client, staff_member: OrganizationStaff) -> None:
    """The row is stale but was not edited: the rest of the page saves, and the newer permissions stay."""
    url = _url("organization", staff_member)
    data = _parse(admin.get(url))
    newer = _store(staff_member, manage_tickets=False, overrides=OVERRIDES)

    response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    assert Organization.objects.get(pk=staff_member.organization_id).name == "Renamed"
    assert _stored(staff_member) == newer


@pytest.mark.parametrize("shown", [None, "", "not json", "[]", "{}"])
def test_organization_page_refuses_an_edited_row_without_a_valid_shown_value(
    admin: Client, staff_member: OrganizationStaff, shown: str | None
) -> None:
    url = _url("organization", staff_member)
    data: dict[str, t.Any] = {**_parse(admin.get(url)), CREATE_EVENT: "on"}
    before = _stored(staff_member)
    del data[SHOWN]
    if shown is not None:
        data[SHOWN] = shown

    response = admin.post(url, data)

    assert response.status_code == 200
    assert STALE in _errors(response)
    assert _stored(staff_member) == before


def test_organization_page_can_remove_a_right(admin: Client, staff_member: OrganizationStaff) -> None:
    url = _url("organization", staff_member)
    data = _parse(admin.get(url))
    del data["staff_memberships-0-default_manage_tickets"]  # an unticked checkbox posts nothing

    response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _stored(staff_member)["default"] == {**staff_member.permissions["default"], "manage_tickets": False}


def test_organization_page_still_adds_and_removes_staff(
    admin: Client, staff_member: OrganizationStaff, nonmember_user: RevelUser
) -> None:
    url = _url("organization", staff_member)
    data = _parse(admin.get(url))

    response = admin.post(
        url, {**data, "staff_memberships-0-DELETE": "on", "staff_memberships-1-user": str(nonmember_user.pk)}
    )

    assert response.status_code == 302, _errors(response)
    staff = OrganizationStaff.objects.get(organization=staff_member.organization)
    assert staff.user == nonmember_user
    assert staff.permissions["default"] == PermissionMap().model_dump(mode="json")


def test_a_staff_row_adds_one_hidden_input(admin: Client, staff_member: OrganizationStaff) -> None:
    """Django refuses a POST with over 1000 inputs, so a row has one hidden copy and not one per checkbox."""
    data = _parse(admin.get(_url("organization", staff_member)))
    row = {k for k in data if "staff_memberships-0-" in k}
    checked = {k for k in row if "-default_" in k}

    assert row - checked == {f"staff_memberships-0-{name}" for name in ("id", "organization", "user", "shown_default")}
    assert len(checked) == sum(staff_member.permissions["default"].values())


# ---- The staff page ----


def test_staff_page_refuses_an_old_value(admin: Client, staff_member: OrganizationStaff) -> None:
    url = _url("staff", staff_member)
    data = _parse(admin.get(url))
    newer = _store(staff_member, overrides=OVERRIDES)

    response = admin.post(url, data)

    assert response.status_code == 200
    assert STALE in _errors(response)
    assert _stored(staff_member) == newer


def test_staff_page_saves_an_edit_of_the_current_value(admin: Client, staff_member: OrganizationStaff) -> None:
    url = _url("staff", staff_member)
    data = _parse(admin.get(url))
    edited = {**staff_member.permissions, "event_overrides": OVERRIDES}

    response = admin.post(url, {**data, "permissions": json.dumps(edited)})

    assert response.status_code == 302, _errors(response)
    assert _stored(staff_member) == edited


# ---- Locks ----


@pytest.mark.parametrize("page", ["organization", "staff"])
def test_a_save_locks_the_organization_then_the_staff_row(
    admin: Client, staff_member: OrganizationStaff, page: Page
) -> None:
    url = _url(page, staff_member)
    data = _parse(admin.get(url))

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    locks = [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
    assert ['"events_organizationstaff"' in sql for sql in locks[:2]] == [False, True]
    assert 'FROM "events_organization"' in locks[0]


@pytest.mark.parametrize("page", ["organization", "staff"])
def test_a_user_who_cannot_change_the_object_takes_no_lock(
    client: Client, revel_user_factory: t.Any, staff_member: OrganizationStaff, page: Page
) -> None:
    viewer = revel_user_factory(is_staff=True)
    codename = "view_organization" if page == "organization" else "view_organizationstaff"
    viewer.user_permissions.add(Permission.objects.get(content_type__app_label="events", codename=codename))
    client.force_login(viewer)

    with CaptureQueriesContext(connection) as ctx:
        response = client.post(_url(page, staff_member), {})

    assert response.status_code == 403
    assert not [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("page", ["organization", "staff"])
def test_a_save_waits_for_a_permission_change_that_is_not_committed(
    admin: Client, staff_member: OrganizationStaff, page: Page
) -> None:
    """The change holds the organization lock while the admin save starts, as an API save does.

    ``transaction=True``: two connections must see each other's commits and wait for each other's locks.
    """
    url = _url(page, staff_member)
    data: dict[str, t.Any] = _parse(admin.get(url))
    if page == "organization":
        data[CREATE_EVENT] = "on"
    changed = threading.Event()
    waited: list[bool] = []

    def change_permissions() -> None:
        try:
            with transaction.atomic():
                Organization.objects.select_for_update(no_key=True).get(pk=staff_member.organization_id)
                _store(staff_member, overrides=OVERRIDES)
                changed.set()
                waited.append(_wait_for_a_blocked_query())
        finally:
            changed.set()
            connection.close()

    thread = threading.Thread(target=change_permissions)
    thread.start()
    assert changed.wait(10)
    response = admin.post(url, data)
    thread.join(20)

    assert waited == [True]
    assert _stored(staff_member)["event_overrides"] == OVERRIDES
    if page == "organization":
        assert response.status_code == 302, _errors(response)
        assert _stored(staff_member)["default"]["create_event"] is True
    else:
        assert STALE in _errors(response)


def _wait_for_a_blocked_query() -> bool:
    """Whether another query of this database waits for a lock within ten seconds."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return True
        time.sleep(0.05)
    return False
