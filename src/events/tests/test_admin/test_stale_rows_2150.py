"""An admin page that was opened earlier does not write old values back (#2150)."""

import json
import re
import typing as t
import uuid
from datetime import timedelta

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import Permission
from django.db import connection
from django.db.models import Model
from django.db.models.signals import pre_save
from django.forms.models import inlineformset_factory
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events import models
from events.admin.base import EventRSVPRowForm, PartialSaveRowsFormSet
from events.admin.row_guard import STALE_VALUE_MESSAGE
from events.tests.test_admin.test_staff_permissions_admin_2136 import (
    STALE,
    _errors,
    _parse,
    admin,
    plain_static_storage,
)
from questionnaires.models import Questionnaire

__all__ = ["admin", "plain_static_storage"]

pytestmark = pytest.mark.django_db


def _change_url(obj: Model) -> str:
    return reverse(f"admin:events_{obj._meta.model_name}_change", args=[obj.pk])


def _set(obj: Model, **values: t.Any) -> None:
    """A service changes the stored row after the page was opened."""
    type(obj)._default_manager.filter(pk=obj.pk).update(**values)


@pytest.fixture
def rsvp(event: models.Event, member_user: RevelUser) -> models.EventRSVP:
    return models.EventRSVP.objects.create(event=event, user=member_user, status="yes")


@pytest.fixture
def offer(event: models.Event, member_user: RevelUser) -> models.WaitlistOffer:
    return models.WaitlistOffer.objects.create(
        event=event, user=member_user, expires_at=timezone.now() + timedelta(hours=2), batch_id=uuid.uuid4()
    )


@pytest.mark.parametrize(("row", "stored"), [("rsvp", "no"), ("offer", "claimed")])
def test_event_page_does_not_write_an_untouched_row(
    admin: Client, event: models.Event, request: pytest.FixtureRequest, row: str, stored: str
) -> None:
    obj = request.getfixturevalue(row)
    url = _change_url(event)
    data = _parse(admin.get(url))
    _set(obj, status=stored)

    response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    event.refresh_from_db()
    assert event.name == "Renamed"
    obj.refresh_from_db()
    assert obj.status == stored


@pytest.fixture
def whitelist_request(organization: models.Organization, member_user: RevelUser) -> models.WhitelistRequest:
    entry = models.Blacklist.objects.create(
        organization=organization, first_name="A", last_name="B", created_by=organization.owner
    )
    request = models.WhitelistRequest.objects.create(organization=organization, user=member_user)
    request.matched_blacklist_entries.add(entry)
    return request


@pytest.fixture
def membership_request(
    organization: models.Organization, member_user: RevelUser
) -> models.OrganizationMembershipRequest:
    return models.OrganizationMembershipRequest.objects.create(organization=organization, user=member_user)


@pytest.fixture
def invitation_request(event: models.Event, member_user: RevelUser) -> models.EventInvitationRequest:
    return models.EventInvitationRequest.objects.create(event=event, user=member_user)


@pytest.fixture
def record(organization: models.Organization) -> models.MembershipRecord:
    return models.MembershipRecord.objects.create(
        organization=organization,
        full_name="Ada",
        valid_from=timezone.now() - timedelta(days=9),
        source=models.MembershipRecord.Source.MANUAL,
    )


@pytest.fixture
def membership_tier(organization: models.Organization) -> models.MembershipTier:
    return models.MembershipTier.objects.create(organization=organization, name="Gold", description="One\nTwo ")


@pytest.fixture
def invitation(event: models.Event, member_user: RevelUser) -> models.EventInvitation:
    invitation = models.EventInvitation.objects.create(event=event, user=member_user)
    invitation.tiers.add(models.TicketTier.objects.create(event=event, name="Invited"))
    return invitation


@pytest.fixture
def series(organization: models.Organization) -> models.EventSeries:
    return models.EventSeries.objects.create(organization=organization, name="Mondays", slug="mondays")


@pytest.fixture
def venue(organization: models.Organization) -> models.Venue:
    return models.Venue.objects.create(organization=organization, name="Hall", slug="hall", capacity=10)


@pytest.fixture
def org_questionnaire(
    organization: models.Organization, event: models.Event, series: models.EventSeries
) -> models.OrganizationQuestionnaire:
    """It holds a duration and both many-to-many values."""
    row = models.OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=Questionnaire.objects.create(name="Entry"),
        max_submission_age=timedelta(days=1, hours=2, microseconds=5),
    )
    row.events.add(event)
    row.event_series.add(series)
    return row


@pytest.mark.parametrize(
    ("row", "values"),
    [
        ("rsvp", {"status": "no"}),
        ("offer", {"status": "claimed"}),
        ("whitelist_request", {"status": "approved"}),
        ("membership_request", {"status": "rejected"}),
        ("invitation_request", {"status": "rejected"}),
        ("record", {"valid_until": timezone.now(), "ended_reason": "left"}),
        ("membership_tier", {"name": "Platinum"}),
        ("invitation", {"waives_purchase": True}),
    ],
)
def test_single_row_page_keeps_a_value_that_changed(
    admin: Client, request: pytest.FixtureRequest, row: str, values: dict[str, t.Any]
) -> None:
    obj = request.getfixturevalue(row)
    url = _change_url(obj)
    data = _parse(admin.get(url))
    _set(obj, **values)

    admin.post(url, data)

    obj.refresh_from_db()
    assert {name: getattr(obj, name) for name in values} == values


@pytest.mark.parametrize("edit", [{}, {"name": "Renamed"}])
def test_organization_page_ignores_a_tier_row_that_was_removed(
    admin: Client, organization: models.Organization, edit: dict[str, str]
) -> None:
    tier = models.MembershipTier.objects.create(organization=organization, name="Gold")
    url = _change_url(organization)
    data = _parse(admin.get(url))
    tier.delete()

    response = admin.post(url, {**data, **edit})

    assert response.status_code == 302, _errors(response)


def test_organization_page_does_not_write_an_untouched_tier_row(
    admin: Client, organization: models.Organization
) -> None:
    tier = models.MembershipTier.objects.create(organization=organization, name="Gold")
    url = _change_url(organization)
    data = _parse(admin.get(url))
    _set(tier, name="Platinum")

    response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)
    tier.refresh_from_db()
    assert tier.name == "Platinum"


def test_event_page_ignores_a_ticket_tier_row_that_was_removed(admin: Client, event: models.Event) -> None:
    tier = models.TicketTier.objects.create(event=event, name="Early")
    url = _change_url(event)
    data = _parse(admin.get(url))
    tier.delete()

    response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)


# ---- The single-row pages ----

SINGLE_ROWS: list[tuple[str, str, str]] = [
    ("rsvp", "note", "Late"),
    ("offer", "is_cutoff_batch", "on"),
    ("whitelist_request", "message", "Please"),
    ("membership_request", "message", "Please"),
    ("invitation_request", "message", "Please"),
    ("record", "full_name", "Grace"),
    ("membership_tier", "name", "Silver"),
    ("invitation", "custom_message", "Welcome"),
]


def _updates(ctx: CaptureQueriesContext, obj: Model) -> list[str]:
    """The ``SET`` part of each ``UPDATE`` of the table of ``obj``."""
    start = f'UPDATE "{obj._meta.db_table}" SET '
    return [q["sql"].split(" WHERE ")[0] for q in ctx.captured_queries if q["sql"].startswith(start)]


@pytest.mark.parametrize(("row", "name", "value"), SINGLE_ROWS)
def test_single_row_page_saves_a_current_page(
    admin: Client, request: pytest.FixtureRequest, row: str, name: str, value: str
) -> None:
    """The record and the offer hold microseconds, and the whitelist request holds a many-to-many value."""
    obj = request.getfixturevalue(row)
    if row == "record":
        _set(obj, valid_until=timezone.now())
    url = _change_url(obj)

    unedited = admin.post(url, _parse(admin.get(url)))
    assert unedited.status_code == 302, _errors(unedited)
    data: dict[str, t.Any] = _parse(admin.get(url))
    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, {**data, name: value})

    assert response.status_code == 302, _errors(response)
    obj.refresh_from_db()
    assert getattr(obj, name) == (True if value == "on" else value)
    # Only the form columns are written: a plain ``save()`` would also write ``created_at``.
    (update,) = _updates(ctx, obj)
    assert f'"{name}" = ' in update
    assert '"created_at" = ' not in update
    if row == "whitelist_request":
        assert obj.matched_blacklist_entries.count() == 1


@pytest.mark.parametrize(
    ("row", "values"),
    [
        ("rsvp", {"status": "no"}),
        ("offer", {"status": "claimed"}),
        ("whitelist_request", {"status": "approved"}),
        ("membership_request", {"status": "rejected"}),
        ("invitation_request", {"status": "rejected"}),
        ("record", {"ended_reason": "left", "valid_until": timezone.now()}),
        ("membership_tier", {"name": "Platinum"}),
        ("invitation", {"waives_purchase": True}),
    ],
)
def test_single_row_page_refuses_a_stale_page(
    admin: Client, request: pytest.FixtureRequest, row: str, values: dict[str, t.Any]
) -> None:
    obj = request.getfixturevalue(row)
    url = _change_url(obj)
    data = _parse(admin.get(url))
    _set(obj, **values)

    response = admin.post(url, data)

    assert response.status_code == 200
    assert STALE in _errors(response)


# ---- The inlines that have one hidden input ----


class Inline(t.NamedTuple):
    row: str  # fixture
    parent: str  # the model field of the parent object
    prefix: str
    name: str  # the edited field
    value: str
    other: dict[str, t.Any]  # what another save changes


INLINES = [
    Inline("rsvp", "event", "rsvps", "note", "Late", {"status": "no"}),
    Inline("offer", "event", "waitlist_offers", "status", "revoked", {"status": "claimed"}),
    Inline("membership_tier", "organization", "tiers", "name", "Silver", {"name": "Platinum"}),
    Inline("invitation", "event", "invitations", "custom_message", "Late", {"waives_purchase": True}),
    Inline("series", "organization", "event_series", "name", "Fridays", {"slug": "newer"}),
    Inline("venue", "organization", "venues", "name", "Barn", {"capacity": 99}),
    Inline(
        "org_questionnaire",
        "organization",
        "org_questionnaires",
        "questionnaire_type",
        "feedback",
        {"per_event": True},
    ),
]


def _row_of(data: dict[str, t.Any], prefix: str, obj: Model) -> str:
    """The input name prefix of the inline row of ``obj``."""
    total = int(data[f"{prefix}-TOTAL_FORMS"][0])
    return next(f"{prefix}-{i}-" for i in range(total) if data.get(f"{prefix}-{i}-id") == [str(obj.pk)])


def _open(admin: Client, request: pytest.FixtureRequest, inline: Inline) -> tuple[t.Any, str, dict[str, t.Any], str]:
    """The object, the parent page, its posted data and the input name prefix of the row."""
    obj = request.getfixturevalue(inline.row)
    url = _change_url(getattr(obj, inline.parent))
    data: dict[str, t.Any] = _parse(admin.get(url))
    return obj, url, data, _row_of(data, inline.prefix, obj)


@pytest.mark.parametrize("inline", INLINES, ids=lambda i: i.row)
def test_inline_saves_an_edit_of_a_current_row(admin: Client, request: pytest.FixtureRequest, inline: Inline) -> None:
    obj, url, data, row = _open(admin, request, inline)

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, {**data, f"{row}{inline.name}": inline.value})

    assert response.status_code == 302, _errors(response)
    obj.refresh_from_db()
    assert getattr(obj, inline.name) == inline.value
    (update,) = _updates(ctx, obj)
    assert '"created_at" = ' not in update
    assert '"source" = ' not in update  # an RSVP keeps its origin
    if isinstance(obj, models.EventRSVP):
        assert obj.source == models.EventRSVP.Source.SELF


@pytest.mark.parametrize("inline", INLINES, ids=lambda i: i.row)
def test_inline_refuses_an_edit_of_a_stale_row(admin: Client, request: pytest.FixtureRequest, inline: Inline) -> None:
    obj, url, data, row = _open(admin, request, inline)
    _set(obj, **inline.other)

    response = admin.post(url, {**data, f"{row}{inline.name}": inline.value})

    assert response.status_code == 200
    assert STALE in _errors(response)
    obj.refresh_from_db()
    assert {name: getattr(obj, name) for name in inline.other} == inline.other


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("inline", INLINES, ids=lambda i: i.row)
def test_inline_row_that_was_removed(
    admin: Client, request: pytest.FixtureRequest, inline: Inline, edited: bool
) -> None:
    obj, url, data, row = _open(admin, request, inline)
    type(obj)._default_manager.filter(pk=obj.pk).delete()
    if edited:
        data[f"{row}{inline.name}"] = inline.value

    response = admin.post(url, data)

    assert response.status_code == (200 if edited else 302), _errors(response)
    assert not type(obj)._default_manager.filter(pk=obj.pk).exists()
    assert not type(obj)._default_manager.filter(**{inline.name: inline.value}).exists()


def test_event_page_fires_no_save_for_an_untouched_rsvp(admin: Client, rsvp: models.EventRSVP) -> None:
    url = _change_url(rsvp.event)
    data = _parse(admin.get(url))
    saved: list[Model] = []

    def receiver(instance: Model, **kwargs: t.Any) -> None:
        saved.append(instance)

    pre_save.connect(receiver, sender=models.EventRSVP)
    try:
        response = admin.post(url, data)
    finally:
        pre_save.disconnect(receiver, sender=models.EventRSVP)

    assert response.status_code == 302, _errors(response)
    assert saved == []


def test_untouched_multi_line_description_posted_with_crlf_is_not_written(
    admin: Client, membership_tier: models.MembershipTier
) -> None:
    url = _change_url(membership_tier.organization)
    data: dict[str, t.Any] = _parse(admin.get(url))
    key = _row_of(data, "tiers", membership_tier) + "description"
    assert "\n" in data[key][0]
    data[key] = data[key][0].replace("\n", "\r\n")

    with CaptureQueriesContext(connection) as ctx:
        response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    assert _updates(ctx, membership_tier) == []


@pytest.mark.parametrize(
    ("inline", "inputs", "shown"),
    [
        (INLINES[0], {"id", "event", "user", "status", "note"}, {"user", "status", "note"}),
        (
            INLINES[1],
            {"id", "event", "user", "status", "expires_at_0", "expires_at_1"},
            {"user", "status", "expires_at", "is_cutoff_batch"},
        ),
        (INLINES[2], {"id", "organization", "name", "description"}, {"name", "description"}),
        (
            INLINES[3],
            {"id", "event", "user", "custom_message", "tiers"},
            {
                *("user", "waives_questionnaire", "waives_purchase", "overrides_max_attendees", "custom_message"),
                *("waives_membership_required", "waives_rsvp_deadline", "waives_apply_deadline", "tiers"),
            },
        ),
        (INLINES[4], {"id", "organization", "name", "slug"}, {"name", "slug"}),
        (INLINES[5], {"id", "organization", "name", "slug", "capacity"}, {"name", "slug", "capacity"}),
        (
            INLINES[6],
            {
                *("id", "organization", "questionnaire", "events", "event_series", "questionnaire_type"),
                *("max_submission_age", "requires_evaluation"),
            },
            {
                *("questionnaire", "events", "event_series", "questionnaire_type", "max_submission_age"),
                *("members_exempt", "per_event", "requires_evaluation"),
            },
        ),
    ],
    ids=[inline.row for inline in INLINES if inline.row != "waitlist"],
)
def test_an_inline_row_adds_no_hidden_input(
    admin: Client, request: pytest.FixtureRequest, inline: Inline, inputs: set[str], shown: set[str]
) -> None:
    """Django refuses a POST with over 1000 inputs: one input per inline holds the shown values of all rows.

    An unchecked box (``is_cutoff_batch``) posts nothing.
    """
    _, _, data, row = _open(admin, request, inline)

    assert {k for k in data if k.startswith((row, f"initial-{row}"))} == {f"{row}{name}" for name in inputs}
    assert len(data[f"{inline.prefix}-SHOWN"]) == 1
    rows = json.loads(data[f"{inline.prefix}-SHOWN"][0])
    assert set(rows[data[f"{row}id"][0]]) == shown


@pytest.mark.parametrize("may_change_rows", [False, True])
def test_a_user_who_cannot_change_the_parent_can_open_both_pages(
    client: Client,
    revel_user_factory: t.Any,
    rsvp: models.EventRSVP,
    offer: models.WaitlistOffer,
    membership_tier: models.MembershipTier,
    may_change_rows: bool,
) -> None:
    viewer = revel_user_factory(is_staff=True)
    rows = ["eventrsvp", "waitlistoffer", "membershiptier"]
    codenames = [f"view_{name}" for name in ["event", "organization", *rows]]
    if may_change_rows:
        codenames += [f"change_{name}" for name in rows]
    viewer.user_permissions.add(*Permission.objects.filter(content_type__app_label="events", codename__in=codenames))
    client.force_login(viewer)

    for obj, field in ((rsvp.event, "field-note"), (membership_tier.organization, "field-name")):
        response = client.get(_change_url(obj))

        assert response.status_code == 200
        assert field in response.content.decode()
        # No cell for ``shown``: the row would not line up with the column headers.
        assert not re.search(r"field-shown\b", response.content.decode())


def _without_a_field(text: str) -> str:
    rows = json.loads(text)
    for row in rows.values():
        row.pop(next(iter(row)))
    return json.dumps(rows)


BROKEN: dict[str, t.Callable[[str], str | None]] = {
    "missing": lambda text: None,
    "not json": lambda text: "not json",
    "list": lambda text: "[]",
    "empty": lambda text: "{}",
    "field missing": _without_a_field,
    "not a string": lambda text: json.dumps({key: dict.fromkeys(row, 1) for key, row in json.loads(text).items()}),
}


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("broken", BROKEN)
@pytest.mark.parametrize("inline", INLINES, ids=lambda i: i.row)
def test_inline_refuses_broken_shown_values(
    admin: Client, request: pytest.FixtureRequest, inline: Inline, broken: str, edited: bool
) -> None:
    obj, url, data, row = _open(admin, request, inline)
    _set(obj, **inline.other)
    key = f"{inline.prefix}-SHOWN"
    text = BROKEN[broken](data.pop(key)[0])
    if text is not None:
        data[key] = text
    if edited:
        data[f"{row}{inline.name}"] = inline.value

    response = admin.post(url, data)

    assert response.status_code == 200
    (formset,) = [f.formset for f in response.context["inline_admin_formsets"] if f.formset.prefix == inline.prefix]
    assert formset.non_form_errors() == [STALE_VALUE_MESSAGE]
    assert STALE in response.content.decode()
    obj.refresh_from_db()
    assert {name: getattr(obj, name) for name in inline.other} == inline.other


@pytest.mark.parametrize("inline", INLINES, ids=lambda i: i.row)
def test_a_refused_page_keeps_the_first_shown_values(
    admin: Client, request: pytest.FixtureRequest, inline: Inline
) -> None:
    obj, url, data, row = _open(admin, request, inline)
    _set(obj, **inline.other)
    key = f"{inline.prefix}-SHOWN"

    response = admin.post(url, {**data, f"{row}{inline.name}": inline.value})
    again = _parse(response)

    assert again[key] == data[key]
    assert admin.post(url, again).status_code == 200
    obj.refresh_from_db()
    assert {name: getattr(obj, name) for name in inline.other} == inline.other


@pytest.mark.parametrize("change", ["rows swapped", "first row removed"])
def test_shown_values_belong_to_the_row_and_not_to_its_position(
    admin: Client, event: models.Event, rsvp: models.EventRSVP, nonmember_user: RevelUser, change: str
) -> None:
    other = models.EventRSVP.objects.create(event=event, user=nonmember_user, status="maybe", note="Other")
    url = _change_url(event)
    data: dict[str, t.Any] = _parse(admin.get(url))
    first, second = sorted([rsvp, other], key=lambda obj: _row_of(data, "rsvps", obj))
    first_row, second_row = _row_of(data, "rsvps", first), _row_of(data, "rsvps", second)
    data[f"{second_row}note"] = "Edited"
    if change == "rows swapped":
        _set(first, status="no")
        names = ["id", "event", "user", "status", "note"]
        values = {name: (data[first_row + name], data[second_row + name]) for name in names}
        for name, (one, two) in values.items():
            data[first_row + name], data[second_row + name] = two, one
    else:
        models.EventRSVP.objects.filter(pk=first.pk).delete()

    response = admin.post(url, data)

    assert response.status_code == 302, _errors(response)
    second.refresh_from_db()
    assert second.note == "Edited"
    if change == "rows swapped":
        first.refresh_from_db()
        assert first.status == "no"
    else:
        assert not models.EventRSVP.objects.filter(pk=first.pk).exists()


@pytest.mark.parametrize("prefix", ["rsvps", "invitations"])
def test_event_page_with_many_rows_can_be_saved(
    admin: Client, event: models.Event, revel_user_factory: t.Any, prefix: str
) -> None:
    tier = models.TicketTier.objects.create(event=event, name="Early") if prefix == "invitations" else None
    # A tier row has many inputs of its own, so fewer invitations fit under the input limit of Django.
    for _ in range(150 if tier is None else 100):
        user = revel_user_factory()
        if prefix == "rsvps":
            models.EventRSVP.objects.create(event=event, user=user, status="yes", note="🎉" * 500)
        elif tier:
            row = models.EventInvitation.objects.create(event=event, user=user, custom_message="🎉" * 500)
            row.tiers.add(tier)
    url = _change_url(event)
    data = _parse(admin.get(url))

    assert len(data[f"{prefix}-SHOWN"][0].encode()) < django_settings.DATA_UPLOAD_MAX_MEMORY_SIZE / 10
    response = admin.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)


def test_a_parent_editor_with_view_only_rows_can_save(
    client: Client,
    revel_user_factory: t.Any,
    rsvp: models.EventRSVP,
    offer: models.WaitlistOffer,
    membership_tier: models.MembershipTier,
) -> None:
    viewer = revel_user_factory(is_staff=True)
    codenames = [f"view_{name}" for name in ("eventrsvp", "waitlistoffer", "membershiptier")]
    codenames += ["view_organization", "change_organization"]
    viewer.user_permissions.add(*Permission.objects.filter(content_type__app_label="events", codename__in=codenames))
    client.force_login(viewer)
    url = _change_url(membership_tier.organization)
    data = _parse(client.get(url))

    response = client.post(url, {**data, "name": "Renamed"})

    assert response.status_code == 302, _errors(response)


def test_an_inline_without_guarded_fields_needs_no_shown_values(rsvp: models.EventRSVP) -> None:
    formset_class = inlineformset_factory(
        models.Event, models.EventRSVP, form=EventRSVPRowForm, formset=PartialSaveRowsFormSet, fields=[]
    )
    data = {"rsvps-TOTAL_FORMS": "1", "rsvps-INITIAL_FORMS": "1", "rsvps-0-id": str(rsvp.pk)}

    formset = formset_class(data=data, instance=rsvp.event)

    assert formset.is_valid(), (formset.errors, formset.non_form_errors())


# ---- The ticket rows, which have one hidden value per field ----


@pytest.fixture
def ticket_tier(event: models.Event) -> models.TicketTier:
    return models.TicketTier.objects.create(event=event, name="Early")


@pytest.fixture
def ticket(ticket_tier: models.TicketTier, member_user: RevelUser) -> models.Ticket:
    return models.Ticket.objects.create(
        event=ticket_tier.event, tier=ticket_tier, user=member_user, guest_name="Ada Lovelace"
    )


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize(
    ("row", "prefix", "name"), [("ticket_tier", "ticket_tiers", "name"), ("ticket", "tickets", "guest_name")]
)
def test_event_page_ticket_row_that_was_removed(
    admin: Client,
    event: models.Event,
    request: pytest.FixtureRequest,
    row: str,
    prefix: str,
    name: str,
    edited: bool,
) -> None:
    obj = request.getfixturevalue(row)
    url = _change_url(event)
    data: dict[str, t.Any] = _parse(admin.get(url))
    key = _row_of(data, prefix, obj) + name
    type(obj)._default_manager.filter(pk=obj.pk).delete()
    if edited:
        data[key] = "Changed"

    response = admin.post(url, data)

    assert response.status_code == (200 if edited else 302), _errors(response)
    assert not type(obj)._default_manager.filter(**{name: "Changed"}).exists()


@pytest.mark.parametrize(
    ("prefix", "name"),
    [("ticket_tiers", "name"), ("tickets", "guest_name"), ("rsvps", "note"), ("waitlist_offers", "status")],
)
def test_an_edit_that_the_page_shown_again_leaves_out_is_not_lost_silently(
    admin: Client,
    event: models.Event,
    ticket_tier: models.TicketTier,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    prefix: str,
    name: str,
) -> None:
    """After a row was removed, Django shows a refused page again without its last row, and that row posts no data."""
    rows: list[Model] = []
    for user in (member_user, nonmember_user):
        if prefix == "ticket_tiers":
            rows.append(models.TicketTier.objects.create(event=event, name=user.username))
        elif prefix == "tickets":
            rows.append(models.Ticket.objects.create(event=event, tier=ticket_tier, user=user, guest_name="Ada"))
        elif prefix == "rsvps":
            rows.append(models.EventRSVP.objects.create(event=event, user=user, status="yes"))
        else:
            expires = timezone.now() + timedelta(hours=2)
            rows.append(
                models.WaitlistOffer.objects.create(event=event, user=user, expires_at=expires, batch_id=uuid.uuid4())
            )
    url = _change_url(event)
    data: dict[str, t.Any] = _parse(admin.get(url))
    first, last = sorted(rows, key=lambda obj: _row_of(data, prefix, obj))
    type(first)._default_manager.filter(pk=first.pk).delete()
    data[_row_of(data, prefix, last) + name] = "revoked" if name == "status" else "Edited"

    refused = admin.post(url, {**data, "name": ""})
    again = admin.post(url, {**_parse(refused), "name": "Renamed"})

    assert refused.status_code == 200
    assert again.status_code == 200
    assert STALE in again.content.decode()  # the left-out row is not on the page, so its own error is not visible
    event.refresh_from_db()
    assert event.name != "Renamed"


def test_a_left_out_view_only_row_does_not_block_the_page(
    client: Client,
    revel_user_factory: t.Any,
    event: models.Event,
    ticket: models.Ticket,
    nonmember_user: RevelUser,
) -> None:
    """Django does not validate the rows of a view-only inline and never writes them."""
    models.Ticket.objects.create(event=event, tier=ticket.tier, user=nonmember_user, guest_name="Grace")
    editor = revel_user_factory(is_staff=True)
    codenames = ["view_event", "change_event", "view_ticket"]
    editor.user_permissions.add(*Permission.objects.filter(content_type__app_label="events", codename__in=codenames))
    client.force_login(editor)
    url = _change_url(event)
    data = _parse(client.get(url))
    models.Ticket.objects.filter(pk=data["tickets-0-id"][0]).delete()

    refused = client.post(url, {**data, "name": ""})
    left = _parse(refused)
    assert "tickets-1-id" not in left
    response = client.post(url, {**left, "name": "Renamed"})

    assert refused.status_code == 200
    assert response.status_code == 302, _errors(response)
