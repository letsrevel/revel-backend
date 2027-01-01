"""The other inlines of the event and organization pages keep newer values, and a removed row does not block (#2154)."""

import json
import typing as t
from datetime import timedelta

import pytest
from django.contrib import admin as django_admin
from django.db import connection
from django.db.models import Model
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext

from accounts.models import RevelUser
from events import models
from events.admin.row_guard import ShownRowForm
from events.tests.test_admin.test_staff_permissions_admin_2136 import (
    CREATE_EVENT,
    STALE,
    _errors,
    _parse,
    admin,
    plain_static_storage,
)
from events.tests.test_admin.test_stale_rows_2150 import (
    _change_url,
    _row_of,
    _set,
    _updates,
    invitation,
    org_questionnaire,
    series,
    venue,
)
from questionnaires.models import Questionnaire

__all__ = ["admin", "invitation", "org_questionnaire", "plain_static_storage", "series", "venue"]

pytestmark = pytest.mark.django_db


@pytest.fixture
def waitlist(event: models.Event, member_user: RevelUser) -> models.EventWaitList:
    return models.EventWaitList.objects.create(event=event, user=member_user)


@pytest.fixture
def staff(organization: models.Organization, member_user: RevelUser) -> models.OrganizationStaff:
    """With a right that a new staff row does not have."""
    row = models.OrganizationStaff.objects.create(organization=organization, user=member_user)
    row.permissions["default"]["edit_organization"] = True
    row.save()
    return row


class Row(t.NamedTuple):
    fixture: str
    parent: str
    prefix: str
    edit: tuple[str, str]  # an input of the row and its new value
    newer: dict[str, t.Any]  # what another save changes


ROWS = [
    Row("invitation", "event", "invitations", ("custom_message", "Late"), {"waives_purchase": True}),
    Row("waitlist", "event", "eventwaitlist_set", ("user", "nonmember"), {"user": "public"}),
    Row("series", "organization", "event_series", ("name", "Fridays"), {"slug": "newer"}),
    Row("venue", "organization", "venues", ("capacity", "20"), {"name": "Barn"}),
    Row("org_questionnaire", "organization", "org_questionnaires", ("members_exempt", "on"), {"per_event": True}),
    Row("staff", "organization", "staff_memberships", ("default_create_event", "on"), {"user": "public"}),
]


class Page(t.NamedTuple):
    obj: t.Any
    url: str
    data: dict[str, t.Any]
    row: str  # the input name prefix of the row


def _open(admin: Client, request: pytest.FixtureRequest, row: Row) -> Page:
    obj = request.getfixturevalue(row.fixture)
    url = _change_url(getattr(obj, row.parent))
    data: dict[str, t.Any] = _parse(admin.get(url))
    return Page(obj, url, data, _row_of(data, row.prefix, obj))


def _real(request: pytest.FixtureRequest, value: str) -> str:
    """A ``<name>_user`` fixture becomes its primary key."""
    if value in ("nonmember", "public"):
        return str(request.getfixturevalue(f"{value}_user").pk)
    return value


def _newer(request: pytest.FixtureRequest, row: Row, obj: Model) -> dict[str, t.Any]:
    values = {
        name: request.getfixturevalue("public_user") if value == "public" else value
        for name, value in row.newer.items()
    }
    _set(obj, **values)
    return values


def _stored(obj: Model) -> Model:
    return type(obj)._default_manager.get(pk=obj.pk)


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r.fixture)
def test_an_untouched_row_keeps_a_newer_value(admin: Client, request: pytest.FixtureRequest, row: Row) -> None:
    page = _open(admin, request, row)
    newer = _newer(request, row, page.obj)

    response = admin.post(page.url, {**page.data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    stored = _stored(page.obj)
    assert {name: getattr(stored, name) for name in newer} == newer
    assert getattr(page.obj, row.parent).__class__.objects.get(pk=getattr(page.obj, row.parent).pk).name == "Renamed"


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r.fixture)
def test_a_current_row_can_be_edited(admin: Client, request: pytest.FixtureRequest, row: Row) -> None:
    page = _open(admin, request, row)
    name, value = row.edit[0], _real(request, row.edit[1])

    response = admin.post(page.url, {**page.data, page.row + name: value})

    assert response.status_code == 302, _errors(response)
    stored: t.Any = _stored(page.obj)
    if row.fixture == "staff":
        assert stored.permissions["default"]["create_event"] is True
    elif name == "user":
        assert str(stored.user_id) == value
    else:
        assert str(getattr(stored, name)) == ("True" if value == "on" else value)


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r.fixture)
def test_a_stale_edit_is_refused(admin: Client, request: pytest.FixtureRequest, row: Row) -> None:
    page = _open(admin, request, row)
    newer = _newer(request, row, page.obj)

    response = admin.post(page.url, {**page.data, page.row + row.edit[0]: _real(request, row.edit[1])})

    assert response.status_code == 200
    assert STALE in _errors(response)
    stored = _stored(page.obj)
    assert {name: getattr(stored, name) for name in newer} == newer


@pytest.mark.parametrize("ticked", [False, True])
@pytest.mark.parametrize("row", ROWS, ids=lambda r: r.fixture)
def test_a_removed_untouched_row_does_not_block(
    admin: Client, request: pytest.FixtureRequest, row: Row, ticked: bool
) -> None:
    page = _open(admin, request, row)
    parent = getattr(page.obj, row.parent)
    type(page.obj)._default_manager.filter(pk=page.obj.pk).delete()
    if ticked:
        page.data[f"{page.row}DELETE"] = "on"

    response = admin.post(page.url, {**page.data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    assert type(parent).objects.get(pk=parent.pk).name == "Renamed"
    assert not type(page.obj)._default_manager.filter(pk=page.obj.pk).exists()


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r.fixture)
def test_a_removed_edited_row_is_refused(admin: Client, request: pytest.FixtureRequest, row: Row) -> None:
    page = _open(admin, request, row)
    type(page.obj)._default_manager.filter(pk=page.obj.pk).delete()

    response = admin.post(page.url, {**page.data, page.row + row.edit[0]: _real(request, row.edit[1])})

    assert response.status_code == 200
    assert _errors(response)
    assert not type(page.obj)._default_manager.all().exists()


@pytest.mark.parametrize("change", ["right removed", "user changed"])
def test_a_removed_staff_row_with_another_edit_is_refused(
    admin: Client, request: pytest.FixtureRequest, nonmember_user: RevelUser, change: str
) -> None:
    page = _open(admin, request, ROWS[-1])
    page.obj.delete()
    if change == "right removed":
        del page.data[f"{page.row}default_manage_tickets"]
    else:
        page.data[f"{page.row}user"] = str(nonmember_user.pk)

    response = admin.post(page.url, page.data)

    assert response.status_code == 200
    assert not models.OrganizationStaff.objects.exists()


def test_a_stale_staff_row_has_one_error(admin: Client, request: pytest.FixtureRequest, public_user: RevelUser) -> None:
    page = _open(admin, request, ROWS[-1])
    _set(page.obj, user=public_user, permissions={"default": {}, "event_overrides": {}})

    response = admin.post(page.url, {**page.data, CREATE_EVENT: "on"})

    assert _errors(response).count(STALE) == 1


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r.fixture)
def test_a_row_adds_no_hidden_input(admin: Client, request: pytest.FixtureRequest, row: Row) -> None:
    """Django refuses a POST with over 1000 inputs. Only the staff row has its one ``shown_default``."""
    page = _open(admin, request, row)

    hidden = [k for k in page.data if k.startswith(f"initial-{page.row}")]
    hidden += [k for k in page.data if k.startswith(page.row) and "shown" in k]
    assert hidden == ([f"{page.row}shown_default"] if row.fixture == "staff" else [])
    assert len(page.data[f"{row.prefix}-SHOWN"]) == 1


def test_waives_purchase_that_was_set_later_is_kept_when_another_row_is_edited(
    admin: Client, invitation: models.EventInvitation, nonmember_user: RevelUser
) -> None:
    other = models.EventInvitation.objects.create(event=invitation.event, user=nonmember_user)
    url = _change_url(invitation.event)
    data: dict[str, t.Any] = _parse(admin.get(url))
    _set(invitation, waives_purchase=True)

    response = admin.post(url, {**data, _row_of(data, "invitations", other) + "custom_message": "Hi"})

    assert response.status_code == 302, _errors(response)
    invitation.refresh_from_db()
    assert invitation.waives_purchase is True
    other.refresh_from_db()
    assert other.custom_message == "Hi"


# ---- Many-to-many values ----


def _second(name: str, obj: t.Any) -> Model:
    """A second value of the many-to-many field ``name`` of ``obj``."""
    if name == "tiers":
        return models.TicketTier.objects.create(event=obj.event, name="Second")
    if name == "events":
        return models.Event.objects.create(
            organization=obj.organization, name="Second", slug="second", start=obj.events.get().start
        )
    return models.EventSeries.objects.create(organization=obj.organization, name="Second", slug="second")


def _values(obj: t.Any, name: str) -> set[str]:
    return {str(pk) for pk in type(obj).objects.get(pk=obj.pk).__getattribute__(name).values_list("pk", flat=True)}


MANY = [
    ("invitation", "event", "invitations", "tiers", "custom_message"),
    ("org_questionnaire", "organization", "org_questionnaires", "events", "members_exempt"),
    ("org_questionnaire", "organization", "org_questionnaires", "event_series", "members_exempt"),
]


def _posted(name: str, pks: set[str]) -> t.Any:
    """The raw id widget of ``tiers`` posts one text; a select posts a list."""
    return ",".join(sorted(pks)) if name == "tiers" else sorted(pks)


@pytest.mark.parametrize(("fixture", "parent", "prefix", "name", "other"), MANY)
@pytest.mark.parametrize("edit", ["none", "values", "other field"])
def test_a_many_to_many_value_that_changed_later(
    admin: Client,
    request: pytest.FixtureRequest,
    fixture: str,
    parent: str,
    prefix: str,
    name: str,
    other: str,
    edit: str,
) -> None:
    """An untouched row keeps the newer set; an edit of the stale row is refused."""
    obj = request.getfixturevalue(fixture)
    second = _second(name, obj)
    url = _change_url(getattr(obj, parent))
    data: dict[str, t.Any] = _parse(admin.get(url))
    row = _row_of(data, prefix, obj)
    getattr(obj, name).add(second)
    newer = _values(obj, name)
    if edit == "values":
        data[row + name] = _posted(name, set())
    elif edit == "other field":
        data[row + other] = "on"

    response = admin.post(url, data)

    assert response.status_code == (302 if edit == "none" else 200), _errors(response)
    assert edit == "none" or STALE in _errors(response)
    assert _values(obj, name) == newer


@pytest.mark.parametrize(("fixture", "parent", "prefix", "name", "other"), MANY)
def test_a_current_many_to_many_value_can_be_edited(
    admin: Client, request: pytest.FixtureRequest, fixture: str, parent: str, prefix: str, name: str, other: str
) -> None:
    obj = request.getfixturevalue(fixture)
    second = _second(name, obj)
    url = _change_url(getattr(obj, parent))
    data: dict[str, t.Any] = _parse(admin.get(url))
    wanted = _values(obj, name) | {str(second.pk)}

    response = admin.post(url, {**data, _row_of(data, prefix, obj) + name: _posted(name, wanted)})

    assert response.status_code == 302, _errors(response)
    assert _values(obj, name) == wanted


@pytest.mark.parametrize("age", [None, timedelta(days=1, hours=2, microseconds=5), timedelta(seconds=30)])
@pytest.mark.parametrize("flag", [False, True])
def test_an_unedited_questionnaire_row_is_not_written(
    admin: Client, org_questionnaire: models.OrganizationQuestionnaire, age: timedelta | None, flag: bool
) -> None:
    _set(org_questionnaire, max_submission_age=age, members_exempt=flag, per_event=flag, requires_evaluation=flag)
    url = _change_url(org_questionnaire.organization)
    data = _parse(admin.get(url))

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _updates(ctx, org_questionnaire) == []


def _add_row(fixture: str, obj: t.Any, user: RevelUser, index: int) -> None:
    if fixture == "invitation":
        invited = models.EventInvitation.objects.create(event=obj.event, user=user)
        invited.tiers.set(obj.tiers.all())
    else:
        row = models.OrganizationQuestionnaire.objects.create(
            organization=obj.organization, questionnaire=Questionnaire.objects.create(name=f"Q{index}")
        )
        row.events.set(obj.events.all())
        row.event_series.set(obj.event_series.all())


@pytest.mark.parametrize(("fixture", "parent"), [("invitation", "event"), ("org_questionnaire", "organization")])
def test_the_rows_add_no_many_to_many_query(
    admin: Client, request: pytest.FixtureRequest, revel_user_factory: t.Any, fixture: str, parent: str
) -> None:
    obj = request.getfixturevalue(fixture)
    url = _change_url(getattr(obj, parent))
    through = [f'"{field.remote_field.through._meta.db_table}"' for field in obj._meta.many_to_many]

    def count() -> tuple[int, int]:
        with CaptureQueriesContext(connection) as get:
            data = _parse(admin.get(url))
        with CaptureQueriesContext(connection) as post:
            response = admin.post(url, data)
        assert response.status_code == 302, _errors(response)
        get_count, post_count = (
            sum(any(table in q["sql"] for table in through) for q in ctx.captured_queries) for ctx in (get, post)
        )
        return get_count, post_count

    one = count()
    for index in range(3):
        _add_row(fixture, obj, revel_user_factory(), index)

    assert count() == one
    assert one[0] > 0


# ---- An untouched row that links to a deleted object ----


class Linked(t.NamedTuple):
    parent: str
    prefix: str
    edit: tuple[str, str]  # an input of the row and its new value


LINKED = {
    "invitation": Linked("event", "invitations", ("custom_message", "Late")),
    "org_questionnaire": Linked("organization", "org_questionnaires", ("members_exempt", "on")),
    "organization_membership": Linked("organization", "memberships", ("status", "paused")),
}


def _open_then_delete_the_linked_object(
    admin: Client, request: pytest.FixtureRequest, name: str
) -> tuple[t.Any, str, dict[str, t.Any], str]:
    obj = request.getfixturevalue(name)
    if name == "organization_membership":
        linked: Model = models.MembershipTier.objects.create(organization=obj.organization, name="Gold")
        _set(obj, tier=linked)
    else:
        linked = obj.tiers.get() if name == "invitation" else obj.event_series.get()
    url = _change_url(getattr(obj, LINKED[name].parent))
    data: dict[str, t.Any] = _parse(admin.get(url))
    linked.delete()
    return obj, url, data, _row_of(data, LINKED[name].prefix, obj)


@pytest.mark.parametrize("name", LINKED)
def test_an_untouched_row_with_a_deleted_link_does_not_block_and_is_not_written(
    admin: Client, request: pytest.FixtureRequest, name: str
) -> None:
    obj, url, data, _ = _open_then_delete_the_linked_object(admin, request, name)
    tables = [obj._meta.db_table, *(f.remote_field.through._meta.db_table for f in obj._meta.many_to_many)]

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    parent = getattr(obj, LINKED[name].parent)
    assert type(parent).objects.get(pk=parent.pk).name == "Renamed"
    written = tuple(f'{verb} "{table}"' for verb in ("UPDATE", "INSERT INTO", "DELETE FROM") for table in tables)
    assert [q["sql"] for q in ctx.captured_queries if q["sql"].startswith(written)] == []


@pytest.mark.parametrize("name", LINKED)
def test_an_edited_row_with_a_deleted_link_keeps_its_errors(
    admin: Client, request: pytest.FixtureRequest, name: str
) -> None:
    obj, url, data, row = _open_then_delete_the_linked_object(admin, request, name)
    before = type(obj).objects.filter(pk=obj.pk).values().get()
    field, value = LINKED[name].edit

    response = admin.post(url, {**data, row + field: value})

    assert response.status_code == 200
    assert "Select a valid choice" in _errors(response)
    assert type(obj).objects.filter(pk=obj.pk).values().get() == before


@pytest.mark.parametrize("name", LINKED)
def test_a_new_duplicate_of_an_untouched_row_with_a_deleted_link_is_a_form_error(
    admin: Client, request: pytest.FixtureRequest, name: str
) -> None:
    obj, url, data, row = _open_then_delete_the_linked_object(admin, request, name)
    prefix = LINKED[name].prefix
    new = f"{prefix}-{int(data[f'{prefix}-TOTAL_FORMS'][0]) - 1}-"
    unique = "questionnaire" if name == "org_questionnaire" else "user"
    assert new != row
    data[new + unique] = data[row + unique]
    if name == "organization_membership":
        data[new + "status"] = "active"

    response = admin.post(url, data)

    assert response.status_code == 200
    one_to_one = name == "org_questionnaire"  # its form finds the stored row before the formset compares the rows
    assert ("already exists" if one_to_one else "Please correct the duplicate values below.") in _errors(response)
    assert "Select a valid choice" not in _errors(response)
    assert type(obj).objects.count() == 1


@pytest.mark.parametrize("taken", [True, False])
@pytest.mark.parametrize(
    ("fixture", "parent", "prefix"),
    [
        ("invitation", "event", "invitations"),
        ("staff", "organization", "staff_memberships"),
        ("organization_membership", "organization", "memberships"),
    ],
)
def test_a_new_row_is_compared_with_the_stored_user_of_an_untouched_row(
    admin: Client,
    request: pytest.FixtureRequest,
    public_user: RevelUser,
    fixture: str,
    parent: str,
    prefix: str,
    taken: bool,
) -> None:
    """Another save changed the user of the row: the new user is taken, and the one that the page showed is free."""
    page = _open(admin, request, Row(fixture, parent, prefix, ("", ""), {}))
    shown_user = page.obj.user
    _set(page.obj, user=public_user)
    new = f"{prefix}-{int(page.data[f'{prefix}-TOTAL_FORMS'][0]) - 1}-"
    assert new != page.row
    page.data[new + "user"] = str((public_user if taken else shown_user).pk)
    if fixture == "organization_membership":
        page.data[new + "status"] = "active"

    response = admin.post(page.url, page.data)

    assert response.status_code == (200 if taken else 302), _errors(response)
    if taken:
        assert "Please correct the duplicate values below." in _errors(response)
    users = type(page.obj)._default_manager.values_list("user", flat=True)
    assert set(users) == ({public_user.pk} if taken else {public_user.pk, shown_user.pk})
    assert _stored(page.obj).user == public_user  # type: ignore[attr-defined]


def test_two_untouched_rows_with_an_invalid_unique_value_are_not_duplicates(
    admin: Client, organization: models.Organization
) -> None:
    """Without the invalid slugs, Django would compare only the organization of the two rows."""
    for name in ("One", "Two"):
        row = models.Venue.objects.create(organization=organization, name=name)
        _set(row, slug=f"not a slug {name}")
    url = _change_url(organization)
    data: dict[str, t.Any] = _parse(admin.get(url))

    response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    organization.refresh_from_db()
    assert organization.name == "Renamed"


@pytest.mark.parametrize("forged", [False, True])
def test_a_forged_shown_value_does_not_write_an_invalid_value(admin: Client, venue: models.Venue, forged: bool) -> None:
    """With an honest shown value the changed value is validated. With a forged one the row is not written."""
    url = _change_url(venue.organization)
    data: dict[str, t.Any] = _parse(admin.get(url))
    data[_row_of(data, "venues", venue) + "capacity"] = "-5"
    if forged:
        shown = json.loads(data["venues-SHOWN"][0])
        shown[str(venue.pk)]["capacity"] = "-5"
        data["venues-SHOWN"] = json.dumps(shown)

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == (302 if forged else 200), _errors(response)
    assert _updates(ctx, venue) == []
    venue.refresh_from_db()
    assert venue.capacity == 10


# ---- The single pages ----


def test_invitation_page_saves_and_guards_its_tiers(admin: Client, invitation: models.EventInvitation) -> None:
    second = _second("tiers", invitation)
    url = _change_url(invitation)
    data: dict[str, t.Any] = _parse(admin.get(url))
    both = _values(invitation, "tiers") | {str(second.pk)}

    response = admin.post(url, {**data, "tiers": sorted(both)})

    assert response.status_code == 302, _errors(response)
    assert _values(invitation, "tiers") == both
    # The page of the first GET is stale now: a save of it must not drop the second tier.
    stale = admin.post(url, data)
    assert stale.status_code == 200
    assert STALE in _errors(stale)
    assert _values(invitation, "tiers") == both


# ---- Every guarded form guards all that it shows ----


def test_every_shown_row_inline_guards_all_its_model_fields(superuser: RevelUser) -> None:
    request = RequestFactory().get("/")
    request.user = superuser
    checked: set[type[Model]] = set()
    for model_admin in django_admin.site._registry.values():
        for inline in model_admin.get_inline_instances(request):
            formset = inline.get_formset(request)
            form = formset.form
            if not issubclass(form, ShownRowForm):
                continue
            editable = {f.name for f in [*inline.model._meta.fields, *inline.model._meta.many_to_many] if f.editable}
            editable.discard(t.cast(t.Any, formset).fk.name)  # the formset sets the parent itself
            assert set(form.base_fields) & editable <= set(form.guarded_fields), form
            checked.add(inline.model)

    assert checked >= {
        models.EventInvitation,
        models.EventWaitList,
        models.EventSeries,
        models.Venue,
        models.OrganizationQuestionnaire,
        models.OrganizationStaff,
    }
