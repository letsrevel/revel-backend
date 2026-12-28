"""An event that does not fit an outside platform is not sold there."""

import typing as t
from decimal import Decimal

import pytest
from celery.exceptions import Retry
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from api.tests.helpers.access import act, run_job
from api.tests.helpers.organizer import Organizer
from events.models import Event, OrganizationQuestionnaire, TicketTier
from integrations import registry
from integrations.enums import IntegrationErrorCode as Code
from integrations.exceptions import ProviderError
from integrations.models import EventLink, PlatformConnection, TierLink, WebhookDelivery
from integrations.providers.base import RemoteEvent, RemoteTicketClass, TokenSet
from integrations.service import connection_service, import_service, sync_service, webhook_service
from integrations.tests.fake_provider import FakeProvider

pytestmark = pytest.mark.django_db

_PAUSE = "set_ticket_class_paused"


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    """The fake outside platform, registered as ``fake``."""
    provider = FakeProvider()
    monkeypatch.setattr(registry, "PROVIDERS", {"fake": provider})
    return provider


def _connect(organizer: Organizer, *, auto_sync: bool = True) -> None:
    start = connection_service.begin_connect(organizer.organization, organizer.owner, "fake")
    connection_service.complete_connect(start.state, "code")
    organizer.do("PATCH", "integration_update", {"auto_sync": auto_sync}, slug=organizer.slug, provider="fake")
    organizer.take_online_payments()


def _ticketed(organizer: Organizer, **fields: t.Any) -> tuple[Event, TicketTier]:
    event = organizer.event(requires_ticket=True, **fields)
    tier = organizer.tier(event, name="Door", payment_method="online", price="10", total_quantity=20)
    return event, tier


def _step(organizer: Organizer, event: Event, step: str, payload: t.Any = None) -> t.Any:
    return act(organizer.owner, "POST", f"event_integration_{step}", payload, event_id=event.pk, provider="fake")


def _list_outside(organizer: Organizer, event: Event) -> t.Any:
    pushed = _step(organizer, event, "push")
    if pushed.status_code == 202:
        _step(organizer, event, "publish")
    return pushed


def _on_sale(listing: RemoteEvent) -> bool:
    return listing.status == "live" and any(not ticket_class.hidden for ticket_class in listing.ticket_classes)


def _listing(platform: FakeProvider) -> RemoteEvent:
    (listing,) = platform.events.values()
    return listing


def _hidden(platform: FakeProvider) -> dict[str, bool]:
    return {c.name: c.hidden for c in _listing(platform).ticket_classes}


def _live_listing(organizer: Organizer, platform: FakeProvider, *, auto_sync: bool = True) -> Event:
    _connect(organizer, auto_sync=auto_sync)
    event, _ = _ticketed(organizer)
    assert _list_outside(organizer, event).status_code == 202
    assert _on_sale(_listing(platform))
    return event


def _edit(organizer: Organizer, event: Event, **fields: t.Any) -> None:
    organizer.do("PUT", "edit_event", {"name": event.name, **fields}, event_id=event.pk)


def _link(event: Event) -> EventLink:
    return EventLink.objects.get(event=event)


def _codes(event: Event) -> list[str]:
    return [entry["code"] for entry in _link(event).sync_report]


def _reconcile() -> None:
    run_job("integrations.reconcile_counts")


def _change_unnoticed(event: Event, **fields: t.Any) -> None:
    """A change that sends no signal."""
    Event.objects.filter(pk=event.pk).update(**fields)


def _assert_stopped(platform: FakeProvider, event: Event, code: Code) -> None:
    assert not _on_sale(_listing(platform))
    assert _codes(event)[:2] == [code.value, Code.SALE_STOPPED.value]
    assert _link(event).sync_state == EventLink.SyncState.FAILED
    assert not TierLink.objects.filter(event_link__event=event, remote_paused=True).exists()


# ---- the sale stops ----


def _stops_selling(organizer: Organizer, platform: FakeProvider, change: str, *, auto_sync: bool) -> None:
    """Change a listed event and check that the platform stops selling it."""
    event = _live_listing(organizer, platform, auto_sync=auto_sync)
    _edit(organizer, event, description="Doors open at eight.")
    assert _on_sale(_listing(platform))

    if change == "closed":
        organizer.set_status(event, "closed")
        code = Code.EVENT_CLOSED
    elif change in ("private", "members-only"):
        _edit(organizer, event, event_type=change)
        code = Code.EVENT_PRIVATE
    else:
        _edit(organizer, event, visibility=change.removeprefix("seen-by-"))
        code = Code.EVENT_HIDDEN

    _assert_stopped(platform, event, code)


@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
@pytest.mark.parametrize(
    "change", ["private", "members-only", "closed", "seen-by-private", "seen-by-members-only", "seen-by-staff-only"]
)
def test_the_outside_sale_stops_when_the_event_no_longer_fits(
    organizer: Organizer, platform: FakeProvider, change: str, auto_sync: bool
) -> None:
    """A listed event that is no longer public, open and visible is no longer sold outside."""
    _stops_selling(organizer, platform, change, auto_sync=auto_sync)


def test_an_unlisted_event_stays_on_sale(organizer: Organizer, platform: FakeProvider) -> None:
    """Unlisted is a visibility that anyone with the address may see."""
    event = _live_listing(organizer, platform)

    _edit(organizer, event, visibility="unlisted")
    _reconcile()

    assert _on_sale(_listing(platform))


@pytest.mark.parametrize("change", [{"is_open_ended": True}, {"requires_ticket": False}], ids=["no-end", "no-tickets"])
def test_an_event_that_cannot_be_pushed_keeps_its_sale_while_it_is_open_to_all(
    organizer: Organizer, platform: FakeProvider, change: dict[str, bool]
) -> None:
    """A missing end time or tickets switched off blocks a push only; the event must also be hidden to stop."""
    event = _live_listing(organizer, platform)
    _change_unnoticed(event, **change)

    _reconcile()
    run_job("integrations.push_event_link", str(_link(event).pk))
    assert _on_sale(_listing(platform))

    _change_unnoticed(event, visibility="private")
    _reconcile()
    _assert_stopped(platform, event, Code.EVENT_HIDDEN)


def test_a_cancelled_event_stops_selling_with_auto_sync_off(organizer: Organizer, platform: FakeProvider) -> None:
    """Without auto-sync no push cancels the listing, so its ticket classes are hidden."""
    event = _live_listing(organizer, platform, auto_sync=False)

    organizer.set_status(event, "cancelled")

    _assert_stopped(platform, event, Code.EVENT_CANCELLED)


def test_a_cancelled_event_is_cancelled_outside_with_auto_sync_on(organizer: Organizer, platform: FakeProvider) -> None:
    """The push cancels the listing; no separate stop runs."""
    event = _live_listing(organizer, platform)

    organizer.set_status(event, "cancelled")

    assert _listing(platform).status == "cancelled"
    assert Code.SALE_STOPPED.value not in _codes(event)
    assert not any(call[0] == _PAUSE for call in platform.calls)


def test_a_refused_cancellation_stops_the_sale(organizer: Organizer, platform: FakeProvider) -> None:
    """The listing stays live when the platform refuses to cancel it, so its ticket classes are hidden."""
    event = _live_listing(organizer, platform)
    platform.fail["cancel_event"] = ProviderError(Code.PROVIDER_REJECTED, "has orders")

    organizer.set_status(event, "cancelled")

    assert _listing(platform).status == "live"
    assert not _on_sale(_listing(platform))
    assert _codes(event) == [Code.EVENT_CANCELLED, Code.PROVIDER_REJECTED, Code.SALE_STOPPED]
    assert _link(event).sync_report[1]["provider_message"] == "has orders"


def test_a_push_of_a_cancelled_event_never_shows_its_classes(
    organizer: Organizer, platform: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The classes are hidden before the platform is asked to cancel the listing."""
    event = _live_listing(organizer, platform)
    on_sale: list[bool] = []

    def refuse(token: TokenSet, remote_id: str) -> None:
        on_sale.append(_on_sale(_listing(platform)))
        raise ProviderError(Code.PROVIDER_REJECTED, "has orders")

    monkeypatch.setattr(platform, "cancel_event", refuse)
    organizer.set_status(event, "cancelled")
    run_job("integrations.push_event_link", str(_link(event).pk))

    assert on_sale == [False, False]


def test_a_reopened_event_is_published_with_its_classes(organizer: Organizer, platform: FakeProvider) -> None:
    """A push while the event is cancelled hides nothing on a listing that is not live yet."""
    _connect(organizer, auto_sync=False)
    event, _ = _ticketed(organizer)
    assert _step(organizer, event, "push").status_code == 202
    organizer.set_status(event, "cancelled")
    assert _step(organizer, event, "push").status_code == 202
    organizer.set_status(event, "open")

    assert _step(organizer, event, "publish").status_code == 200

    assert _on_sale(_listing(platform))


def _published_outside(organizer: Organizer, platform: FakeProvider) -> tuple[Event, RemoteEvent]:
    """A cancelled event whose listing Revel knows as a draft."""
    _connect(organizer)
    event, _ = _ticketed(organizer)
    assert _step(organizer, event, "push").status_code == 202
    _change_unnoticed(event, status=Event.EventStatus.CANCELLED)
    return event, _listing(platform)


@pytest.mark.parametrize("refused", [False, True])
def test_a_push_follows_the_status_that_the_platform_reports(
    organizer: Organizer, platform: FakeProvider, refused: bool
) -> None:
    """The listing was published on the platform and no notification came."""
    event, listing = _published_outside(organizer, platform)
    listing.status = "live"
    if refused:
        platform.fail["cancel_event"] = ProviderError(Code.PROVIDER_REJECTED, "has orders")

    run_job("integrations.push_event_link", str(_link(event).pk))

    assert not _on_sale(_listing(platform))
    assert _listing(platform).status == ("live" if refused else "cancelled")
    assert _link(event).remote_status == _listing(platform).status


def test_a_push_keeps_a_cancellation_that_another_push_saved(
    organizer: Organizer, platform: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The platform answers "live"; before this push saves that, another push cancels the listing."""
    event, listing = _published_outside(organizer, platform)
    listing.status = "live"
    real = platform.update_event

    def cancelled_meanwhile(*args: t.Any) -> t.Any:
        answer = real(*args)
        EventLink.objects.filter(event=event).update(remote_status=EventLink.RemoteStatus.CANCELLED)
        return answer

    monkeypatch.setattr(platform, "update_event", cancelled_meanwhile)

    run_job("integrations.push_event_link", str(_link(event).pk))

    assert _link(event).remote_status == EventLink.RemoteStatus.CANCELLED
    assert not any(call[0] == "cancel_event" for call in platform.calls)


def test_a_publication_during_the_push_of_a_cancelled_event_is_stopped(
    organizer: Organizer, platform: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing goes live after the push read its status, so the push cannot cancel it."""
    event, _ = _published_outside(organizer, platform)
    real = platform.set_description

    def published_meanwhile(*args: t.Any) -> None:
        _listing(platform).status = "live"
        EventLink.objects.filter(event=event).update(remote_status=EventLink.RemoteStatus.LIVE)
        real(*args)

    monkeypatch.setattr(platform, "set_description", published_meanwhile)

    run_job("integrations.push_event_link", str(_link(event).pk))

    _assert_stopped(platform, event, Code.EVENT_CANCELLED)


def test_a_recreated_listing_of_a_reopened_event_has_its_classes(organizer: Organizer, platform: FakeProvider) -> None:
    """The listing was live, was deleted on the platform, and is made again while the event is cancelled."""
    _connect(organizer, auto_sync=False)
    event, _ = _ticketed(organizer)
    assert _list_outside(organizer, event).status_code == 202
    platform.events.clear()
    _step(organizer, event, "push")
    assert _link(event).sync_state == EventLink.SyncState.BROKEN
    organizer.set_status(event, "cancelled")
    _step(organizer, event, "push")
    organizer.set_status(event, "open")

    assert _step(organizer, event, "publish").status_code == 200

    assert _on_sale(_listing(platform))


@pytest.mark.parametrize("change", [{"is_open_ended": True}, {"requires_ticket": False}], ids=["no-end", "no-tickets"])
def test_a_cancelled_event_that_cannot_be_pushed_stops_selling(
    organizer: Organizer, platform: FakeProvider, change: dict[str, bool]
) -> None:
    """No push cancels the listing of such an event, so its ticket classes are hidden, also with auto-sync on."""
    event = _live_listing(organizer, platform)
    _change_unnoticed(event, **change)
    event.refresh_from_db()

    with TestCase.captureOnCommitCallbacks(execute=True):
        event.status = Event.EventStatus.CANCELLED
        event.save(update_fields=["status"])

    _assert_stopped(platform, event, Code.EVENT_CANCELLED)


def test_a_counter_save_asks_the_platform_nothing(organizer: Organizer, platform: FakeProvider) -> None:
    """Each ticket saves the attendee count. A stopped listing is not read again for it."""
    event = _live_listing(organizer, platform)
    _edit(organizer, event, visibility="private")
    _assert_stopped(platform, event, Code.EVENT_HIDDEN)
    event.refresh_from_db()
    calls = len(platform.calls)

    with TestCase.captureOnCommitCallbacks(execute=True):
        event.save(update_fields=["attendee_count"])

    assert len(platform.calls) == calls


@pytest.mark.parametrize("owner", ["event", "series"])
def test_deleting_the_questionnaire_puts_the_sale_back(
    organizer: Organizer, platform: FakeProvider, owner: str
) -> None:
    event, series = _series_listing(organizer, platform)
    questionnaire = organizer.questionnaire()
    with TestCase.captureOnCommitCallbacks(execute=True):
        if owner == "event":
            questionnaire.events.add(event)
        else:
            questionnaire.event_series.add(series)
    _assert_stopped(platform, event, Code.EVENT_QUESTIONNAIRE)
    cache.clear()  # the debounce of the earlier push

    with TestCase.captureOnCommitCallbacks(execute=True):
        questionnaire.delete()

    assert _on_sale(_listing(platform))


def test_an_event_with_a_questionnaire_is_not_listed(organizer: Organizer, platform: FakeProvider) -> None:
    """An event that screens its guests is not offered on an outside platform."""
    _connect(organizer)
    open_event, _ = _ticketed(organizer)
    screened, _ = _ticketed(organizer)
    organizer.questionnaire(screened)
    assert _list_outside(organizer, open_event).status_code == 202
    assert len(platform.events) == 1

    refused = _list_outside(organizer, screened)

    assert refused.status_code == 400 and refused.json()["code"] == Code.EVENT_QUESTIONNAIRE.value
    assert len(platform.events) == 1


def test_linking_and_unlinking_a_questionnaire(organizer: Organizer, platform: FakeProvider) -> None:
    """A questionnaire on a listed event stops its sale; removing it puts the sale back."""
    event = _live_listing(organizer, platform)

    questionnaire = organizer.questionnaire(event)

    _assert_stopped(platform, event, Code.EVENT_QUESTIONNAIRE)
    organizer.do("PUT", "replace_questionnaire_events", {"event_ids": []}, org_questionnaire_id=questionnaire.pk)
    assert _on_sale(_listing(platform))
    assert _link(event).sync_state == EventLink.SyncState.IN_SYNC


@pytest.mark.parametrize("side", ["questionnaire", "event"])
def test_clearing_the_links_of_a_questionnaire_puts_the_sale_back(
    organizer: Organizer, platform: FakeProvider, side: str
) -> None:
    """``clear()`` from either side of the link is followed by a push."""
    event = _live_listing(organizer, platform)
    questionnaire = organizer.questionnaire()
    with TestCase.captureOnCommitCallbacks(execute=True):
        event.org_questionnaires.add(questionnaire)
    _assert_stopped(platform, event, Code.EVENT_QUESTIONNAIRE)

    with TestCase.captureOnCommitCallbacks(execute=True):
        if side == "event":
            event.org_questionnaires.clear()
        else:
            questionnaire.events.clear()

    assert _on_sale(_listing(platform))


def _series_listing(organizer: Organizer, platform: FakeProvider) -> tuple[Event, t.Any]:
    series = organizer.series()
    event = _live_listing(organizer, platform)
    with TestCase.captureOnCommitCallbacks(execute=True):
        event.event_series = series
        event.save()
    assert _on_sale(_listing(platform))
    return event, series


@pytest.mark.parametrize("side", ["questionnaire", "series"])
def test_a_questionnaire_of_the_series_stops_the_sale(organizer: Organizer, platform: FakeProvider, side: str) -> None:
    """The questionnaire of a series counts for its events, linked from either side."""
    event, series = _series_listing(organizer, platform)
    questionnaire = organizer.questionnaire()

    with TestCase.captureOnCommitCallbacks(execute=True):
        if side == "series":
            series.org_questionnaires.add(questionnaire)
        else:
            questionnaire.event_series.add(series)

    _assert_stopped(platform, event, Code.EVENT_QUESTIONNAIRE)
    cache.clear()  # the debounce of the earlier push
    with TestCase.captureOnCommitCallbacks(execute=True):
        questionnaire.event_series.clear()
    assert _on_sale(_listing(platform))


def test_joining_a_series_with_a_questionnaire_stops_the_sale(organizer: Organizer, platform: FakeProvider) -> None:
    """An event that moves into a screened series is screened too."""
    series = organizer.series()
    questionnaire = organizer.questionnaire()
    questionnaire.event_series.add(series)
    event = _live_listing(organizer, platform)

    with TestCase.captureOnCommitCallbacks(execute=True):
        event.event_series = series
        event.save()

    _assert_stopped(platform, event, Code.EVENT_QUESTIONNAIRE)


def test_a_questionnaire_counts_once_it_is_published(organizer: Organizer, platform: FakeProvider) -> None:
    """A draft questionnaire changes nothing; publishing it stops the sale."""
    event = _live_listing(organizer, platform)
    questionnaire = organizer.questionnaire()
    pk = questionnaire.pk
    organizer.do("POST", "update_questionnaire_status", org_questionnaire_id=pk, status="draft")
    organizer.do("PUT", "replace_questionnaire_events", {"event_ids": [str(event.pk)]}, org_questionnaire_id=pk)
    _reconcile()
    assert _on_sale(_listing(platform))

    organizer.do("POST", "update_questionnaire_status", org_questionnaire_id=pk, status="published")

    _assert_stopped(platform, event, Code.EVENT_QUESTIONNAIRE)


def test_a_questionnaire_that_becomes_an_admission_one_stops_the_sale(
    organizer: Organizer, platform: FakeProvider
) -> None:
    """Only an admission questionnaire counts, from the moment it becomes one."""
    event = _live_listing(organizer, platform)
    questionnaire = organizer.questionnaire()
    admission = OrganizationQuestionnaire.QuestionnaireType.ADMISSION
    with TestCase.captureOnCommitCallbacks(execute=True):
        questionnaire.questionnaire_type = OrganizationQuestionnaire.QuestionnaireType.FEEDBACK
        questionnaire.save()
        questionnaire.events.add(event)
    assert _on_sale(_listing(platform))

    with TestCase.captureOnCommitCallbacks(execute=True):
        questionnaire.questionnaire_type = admission
        questionnaire.save()

    _assert_stopped(platform, event, Code.EVENT_QUESTIONNAIRE)


@pytest.mark.parametrize("status", ["closed", "cancelled"])
def test_a_platform_publication_of_an_unfit_event_is_stopped(
    organizer: Organizer, platform: FakeProvider, status: str
) -> None:
    """A listing published on the platform itself is stopped when the event does not fit."""
    _connect(organizer)
    event, _ = _ticketed(organizer)
    assert _step(organizer, event, "push").status_code == 202
    organizer.set_status(event, status)
    listing = _listing(platform)
    listing.status = "live"
    delivery = WebhookDelivery.objects.create(
        connection=PlatformConnection.objects.get(),
        action="event.published",
        resource_path=f"/events/{listing.remote_id}/",
        payload={},
    )

    with TestCase.captureOnCommitCallbacks(execute=True):
        webhook_service.handle_delivery(delivery.pk)

    _assert_stopped(platform, event, Code.EVENT_CLOSED if status == "closed" else Code.EVENT_CANCELLED)


def test_only_revel_classes_are_hidden(organizer: Organizer, platform: FakeProvider) -> None:
    """The class of a deleted tier is hidden too; a class made on the platform is reported and left alone."""
    event = _live_listing(organizer, platform)
    organizer.tier(event, name="Late", payment_method="online", price="12", total_quantity=5)
    run_job("integrations.push_event_link", str(_link(event).pk))
    remote_id = t.cast(str, _listing(platform).remote_id)
    for ticket_class in _listing(platform).ticket_classes:
        ticket_class.quantity_sold = 1
    platform.upsert_ticket_class(
        TokenSet(access_token="x"),
        remote_id,
        RemoteTicketClass(name="Their own", price=Decimal("5"), currency="EUR", is_free=False, quantity_total=5),
    )
    TicketTier.objects.get(event=event, name="Late").delete()

    organizer.set_status(event, "closed")

    assert _hidden(platform) == {"Door": True, "Late": True, "Their own": False}
    (remote_only,) = [e for e in _link(event).sync_report if e["code"] == Code.REMOTE_ONLY_TIER.value]
    assert remote_only["tier_name"] == "Their own"


# ---- a Revel draft ----


def _imported(organizer: Organizer, platform: FakeProvider) -> Event:
    """An event imported from a listing that is on sale on the platform."""
    _connect(organizer)
    start = organizer.event().start
    token = TokenSet(access_token="x")
    created = platform.create_event(
        token,
        "acc-1",
        RemoteEvent(
            name="Over there", start=start, end=start.replace(year=start.year + 1), timezone="UTC", currency="EUR"
        ),
    )
    platform.upsert_ticket_class(
        token,
        created.remote_id,
        RemoteTicketClass(name="Door", price=Decimal("10"), currency="EUR", is_free=False, quantity_total=20),
    )
    platform.publish_event(token, created.remote_id)
    link = import_service.import_remote_event(PlatformConnection.objects.get(), created.remote_id)
    event = link.event
    assert (event.status, event.visibility) == (Event.EventStatus.DRAFT, Event.Visibility.PRIVATE)
    return event


def test_an_imported_event_keeps_its_outside_sale(organizer: Organizer, platform: FakeProvider) -> None:
    """A draft stops nothing: not through an edit, a push, a questionnaire or the reconcile job."""
    event = _imported(organizer, platform)

    _edit(organizer, event, description="Doors open at eight.")
    organizer.questionnaire(event)
    pushed = _step(organizer, event, "push")
    _reconcile()

    assert pushed.status_code == 202, pushed.content
    assert _on_sale(_listing(platform))
    assert not any(call[0] == _PAUSE for call in platform.calls)
    assert _codes(event) == [Code.IMAGE_MISSING.value, Code.UNPUBLISH_REFUSED.value]


def test_an_imported_event_that_opens_while_hidden_stops_selling(organizer: Organizer, platform: FakeProvider) -> None:
    """Once the event is no draft, the rules apply to it."""
    event = _imported(organizer, platform)

    organizer.set_status(event, "open")

    _assert_stopped(platform, event, Code.EVENT_HIDDEN)


def test_a_private_draft_is_still_pushed_and_published(organizer: Organizer, platform: FakeProvider) -> None:
    """A draft may be listed as before, whatever its visibility or questionnaires."""
    _connect(organizer)
    event, _ = _ticketed(organizer, status="draft", visibility="private")
    organizer.questionnaire(event)

    assert _step(organizer, event, "push").status_code == 202
    published = _step(organizer, event, "publish")

    assert published.status_code == 200, published.content
    assert _on_sale(_listing(platform))


def _refuse_the_cancellation(organizer: Organizer, platform: FakeProvider, event: Event) -> None:
    platform.fail["cancel_event"] = ProviderError(Code.PROVIDER_REJECTED, "has orders")
    organizer.set_status(event, "cancelled")
    cache.clear()  # the debounce


@pytest.mark.parametrize("stop", ["closed", "refused-cancellation"])
@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
def test_a_stopped_sale_stays_stopped_while_the_event_is_a_draft(
    organizer: Organizer, platform: FakeProvider, stop: str, auto_sync: bool
) -> None:
    """The push of a draft shows no class that is hidden; a new or recreated class is hidden too."""
    event = _live_listing(organizer, platform, auto_sync=auto_sync)
    if stop == "closed":
        organizer.set_status(event, "closed")
    else:
        _refuse_the_cancellation(organizer, platform, event)
    assert _hidden(platform) == {"Door": True}
    cache.clear()  # the debounce: a queued push runs 30 seconds later and reads this change

    organizer.set_status(event, "draft")
    organizer.tier(event, name="Late", payment_method="online", price="12", total_quantity=5)
    cache.clear()
    assert _step(organizer, event, "push").status_code == 202

    assert _hidden(platform) == {"Door": True, "Late": True}
    assert _codes(event) == [Code.IMAGE_MISSING.value, Code.SALE_STOPPED.value, Code.UNPUBLISH_REFUSED.value]

    _listing(platform).ticket_classes = [c for c in _listing(platform).ticket_classes if c.name != "Door"]
    assert _step(organizer, event, "push").status_code == 202
    assert _hidden(platform) == {"Late": True, "Door": True}


@pytest.mark.parametrize("way", ["open", "resume"])
def test_the_stopped_sale_of_a_draft_comes_back(organizer: Organizer, platform: FakeProvider, way: str) -> None:
    """Resume on the listing puts the classes back, and so does the push after the event opens."""
    event = _live_listing(organizer, platform)
    organizer.set_status(event, "closed")
    cache.clear()
    organizer.set_status(event, "draft")
    cache.clear()
    assert _hidden(platform) == {"Door": True}

    if way == "open":
        organizer.set_status(event, "open")
    else:
        assert _step(organizer, event, "resume").status_code == 200
        assert _step(organizer, event, "push").status_code == 202

    assert _hidden(platform) == {"Door": False}
    assert Code.SALE_STOPPED.value not in _codes(event)


def test_a_new_tier_of_a_selling_draft_is_sold_outside(organizer: Organizer, platform: FakeProvider) -> None:
    """The sale of an imported event runs, so a ticket type that is added joins it. A hidden class stays hidden."""
    event = _imported(organizer, platform)
    late = organizer.tier(event, name="Late", payment_method="online", price="12", total_quantity=5)
    run_job("integrations.push_event_link", str(_link(event).pk))
    assert _hidden(platform) == {"Door": False, "Late": False}

    late_class = next(c for c in _listing(platform).ticket_classes if c.name == late.name)
    late_class.hidden = True
    run_job("integrations.push_event_link", str(_link(event).pk))

    assert _hidden(platform) == {"Door": False, "Late": True}
    assert Code.SALE_STOPPED.value not in _codes(event)


# ---- publish, resume, pause ----


@pytest.mark.parametrize("step", ["publish", "resume"])
def test_publish_and_resume_are_refused_for_an_unfit_event(
    organizer: Organizer, platform: FakeProvider, step: str
) -> None:
    """Neither puts tickets on sale; the answer names the reason. Pause still works."""
    _connect(organizer)
    event, _ = _ticketed(organizer)
    assert _step(organizer, event, "push").status_code == 202
    _change_unnoticed(event, visibility="private")

    refused = _step(organizer, event, step)

    assert refused.status_code == 400 and refused.json()["code"] == Code.EVENT_HIDDEN.value, refused.content
    assert _listing(platform).status == "draft"
    assert not any(call[0] in (_PAUSE, "publish_event") for call in platform.calls)
    assert _step(organizer, event, "pause").status_code == 200
    assert _hidden(platform) == {"Door": True}


# ---- the event fits again ----


@pytest.mark.parametrize("auto_sync", [True, False], ids=["auto", "manual"])
def test_the_sale_returns_when_the_event_fits_again(
    organizer: Organizer, platform: FakeProvider, auto_sync: bool
) -> None:
    """With auto-sync the next push restores the classes, without it a push by hand. A pause stays."""
    event = _live_listing(organizer, platform, auto_sync=auto_sync)
    organizer.tier(event, name="Late", payment_method="online", price="12", total_quantity=5)
    run_job("integrations.push_event_link", str(_link(event).pk))
    late = TicketTier.objects.get(event=event, name="Late")
    assert _step(organizer, event, "pause", {"tier_id": str(late.pk)}).status_code == 200
    organizer.set_status(event, "closed")
    assert _hidden(platform) == {"Door": True, "Late": True}

    cache.clear()  # the debounce: a queued push runs 30 seconds later and reads this change
    organizer.set_status(event, "open")
    if not auto_sync:
        assert _hidden(platform) == {"Door": True, "Late": True}
        assert _step(organizer, event, "push").status_code == 202

    assert _hidden(platform) == {"Door": False, "Late": True}


# ---- refusals by the platform ----


def test_a_refused_stop_is_reported_and_repeated(organizer: Organizer, platform: FakeProvider) -> None:
    """The report says that tickets are still on sale; the other classes are tried; reconcile repeats it."""
    event = _live_listing(organizer, platform)
    organizer.tier(event, name="Late", payment_method="online", price="12", total_quantity=5)
    run_job("integrations.push_event_link", str(_link(event).pk))
    platform.fail_once[_PAUSE] = ProviderError(Code.PROVIDER_REJECTED, "not now")

    organizer.set_status(event, "closed")

    assert sorted(_hidden(platform).values()) == [False, True]
    assert _codes(event) == [Code.EVENT_CLOSED.value, Code.SALE_STOP_FAILED.value]
    failure = _link(event).sync_report[1]
    assert failure["provider_message"] == "not now" and "still on sale" in failure["detail"]
    assert _link(event).sync_state == EventLink.SyncState.FAILED

    _reconcile()

    _assert_stopped(platform, event, Code.EVENT_CLOSED)


def test_a_revoked_connection_is_marked(organizer: Organizer, platform: FakeProvider) -> None:
    """A stop that finds the access revoked marks the connection."""
    event = _live_listing(organizer, platform)
    platform.fail[_PAUSE] = ProviderError(Code.CONNECTION_REVOKED, "401")

    organizer.set_status(event, "closed")

    assert PlatformConnection.objects.get().status == PlatformConnection.Status.ERROR
    assert Code.SALE_STOP_FAILED.value in _codes(event)


def test_a_busy_platform_is_retried_by_the_task(organizer: Organizer, platform: FakeProvider) -> None:
    """A retryable failure is reported, and the task asks for a retry until a run gets through."""
    event = _live_listing(organizer, platform)
    platform.fail[_PAUSE] = ProviderError(Code.PROVIDER_RATE_LIMITED, "429", retryable=True)

    organizer.set_status(event, "closed")

    assert _on_sale(_listing(platform))
    assert _codes(event) == [Code.EVENT_CLOSED.value, Code.SALE_STOP_FAILED.value]
    with pytest.raises(Retry):
        run_job("integrations.stop_outside_sale", str(_link(event).pk))
    del platform.fail[_PAUSE]
    run_job("integrations.stop_outside_sale", str(_link(event).pk))
    _assert_stopped(platform, event, Code.EVENT_CLOSED)


def test_a_platform_that_stays_busy_leaves_the_failure_in_the_report(
    organizer: Organizer, platform: FakeProvider
) -> None:
    """A push that runs into the stop keeps the statement that tickets are still on sale."""
    event = _live_listing(organizer, platform)
    _change_unnoticed(event, status="closed")
    platform.fail[_PAUSE] = ProviderError(Code.PROVIDER_RATE_LIMITED, "429", retryable=True)

    with pytest.raises(Retry):
        run_job("integrations.push_event_link", str(_link(event).pk))

    assert _codes(event) == [Code.EVENT_CLOSED.value, Code.SALE_STOP_FAILED.value]
    assert _link(event).sync_state == EventLink.SyncState.FAILED


def test_reconcile_corrects_the_report_when_the_sale_ended_another_way(
    organizer: Organizer, platform: FakeProvider
) -> None:
    """The stop was refused, then the organizer paused: the report no longer says that tickets are on sale."""
    event = _live_listing(organizer, platform)
    platform.fail_once[_PAUSE] = ProviderError(Code.PROVIDER_REJECTED, "not now")
    organizer.set_status(event, "closed")
    assert _step(organizer, event, "pause").status_code == 200
    assert _codes(event) == [Code.EVENT_CLOSED.value, Code.SALE_STOP_FAILED.value]
    pauses = [c[0] for c in platform.calls].count(_PAUSE)

    _reconcile()

    assert _codes(event) == [Code.EVENT_CLOSED.value, Code.SALE_STOPPED.value]
    assert [c[0] for c in platform.calls].count(_PAUSE) == pauses


# ---- changes during a platform call ----


def test_a_queued_push_stops_an_unfit_listing(organizer: Organizer, platform: FakeProvider) -> None:
    """A push that finds the event unfit stops the sale."""
    event = _live_listing(organizer, platform)
    _change_unnoticed(event, visibility="private")

    run_job("integrations.push_event_link", str(_link(event).pk))

    _assert_stopped(platform, event, Code.EVENT_HIDDEN)


@pytest.mark.parametrize(
    ("step", "call"), [("push", "upsert_ticket_class"), ("publish", "publish_event"), ("resume", _PAUSE)]
)
def test_an_edit_during_a_platform_call_is_caught(
    organizer: Organizer, platform: FakeProvider, monkeypatch: pytest.MonkeyPatch, step: str, call: str
) -> None:
    """Push, publish and resume read the event again after their platform calls."""
    _connect(organizer, auto_sync=False)
    event, _ = _ticketed(organizer)
    assert _step(organizer, event, "push").status_code == 202
    if step != "publish":
        assert _step(organizer, event, "publish").status_code == 200
    real = getattr(platform, call)

    def edited_meanwhile(*args: t.Any) -> t.Any:
        monkeypatch.setattr(platform, call, real)
        _change_unnoticed(event, visibility="private")
        return real(*args)

    monkeypatch.setattr(platform, call, edited_meanwhile)

    assert _step(organizer, event, step).status_code in (200, 202)

    _assert_stopped(platform, event, Code.EVENT_HIDDEN)


@pytest.mark.parametrize(("step", "call"), [("publish", "publish_event"), ("resume", _PAUSE)])
def test_a_cancellation_during_a_platform_call_is_caught(
    organizer: Organizer, platform: FakeProvider, monkeypatch: pytest.MonkeyPatch, step: str, call: str
) -> None:
    """With auto-sync on too: the push of the cancellation can run before the listing is live."""
    _connect(organizer)
    event, _ = _ticketed(organizer)
    assert _step(organizer, event, "push").status_code == 202
    if step == "resume":
        assert _step(organizer, event, "publish").status_code == 200
    real = getattr(platform, call)

    def cancelled_meanwhile(*args: t.Any) -> t.Any:
        monkeypatch.setattr(platform, call, real)
        _change_unnoticed(event, status=Event.EventStatus.CANCELLED)
        return real(*args)

    monkeypatch.setattr(platform, call, cancelled_meanwhile)

    assert _step(organizer, event, step).status_code == 200

    _assert_stopped(platform, event, Code.EVENT_CANCELLED)


@pytest.mark.parametrize("step", ["publish", "resume"])
def test_the_stop_after_a_request_waits_for_its_commit(
    organizer: Organizer, platform: FakeProvider, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The request holds row locks, so the task makes the platform calls of the stop."""
    _connect(organizer, auto_sync=False)
    event, _ = _ticketed(organizer)
    assert _step(organizer, event, "push").status_code == 202
    if step == "resume":
        assert _step(organizer, event, "publish").status_code == 200
    call = "publish_event" if step == "publish" else _PAUSE
    real = getattr(platform, call)

    def edited_meanwhile(*args: t.Any) -> t.Any:
        monkeypatch.setattr(platform, call, real)
        _change_unnoticed(event, visibility="private")
        return real(*args)

    monkeypatch.setattr(platform, call, edited_meanwhile)
    event.refresh_from_db()
    platform.calls.clear()

    with TestCase.captureOnCommitCallbacks() as callbacks:
        if step == "publish":
            sync_service.publish_link(event, "fake")
        else:
            sync_service.set_remote_paused(event, "fake", tier_id=None, paused=False)

    assert [c[0] for c in platform.calls] == [call]
    for callback in callbacks:
        callback()
    _assert_stopped(platform, event, Code.EVENT_HIDDEN)


@pytest.mark.parametrize("fits", [True, False])
def test_a_stop_reads_the_event_again_before_it_hides(
    organizer: Organizer, platform: FakeProvider, monkeypatch: pytest.MonkeyPatch, fits: bool
) -> None:
    """The event opens again while the stop reads the listing, so the sale goes on."""
    event = _live_listing(organizer, platform, auto_sync=False)
    before = _codes(event)
    _change_unnoticed(event, status="closed")
    real = platform.get_event

    def reopened_meanwhile(*args: t.Any) -> t.Any:
        if fits:
            _change_unnoticed(event, status="open")
        return real(*args)

    monkeypatch.setattr(platform, "get_event", reopened_meanwhile)

    run_job("integrations.stop_outside_sale", str(_link(event).pk))

    if fits:
        assert _on_sale(_listing(platform)) and _codes(event) == before
    else:
        _assert_stopped(platform, event, Code.EVENT_CLOSED)


# ---- the reconcile job ----


def test_reconcile_stops_what_no_signal_stopped(organizer: Organizer, platform: FakeProvider) -> None:
    """The job stops an unfit listing with the listing that it already read, once."""
    event = _live_listing(organizer, platform)
    _change_unnoticed(event, visibility="private")
    reads = [c[0] for c in platform.calls].count("get_event")

    _reconcile()

    _assert_stopped(platform, event, Code.EVENT_HIDDEN)
    assert [c[0] for c in platform.calls].count("get_event") == reads + 1
    pauses = [c[0] for c in platform.calls].count(_PAUSE)
    _reconcile()
    assert [c[0] for c in platform.calls].count(_PAUSE) == pauses


@pytest.mark.parametrize("owner", ["event", "series"])
def test_reconcile_sees_a_questionnaire_that_no_signal_reported(
    organizer: Organizer, platform: FakeProvider, owner: str
) -> None:
    """The job reads the questionnaires of the event and of its series itself."""
    event, series = _series_listing(organizer, platform)
    questionnaire = organizer.questionnaire()
    if owner == "event":
        by_event = OrganizationQuestionnaire.events.through
        by_event.objects.bulk_create([by_event(organizationquestionnaire_id=questionnaire.pk, event_id=event.pk)])
    else:
        by_series = OrganizationQuestionnaire.event_series.through
        by_series.objects.bulk_create(
            [by_series(organizationquestionnaire_id=questionnaire.pk, eventseries_id=series.pk)]
        )
    assert _on_sale(_listing(platform))

    _reconcile()

    _assert_stopped(platform, event, Code.EVENT_QUESTIONNAIRE)


def test_reconcile_stops_a_cancelled_event_that_no_push_cancelled(organizer: Organizer, platform: FakeProvider) -> None:
    """With auto-sync on the push cancels the listing. The job stops the sale when that did not happen."""
    event = _live_listing(organizer, platform)
    _change_unnoticed(event, status=Event.EventStatus.CANCELLED)

    _reconcile()

    _assert_stopped(platform, event, Code.EVENT_CANCELLED)


def test_reconcile_leaves_the_stop_for_later_when_the_budget_is_low(
    organizer: Organizer, platform: FakeProvider, monkeypatch: pytest.MonkeyPatch, settings: t.Any
) -> None:
    """The reserve of the shared budget is checked before the stop calls."""
    event = _live_listing(organizer, platform)
    _change_unnoticed(event, visibility="private")
    settings.INTEGRATIONS_RATE_RESERVE = 100
    real = platform.get_event

    def spends_the_budget(token: TokenSet, remote_id: str) -> RemoteEvent:
        platform.budget = 50
        return real(token, remote_id)

    monkeypatch.setattr(platform, "get_event", spends_the_budget)

    _reconcile()

    assert _on_sale(_listing(platform))
    assert not any(call[0] == _PAUSE for call in platform.calls)
    platform.budget = None
    monkeypatch.setattr(platform, "get_event", real)
    _reconcile()
    _assert_stopped(platform, event, Code.EVENT_HIDDEN)


def test_reconcile_asks_for_questionnaires_in_the_listing_query(organizer: Organizer, platform: FakeProvider) -> None:
    """Fitting listings add no questionnaire query each."""
    _connect(organizer)
    for _ in range(3):
        event, _tier = _ticketed(organizer)
        assert _list_outside(organizer, event).status_code == 202

    with CaptureQueriesContext(connection) as queries:
        _reconcile()

    table = OrganizationQuestionnaire._meta.db_table
    assert len([q for q in queries.captured_queries if f'"{table}"' in q["sql"]]) == 1
