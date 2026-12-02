"""Tests for the periodic operator summaries (#1680)."""

import datetime
import typing as t
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import pytest
from celery import current_app

from accounts.models import RevelUser
from events.service import admin_recap_service
from webhooks import catalog, tasks
from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.providers.pushover import PushoverProvider
from webhooks.service import fanout, summaries
from webhooks.service.summaries import DuePeriod, latest_due_period
from webhooks.tests.helpers import make_destination
from webhooks.types import RenderedItem

pytestmark = pytest.mark.django_db

CaptureOnCommit = Callable[..., AbstractContextManager[list[t.Any]]]
UTC = datetime.UTC
# Wed 2026-03-11 10:00 Vienna (UTC+1) is 09:00 UTC.
NOW = datetime.datetime(2026, 3, 11, 9, 0, tzinfo=UTC)
LONG_AGO = datetime.datetime(2026, 1, 1, tzinfo=UTC)


def make_summary_destination(**kwargs: t.Any) -> Destination:
    """Create an operator destination with a daily summary at 08:00 that existed long before ``NOW``."""
    fields: dict[str, t.Any] = {"summary_cadence": Destination.SummaryCadence.DAILY, "event_types": []}
    fields.update(kwargs)
    dest = make_destination(**fields)
    Destination.objects.filter(pk=dest.pk).update(created_at=LONG_AGO)
    dest.refresh_from_db()
    return dest


@pytest.fixture
def drain(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    monkeypatch.setattr(tasks.drain, "delay", mock)
    return mock


def _destination(**kwargs: t.Any) -> Destination:
    """An unsaved-style destination for the pure period tests."""
    dest = make_summary_destination(**kwargs)
    return dest


def test_daily_after_the_hour_uses_previous_local_day() -> None:
    due = latest_due_period(_destination(), NOW)
    assert due == DuePeriod(
        scheduled_at=datetime.datetime(2026, 3, 11, 7, 0, tzinfo=UTC),
        period_start=datetime.datetime(2026, 3, 9, 23, 0, tzinfo=UTC),
        period_end=datetime.datetime(2026, 3, 10, 23, 0, tzinfo=UTC),
    )


def test_daily_before_the_hour_uses_yesterdays_schedule() -> None:
    due = latest_due_period(_destination(), datetime.datetime(2026, 3, 11, 6, 59, tzinfo=UTC))
    assert due is not None
    assert due.scheduled_at == datetime.datetime(2026, 3, 10, 7, 0, tzinfo=UTC)
    assert due.period_start == datetime.datetime(2026, 3, 8, 23, 0, tzinfo=UTC)


def test_timezone_changes_the_window() -> None:
    due = latest_due_period(_destination(timezone="America/New_York"), NOW)
    assert due is not None
    # 2026-03-11 09:00 UTC is 05:00 in New York (EDT), before 08:00: Mar 10's schedule, period Mar 9.
    assert due.period_start == datetime.datetime(2026, 3, 9, 4, 0, tzinfo=UTC)
    assert due.period_end == datetime.datetime(2026, 3, 10, 4, 0, tzinfo=UTC)


def test_weekly_picks_previous_monday_to_monday() -> None:
    due = latest_due_period(_destination(summary_cadence=Destination.SummaryCadence.WEEKLY), NOW)
    assert due is not None
    assert due.scheduled_at == datetime.datetime(2026, 3, 9, 7, 0, tzinfo=UTC)
    assert due.period_start == datetime.datetime(2026, 3, 1, 23, 0, tzinfo=UTC)  # Mon 2 Mar 00:00 Vienna
    assert due.period_end == datetime.datetime(2026, 3, 8, 23, 0, tzinfo=UTC)  # Mon 9 Mar 00:00 Vienna


def test_weekly_on_monday_before_the_hour_uses_the_week_before() -> None:
    monday_early = datetime.datetime(2026, 3, 9, 6, 0, tzinfo=UTC)
    due = latest_due_period(_destination(summary_cadence=Destination.SummaryCadence.WEEKLY), monday_early)
    assert due is not None
    assert due.scheduled_at == datetime.datetime(2026, 3, 2, 7, 0, tzinfo=UTC)


def test_dst_change_day_is_a_23_hour_window() -> None:
    now = datetime.datetime(2026, 3, 30, 9, 0, tzinfo=UTC)
    due = latest_due_period(_destination(), now)
    assert due is not None
    assert due.period_end.astimezone(UTC) - due.period_start.astimezone(UTC) == datetime.timedelta(hours=23)
    assert due.period_start == datetime.datetime(2026, 3, 28, 23, 0, tzinfo=UTC)


def test_cadence_off_has_no_period() -> None:
    assert latest_due_period(_destination(summary_cadence=Destination.SummaryCadence.OFF), NOW) is None


def test_no_backfill_before_creation() -> None:
    dest = _destination()
    Destination.objects.filter(pk=dest.pk).update(created_at=datetime.datetime(2026, 3, 11, 7, 30, tzinfo=UTC))
    dest.refresh_from_db()
    assert latest_due_period(dest, NOW) is None
    # The next day's schedule is after creation.
    assert latest_due_period(dest, NOW + datetime.timedelta(days=1)) is not None


@pytest.fixture
def user_in_window(django_user_model: type[RevelUser]) -> RevelUser:
    user = django_user_model.objects.create_user(username="u", email="u@x.com", password="x")
    RevelUser.objects.filter(pk=user.pk).update(date_joined=datetime.datetime(2026, 3, 10, 12, 0, tzinfo=UTC))
    return user


def test_dispatch_sends_one_summary_to_that_destination_only(
    user_in_window: RevelUser, drain: MagicMock, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    target = make_summary_destination()
    other = make_summary_destination(
        name="o", summary_cadence=Destination.SummaryCadence.OFF, event_types=["operator.summary"]
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert summaries.dispatch_due_summaries(NOW) == 1

    event = OutboundEvent.objects.get(type="operator.summary")
    assert event.type == "operator.summary"
    delivery = Delivery.objects.get()
    assert delivery.destination == target
    assert not Delivery.objects.filter(destination=other).exists()
    assert event.fanned_out_at == NOW
    drain.assert_called_once_with(str(target.pk))


def test_second_run_sends_nothing(user_in_window: RevelUser, drain: MagicMock) -> None:
    make_summary_destination()
    assert summaries.dispatch_due_summaries(NOW) == 1
    assert summaries.dispatch_due_summaries(NOW + datetime.timedelta(hours=1)) == 0
    assert OutboundEvent.objects.filter(type="operator.summary").count() == 1
    assert Delivery.objects.count() == 1


def test_send_summary_loses_a_race_quietly(user_in_window: RevelUser, drain: MagicMock) -> None:
    dest = make_summary_destination()
    due = latest_due_period(dest, NOW)
    assert due is not None
    assert summaries.send_summary(dest, due, NOW) is True
    assert summaries.send_summary(dest, due, NOW) is False
    assert Delivery.objects.count() == 1


def test_switch_from_daily_to_weekly_still_sends_the_week(drain: MagicMock) -> None:
    """A daily and a weekly period can start at the same instant; the cadence keeps them apart (gen-1)."""
    dest = make_summary_destination(send_empty_summary=True)
    tuesday = datetime.datetime(2026, 3, 3, 10, 0, tzinfo=UTC)  # The daily period is Monday 2026-03-02.
    assert summaries.dispatch_due_summaries(tuesday) == 1

    Destination.objects.filter(pk=dest.pk).update(summary_cadence=Destination.SummaryCadence.WEEKLY)
    next_monday = datetime.datetime(2026, 3, 9, 10, 0, tzinfo=UTC)  # The weekly period also starts 2026-03-02.

    assert summaries.dispatch_due_summaries(next_monday) == 1
    cadences = list(OutboundEvent.objects.filter(type="operator.summary").values_list("payload__cadence", flat=True))
    assert sorted(cadences) == ["daily", "weekly"]


def test_empty_recap_is_skipped_unless_wanted(drain: MagicMock) -> None:
    make_summary_destination()
    assert summaries.dispatch_due_summaries(NOW) == 0
    assert not OutboundEvent.objects.filter(type="operator.summary").exists()

    Destination.objects.update(send_empty_summary=True)
    assert summaries.dispatch_due_summaries(NOW) == 1


def test_disabled_and_organization_destinations_are_skipped(
    organization: t.Any, user_in_window: RevelUser, drain: MagicMock
) -> None:
    make_summary_destination(enabled=False)
    make_summary_destination(scope=Destination.Scope.ORGANIZATION, organization=organization, event_types=["test.ping"])
    assert summaries.dispatch_due_summaries(NOW) == 0
    assert not OutboundEvent.objects.filter(type="operator.summary").exists()


def test_rendered_items(user_in_window: RevelUser, drain: MagicMock) -> None:
    pushover = make_summary_destination(provider=Destination.Provider.PUSHOVER)
    pushover.set_credentials({"app_token": "a", "user_key": "u"})
    pushover.save()
    discord = make_summary_destination(name="disc")
    summaries.dispatch_due_summaries(NOW)

    due = latest_due_period(pushover, NOW)
    assert due is not None
    expected = admin_recap_service.format_daily_recap(
        admin_recap_service.build_daily_recap(start=due.period_start, end=due.period_end)
    )
    p_event = Delivery.objects.get(destination=pushover).event
    item = catalog.render(p_event, pushover)
    assert item.title == "Revel daily recap"
    assert item.description == expected
    d_event = Delivery.objects.get(destination=discord).event
    assert catalog.render(d_event, discord).title.startswith("Revel daily recap — ")


def test_pushover_sends_the_summary_alone_when_claimed_with_a_ping(user_in_window: RevelUser, drain: MagicMock) -> None:
    """A summary claimed with pings keeps its body; the pings still go out, coalesced (gen-2)."""
    pushover = make_summary_destination(provider=Destination.Provider.PUSHOVER)
    pushover.set_credentials({"app_token": "a", "user_key": "u"})
    pushover.save()
    summaries.dispatch_due_summaries(NOW)
    summary = catalog.render(Delivery.objects.get(destination=pushover).event, pushover)
    ping_ids = [uuid.uuid4(), uuid.uuid4()]
    pings = [(i, RenderedItem(title=f"New User {n}", description="d")) for n, i in enumerate(ping_ids)]
    summary_id = uuid.uuid4()

    requests = PushoverProvider().build_requests(
        {"app_token": "a", "user_key": "u"}, [pings[0], (summary_id, summary), pings[1]]
    )

    by_ids = {req.delivery_ids: parse_qs(req.body.decode()) for req in requests}
    assert set(by_ids) == {(summary_id,), tuple(ping_ids)}
    assert by_ids[(summary_id,)]["message"] == [summary.description]
    assert by_ids[tuple(ping_ids)]["title"] == ["2 Revel events"]


def test_relay_does_not_fan_the_summary_out(user_in_window: RevelUser, drain: MagicMock) -> None:
    make_summary_destination()
    subscriber = make_destination(name="sub", event_types=["operator.summary"])
    summaries.dispatch_due_summaries(NOW)
    event = OutboundEvent.objects.get(type="operator.summary")

    assert event.fanned_out_at is not None
    assert fanout.fan_out(event.pk) == []
    assert not Delivery.objects.filter(destination=subscriber).exists()


def test_one_failing_destination_does_not_stop_the_next(user_in_window: RevelUser, drain: MagicMock) -> None:
    first = make_summary_destination(name="a")
    second = make_summary_destination(name="b")
    real = summaries.send_summary

    def flaky(destination: Destination, due: DuePeriod, now: datetime.datetime) -> bool:
        if destination.pk == first.pk:
            raise RuntimeError("boom")
        return real(destination, due, now)

    with patch.object(summaries, "send_summary", side_effect=flaky):
        assert summaries.dispatch_due_summaries(NOW) == 1
    assert Delivery.objects.get().destination == second


def test_celery_task_calls_the_service() -> None:
    with patch.object(summaries, "dispatch_due_summaries", return_value=3) as service:
        assert tasks.dispatch_due_summaries() == 3
    service.assert_called_once_with()


def test_old_recap_task_names_stay_registered_and_do_nothing() -> None:
    import events.tasks  # noqa: F401  # registers the tasks

    names = [
        "events.tasks.send_daily_admin_recap",
        "events.tasks.send_admin_recap_pushover",
        "events.tasks.send_admin_recap_discord",
    ]
    assert all(n in current_app.tasks for n in names)
    with patch("common.safe_http.safe_request") as request, patch("httpx.post") as post:
        assert current_app.tasks[names[0]]()["status"] == "skipped"
        assert current_app.tasks[names[1]]("hi")["status"] == "skipped"
        assert current_app.tasks[names[2]]("hi")["status"] == "skipped"
    request.assert_not_called()
    post.assert_not_called()
