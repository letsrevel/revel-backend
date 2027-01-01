"""The EventRSVP admin changelist: newest first, filters, search (#1793)."""

import json
import typing as t
from datetime import timedelta

import pytest
from django.contrib.admin.sites import site
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.admin.event import EventRSVPAdmin
from events.models import Event, EventRSVP, Organization

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _plain_static(settings: t.Any) -> None:
    """Render admin pages without the staticfiles manifest."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


URL = "admin:events_eventrsvp_changelist"


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    """A client logged in as a superuser."""
    client = Client()
    client.force_login(superuser)
    return client


def _rsvp(event: Event, username: str, age_days: int, **kwargs: t.Any) -> EventRSVP:
    user = RevelUser.objects.create_user(username=username, email=f"{username}@example.com", password="pw")
    rsvp = EventRSVP.objects.create(event=event, user=user, status=kwargs.pop("status", "yes"), **kwargs)
    EventRSVP.objects.filter(pk=rsvp.pk).update(created_at=timezone.now() - timedelta(days=age_days))
    return rsvp


def _ids(response: t.Any) -> list[t.Any]:
    return [r.pk for r in response.context["cl"].result_list]


def test_changelist_lists_newest_first_by_default(admin_client: Client, event: Event) -> None:
    """With no sort chosen, the newest RSVP is at the top (ages are not in pk or insert order)."""
    ages = {"a": 7, "b": 2, "c": 9, "d": 1, "e": 5, "f": 3}
    rsvps = {name: _rsvp(event, name, age) for name, age in ages.items()}

    response = admin_client.get(reverse(URL))

    assert response.status_code == 200
    expected = [rsvps[name].pk for name in sorted(ages, key=ages.__getitem__)]
    assert _ids(response) == expected


def test_status_and_source_filters(admin_client: Client, event: Event) -> None:
    """The status and source filters return only the matching rows."""
    yes = _rsvp(event, "yes", 1, status="yes")
    no_staff = _rsvp(event, "nostaff", 2, status="no", source=EventRSVP.Source.STAFF)

    assert _ids(admin_client.get(reverse(URL), {"status__exact": "no"})) == [no_staff.pk]
    assert _ids(admin_client.get(reverse(URL), {"source__exact": "self"})) == [yes.pk]
    assert _ids(admin_client.get(reverse(URL), {"source__exact": "staff"})) == [no_staff.pk]


def test_event_filter_and_search(admin_client: Client, event: Event, public_event: Event) -> None:
    """The event filter and the user / event search return the right rows."""
    here = _rsvp(event, "alice", 1)
    there = _rsvp(public_event, "bob", 2)

    assert _ids(admin_client.get(reverse(URL), {"event__id__exact": str(event.pk)})) == [here.pk]
    assert _ids(admin_client.get(reverse(URL), {"q": "bob@example.com"})) == [there.pk]
    assert _ids(admin_client.get(reverse(URL), {"q": "alice"})) == [here.pk]
    assert _ids(admin_client.get(reverse(URL), {"q": public_event.name})) == [there.pk]


def test_changelist_query_count_does_not_grow_with_rows(admin_client: Client, event: Event) -> None:
    """The list makes no per-row queries (list_select_related)."""
    _rsvp(event, "u0", 1)
    admin_client.get(reverse(URL))  # warm caches (content types, session)
    with CaptureQueriesContext(connection) as few:
        admin_client.get(reverse(URL))
    for i in range(1, 6):
        _rsvp(event, f"u{i}", i + 1, note="x" * 200)
    with CaptureQueriesContext(connection) as many:
        admin_client.get(reverse(URL))

    assert len(many) == len(few)


def test_organization_and_created_at_filters_and_date_drilldown(
    admin_client: Client, event: Event, organization: Organization
) -> None:
    """The organization and creation-date filters and the date drill-down narrow the rows."""
    other_org = Organization.objects.create(name="Other", slug="other", owner=organization.owner)
    other_event = Event.objects.create(
        organization=other_org, name="Other Event", slug="other-event", start=event.start, end=event.end
    )
    mine_recent = _rsvp(event, "mine", 1)
    mine_old = _rsvp(event, "mineold", 400)
    theirs = _rsvp(other_event, "theirs", 2)

    by_org = admin_client.get(reverse(URL), {"event__organization__id__exact": str(other_org.pk)})
    assert _ids(by_org) == [theirs.pk]

    since = timezone.localtime(timezone.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    recent = admin_client.get(reverse(URL), {"created_at__gte": since})
    assert set(_ids(recent)) == {mine_recent.pk, theirs.pk}

    old_at = timezone.localtime(EventRSVP.objects.get(pk=mine_old.pk).created_at)
    drill = admin_client.get(reverse(URL), {"created_at__year": old_at.year, "created_at__month": old_at.month})
    assert _ids(drill) == [mine_old.pk]


def test_note_column_is_truncated_and_sortable(admin_client: Client, event: Event) -> None:
    """A long note is cut in the list, an empty note shows a dash, and the column sorts by note."""
    long_rsvp = _rsvp(event, "long", 1, note="x" * 200)
    empty_rsvp = _rsvp(event, "empty", 2)
    model_admin = EventRSVPAdmin(EventRSVP, site)

    assert model_admin.short_note(long_rsvp) == "x" * 59 + "…"
    assert model_admin.short_note(empty_rsvp) == "—"
    response = admin_client.get(reverse(URL), {"o": str(model_admin.list_display.index("short_note") + 1)})
    assert _ids(response) == [empty_rsvp.pk, long_rsvp.pk]


def test_readonly_fields_and_default_ordering_not_on_model(admin_client: Client, event: Event) -> None:
    """Source and timestamps are read-only (shown, not editable); the model keeps no default ordering."""
    rsvp = _rsvp(event, "ro", 1)
    response = admin_client.get(reverse("admin:events_eventrsvp_change", args=[rsvp.pk]))

    assert response.status_code == 200
    assert {"source", "created_at", "updated_at"} <= set(response.context["adminform"].readonly_fields)
    assert not EventRSVP._meta.ordering


# --- staff-added RSVPs are staff-made (#1795) ----------------------------------------------------------------


def test_admin_add_view_stores_a_staff_rsvp(admin_client: Client, event: Event) -> None:
    """An RSVP added in the admin add form has source staff, so it confers no standing."""
    user = RevelUser.objects.create_user(username="guest", email="guest@example.com", password="pw")

    response = admin_client.post(
        reverse("admin:events_eventrsvp_add"), {"event": str(event.pk), "user": str(user.pk), "status": "yes"}
    )

    assert response.status_code == 302
    assert EventRSVP.objects.get(event=event, user=user).source == EventRSVP.Source.STAFF


def test_admin_edit_keeps_the_source_of_a_self_rsvp(admin_client: Client, event: Event) -> None:
    """Editing an existing self RSVP in the admin does not change its source."""
    rsvp = _rsvp(event, "selfer", 1)

    response = admin_client.post(
        reverse("admin:events_eventrsvp_change", args=[rsvp.pk]),
        {
            "event": str(event.pk),
            "user": str(rsvp.user_id),
            "status": "no",
            "note": "changed",
            # The hidden values of the page (#2150).
            "initial-event": str(event.pk),
            "initial-user": str(rsvp.user_id),
            "initial-status": "yes",
            "initial-note": "",
        },
    )

    assert response.status_code == 302
    rsvp.refresh_from_db()
    assert (rsvp.status, rsvp.source) == ("no", EventRSVP.Source.SELF)


def _inline_post(
    superuser: RevelUser,
    event: Event,
    rows: list[dict[str, t.Any]],
    initial: int = 0,
    shown: dict[str, t.Any] | None = None,
) -> t.Any:
    """A bound RSVP inline formset of ``event`` for ``rows`` (the first ``initial`` rows exist already)."""
    from django.test import RequestFactory

    from events.admin.base import EventRSVPInline

    request = RequestFactory().get("/")
    request.user = superuser
    inline = EventRSVPInline(Event, site)
    formset_class = inline.get_formset(request, event)
    prefix = formset_class.get_default_prefix()
    data: dict[str, t.Any] = {
        f"{prefix}-TOTAL_FORMS": str(len(rows)),
        f"{prefix}-INITIAL_FORMS": str(initial),
        f"{prefix}-MIN_NUM_FORMS": "0",
        f"{prefix}-MAX_NUM_FORMS": "1000",
        f"{prefix}-SHOWN": json.dumps(shown or {}),
    }
    for i, row in enumerate(rows):
        data.update({f"{prefix}-{i}-{k}": v for k, v in row.items()})
    return formset_class(data=data, instance=event, prefix=prefix)


def test_event_page_inline_stores_a_staff_rsvp_and_keeps_self_rows(event: Event, superuser: RevelUser) -> None:
    """A row added in the event page inline is staff-made; an edited existing self row stays self."""
    existing = _rsvp(event, "old", 1)
    new_user = RevelUser.objects.create_user(username="newbie", email="newbie@example.com", password="pw")
    shown = {str(existing.pk): {"user": str(existing.user_id), "status": "yes", "note": ""}}  # as shown (#2150)
    formset = _inline_post(
        superuser,
        event,
        [
            {
                "id": str(existing.pk),
                "event": str(event.pk),
                "user": str(existing.user_id),
                "status": "no",
            },
            {"event": str(event.pk), "user": str(new_user.pk), "status": "yes"},
        ],
        initial=1,
        shown=shown,
    )

    assert formset.is_valid(), formset.errors
    formset.save()

    assert EventRSVP.objects.get(event=event, user=new_user).source == EventRSVP.Source.STAFF
    existing.refresh_from_db()
    assert (existing.status, existing.source) == ("no", EventRSVP.Source.SELF)
