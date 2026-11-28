"""The series pass link admins lock the pass, the tiers and the events before they validate a submit (#1625).

A link and a change of its event (or tier, or pass) cannot both pass the coverage rules: the second one waits for
the first and then sees its committed state.
"""

import typing as t
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.http import QueryDict
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.admin.series_pass import SeriesPassTierLinkAdmin, _posted_ids
from events.models import Event, EventSeries, SeriesPass, SeriesPassTierLink, TicketTier
from events.tests.test_admin.test_event_admin_lock_order_1618 import _post_data_of
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from events.tests.test_series_pass.covered_events import cover


@pytest.fixture
def series_pass(event_series: EventSeries) -> SeriesPass:
    return SeriesPass.objects.create(
        event_series=event_series,
        name="Season",
        price=Decimal("30.00"),
        pro_rata_discount=Decimal("5.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )


@pytest.fixture
def no_manifest_storage(settings: t.Any) -> None:
    """The change page renders unfold's static files, which have no manifest in tests."""
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def _coverable(series: EventSeries, slug: str) -> tuple[Event, TicketTier]:
    event = Event.objects.create(
        organization=series.organization,
        name=f"Event {slug}",
        slug=slug,
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        event_series=series,
        start=timezone.now() + timedelta(days=5),
        status=Event.EventStatus.OPEN,
        requires_ticket=True,
    )
    tier = TicketTier.objects.create(
        event=event, name=f"Tier {slug}", price=Decimal("10.00"), payment_method=TicketTier.PaymentMethod.FREE
    )
    return event, tier


def _link_insert(sql: str) -> bool:
    return sql.startswith('INSERT INTO "events_seriespasstierlink"')


def _make_members_only(event_id: t.Any) -> None:
    with transaction.atomic():
        event = Event.objects.get(pk=event_id)
        event.event_type = Event.EventType.MEMBERS_ONLY
        event.save()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("no_manifest_storage")
@pytest.mark.parametrize("atomic_requests", [True, False], ids=["atomic-requests", "no-atomic-requests"])
def test_an_event_change_waits_for_an_admin_link_until_it_commits(
    superuser: RevelUser, series_pass: SeriesPass, monkeypatch: pytest.MonkeyPatch, atomic_requests: bool
) -> None:
    """Real threads and connections (``transaction=True``): the lock must hold across the commit of the link.

    The admin submit pauses at its link INSERT, so after its lock and before its commit. The event change must
    then wait on that lock. Without the early lock (or with a lock outside the view transaction), the change does not
    wait, commits members-only, and the link commits too: the pass covers a members-only event.

    Without ``ATOMIC_REQUESTS`` the admin's own transaction opens inside ``changeform_view``, so only the view's
    own ``transaction.atomic`` keeps the early lock until the commit. The thread connections read this setting.
    """
    monkeypatch.setitem(connections.settings["default"], "ATOMIC_REQUESTS", atomic_requests)
    event, tier = _coverable(series_pass.event_series, "race")
    client = Client()
    client.force_login(superuser)
    url = reverse("admin:events_seriespasstierlink_add")
    data = {"series_pass": str(series_pass.pk), "event": str(event.pk), "tier": str(tier.pk)}
    pause = _Pause(_link_insert)
    runner = _Runner()

    runner.start("admin", lambda: client.post(url, data).status_code, pause=pause)
    assert pause.reached.wait(timeout=20), "the admin submit never reached its link INSERT"
    change = runner.start("change", lambda: _make_members_only(event.pk))
    try:
        _assert_waits_on_lock(change)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["admin"] == ("ok", 302)
    kind, exc = runner.outcome["change"]
    assert kind == "err" and isinstance(exc, ValidationError), runner.outcome["change"]
    assert "event_type" in exc.message_dict
    assert Event.objects.get(pk=event.pk).event_type == Event.EventType.PUBLIC
    assert SeriesPassTierLink.objects.filter(series_pass=series_pass, event=event).exists()


def _first(sqls: list[str], table: str) -> int:
    return next(i for i, sql in enumerate(sqls) if "FOR NO KEY UPDATE" in sql and f'FROM "{table}"' in sql)


def _pass_change_data(client: Client, series_pass: SeriesPass) -> dict[str, t.Any]:
    """The POST data of an unchanged series pass change page, with its inline links."""
    ctx = client.get(reverse("admin:events_seriespass_change", args=[series_pass.pk])).context
    data: dict[str, t.Any] = {}
    _post_data_of(ctx["adminform"].form, data)
    for inline in ctx["inline_admin_formsets"]:
        formset = inline.formset
        forms = list(formset.initial_forms)
        mgmt = formset.management_form
        data.update(
            {
                mgmt["TOTAL_FORMS"].html_name: len(forms),
                mgmt["INITIAL_FORMS"].html_name: len(forms),
                mgmt["MIN_NUM_FORMS"].html_name: 0,
                mgmt["MAX_NUM_FORMS"].html_name: 1000,
            }
        )
        for form in forms:
            _post_data_of(form, data)
    return data


@pytest.mark.django_db
@pytest.mark.usefixtures("no_manifest_storage")
def test_an_inline_link_submit_locks_pass_then_tiers_then_events_before_its_first_write(
    client: Client, superuser: RevelUser, series_pass: SeriesPass
) -> None:
    covered, covered_tier = cover(series_pass, "inline-old", days=4)
    new_event, new_tier = _coverable(series_pass.event_series, "inline-new")
    client.force_login(superuser)
    data = _pass_change_data(client, series_pass)
    data.update({"tier_links-TOTAL_FORMS": 2, "tier_links-1-event": new_event.pk, "tier_links-1-tier": new_tier.pk})

    with CaptureQueriesContext(connection) as ctx:
        response = client.post(reverse("admin:events_seriespass_change", args=[series_pass.pk]), data)

    assert response.status_code == 302, response.context and [
        response.context["adminform"].form.errors,
        [f.errors for i in response.context["inline_admin_formsets"] for f in i.formset.forms],
    ]
    assert SeriesPassTierLink.objects.filter(series_pass=series_pass, event=new_event).exists()
    sqls = [q["sql"] for q in ctx.captured_queries]
    assert _first(sqls, "events_seriespass") < _first(sqls, "events_tickettier") < _first(sqls, "events_event")
    assert not any(sql.startswith(("UPDATE", "INSERT")) for sql in sqls[: _first(sqls, "events_seriespass")])
    tier_lock = sqls[_first(sqls, "events_tickettier")]
    event_lock = sqls[_first(sqls, "events_event")]
    # The stored and the posted rows are both locked, in one statement each.
    for pk in (covered_tier.pk, new_tier.pk):
        assert str(pk).replace("-", "") in tier_lock.replace("-", "")
    for pk in (covered.pk, new_event.pk):
        assert str(pk).replace("-", "") in event_lock.replace("-", "")


@pytest.mark.django_db
def test_a_submit_without_permission_takes_no_lock(
    client: Client, revel_user_factory: t.Any, series_pass: SeriesPass
) -> None:
    event, tier = _coverable(series_pass.event_series, "no-perm")
    staff = revel_user_factory(is_staff=True)
    client.force_login(staff)

    with CaptureQueriesContext(connection) as ctx:
        response = client.post(
            reverse("admin:events_seriespasstierlink_add"),
            {"series_pass": str(series_pass.pk), "event": str(event.pk), "tier": str(tier.pk)},
        )

    assert response.status_code == 403
    assert not any("FOR NO KEY UPDATE" in q["sql"] for q in ctx.captured_queries)
    assert not SeriesPassTierLink.objects.filter(event=event).exists()


def test_bad_posted_ids_are_skipped() -> None:
    """A value that is not a UUID has no row to lock; the form reports it."""
    post = QueryDict("series_pass=not-a-uuid&event=&tier=00000000-0000-0000-0000-000000000001&other=x")

    ids = _posted_ids(post, SeriesPassTierLinkAdmin._form_key)

    assert ids == {"series_pass": set(), "event": set(), "tier": {UUID(int=1)}}
