"""Sale records go after 10 full years, counted in Vienna time (#2099)."""

import typing as t
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from celery import current_app
from django.db import transaction
from django_celery_beat.models import PeriodicTask
from freezegun import freeze_time

from events.models import Event, Organization, PlatformFeeRecord, Refund, SaleRecordRefund
from events.service.sale_record_refunds import apply_membership_refunds
from events.tasks.sale_records import delete_expired_sale_records
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner

pytestmark = pytest.mark.django_db

_VIENNA = ZoneInfo("Europe/Vienna")


def _at(year: int, month: int = 6, day: int = 15) -> datetime:
    return datetime(year, month, day, 12, 0, tzinfo=_VIENNA)


def _record(
    *,
    sold_at: datetime | None,
    paid_at: datetime | None = None,
    source: str = PlatformFeeRecord.Source.TICKET,
    **values: t.Any,
) -> PlatformFeeRecord:
    return PlatformFeeRecord.objects.create(
        source=source,
        status=PlatformFeeRecord.Status.SUCCEEDED,
        sold_at=sold_at,
        paid_at=t.cast(datetime, paid_at or sold_at),
        amount=Decimal("10.00"),
        platform_fee=Decimal("0.50"),
        currency="EUR",
        **values,
    )


def _refund(record: PlatformFeeRecord, succeeded_at: datetime | None) -> SaleRecordRefund:
    status = Refund.RefundStatus.SUCCEEDED if succeeded_at else Refund.RefundStatus.PENDING
    return SaleRecordRefund.objects.create(
        record=record, amount=Decimal("1.00"), currency="EUR", status=status, succeeded_at=succeeded_at
    )


def _event(organization: Organization, end: datetime) -> Event:
    return Event.objects.create(organization=organization, name=f"Event {end}", start=end - timedelta(hours=2), end=end)


def _run_at(moment: datetime) -> int:
    with freeze_time(moment):
        return delete_expired_sale_records()


def _assert_goes_on_new_year(record: PlatformFeeRecord, year: int) -> None:
    """The record stays until the last second before 1 January ``year`` in Vienna, and goes then."""
    assert _run_at(datetime(year - 1, 12, 31, 23, 59, 59, tzinfo=_VIENNA)) == 0
    assert PlatformFeeRecord.objects.filter(pk=record.pk).exists()
    assert _run_at(datetime(year, 1, 1, tzinfo=_VIENNA)) == 1
    assert not PlatformFeeRecord.objects.filter(pk=record.pk).exists()


def test_a_sale_of_2026_goes_on_new_year_2037_with_its_refunds() -> None:
    record = _record(sold_at=_at(2026))
    _refund(record, _at(2026, 7))
    _refund(record, None)

    _assert_goes_on_new_year(record, 2037)

    assert not SaleRecordRefund.objects.exists()


@pytest.mark.parametrize(
    "sold_at",
    [datetime(2026, 1, 1, tzinfo=_VIENNA), datetime(2026, 12, 31, 23, 59, 59, tzinfo=_VIENNA)],
    ids=["first_second", "last_second"],
)
def test_the_year_of_a_sale_is_the_vienna_year(sold_at: datetime) -> None:
    """Both instants are in another year in another time zone."""
    _assert_goes_on_new_year(_record(sold_at=sold_at), 2037)


def test_an_event_that_ends_later_keeps_the_record(organization: Organization) -> None:
    end = _at(2027)
    record = _record(sold_at=_at(2026), event=_event(organization, end), event_end=end)

    _assert_goes_on_new_year(record, 2038)


@pytest.mark.parametrize(("moved_to", "goes"), [(2028, 2039), (2026, 2037)], ids=["later", "earlier"])
def test_the_live_end_of_the_event_wins_over_the_copy(organization: Organization, moved_to: int, goes: int) -> None:
    event = _event(organization, _at(2027))
    record = _record(sold_at=_at(2026), event=event, event_end=event.end)
    Event.objects.filter(pk=event.pk).update(start=_at(moved_to, 8, 1), end=_at(moved_to, 8, 2))

    _assert_goes_on_new_year(record, goes)


def test_the_copied_end_counts_when_the_event_is_gone(organization: Organization) -> None:
    event = _event(organization, _at(2027))
    record = _record(sold_at=_at(2026), event=event, event_end=event.end)
    event.delete()
    record.refresh_from_db()
    assert record.event_id is None

    _assert_goes_on_new_year(record, 2038)


@pytest.mark.parametrize("deleted", ["event", "organization"])
def test_the_last_end_counts_when_a_moved_event_is_gone(organization: Organization, deleted: str) -> None:
    """The event moved after the record was written, and was deleted later, alone or with its organization."""
    event = _event(organization, _at(2027))
    record = _record(sold_at=_at(2026), event=event, event_end=event.end, organization=organization)
    other = _record(sold_at=_at(2026), event_end=_at(2027))
    Event.objects.filter(pk=event.pk).update(start=_at(2028, 8, 1), end=_at(2028, 8, 2))

    (event if deleted == "event" else organization).delete()

    record.refresh_from_db()
    other.refresh_from_db()
    assert (record.event_id, record.event_end, other.event_end) == (None, _at(2028, 8, 2), _at(2027))


def test_a_later_refund_on_the_record_keeps_it() -> None:
    record = _record(sold_at=_at(2026), refunded_at=_at(2028), refund_amount=Decimal("1.00"))

    _assert_goes_on_new_year(record, 2039)


def test_a_later_refund_row_keeps_the_record_and_its_refunds() -> None:
    record = _record(sold_at=_at(2026))
    _refund(record, _at(2026, 7))
    _refund(record, _at(2029))

    assert _run_at(datetime(2039, 12, 31, 23, 59, 59, tzinfo=_VIENNA)) == 0
    assert record.refunds.count() == 2
    _assert_goes_on_new_year(record, 2040)


def test_an_old_record_without_a_sale_date_counts_from_the_payment() -> None:
    record = _record(sold_at=None, paid_at=_at(2027))

    _assert_goes_on_new_year(record, 2038)


def test_a_membership_record_counts_from_the_sale_date_before_the_payment_date() -> None:
    """A payment that staff recorded late: the money was handed over in the year before."""
    record = _record(sold_at=_at(2026), paid_at=_at(2027), source=PlatformFeeRecord.Source.MEMBERSHIP)

    _assert_goes_on_new_year(record, 2037)


def test_the_task_counts_records_and_not_refunds() -> None:
    for _ in range(2):
        record = _record(sold_at=_at(2026))
        for month in (7, 8, 9):
            _refund(record, _at(2026, month))
    young = _record(sold_at=_at(2030))

    assert _run_at(_at(2037)) == 2
    assert list(PlatformFeeRecord.objects.values_list("pk", flat=True)) == [young.pk]
    assert not SaleRecordRefund.objects.exists()


def test_the_beat_row_runs_a_registered_task_every_day() -> None:
    row = PeriodicTask.objects.select_related("crontab").get(task="events.delete_expired_sale_records")

    assert row.enabled
    assert row.crontab is not None
    assert (row.crontab.day_of_week, row.crontab.day_of_month, row.crontab.month_of_year) == ("*", "*", "*")
    assert (row.crontab.minute, row.crontab.hour, str(row.crontab.timezone)) == ("20", "3", "Europe/Vienna")
    assert row.task in current_app.tasks


@pytest.mark.django_db(transaction=True)
def test_a_refund_that_commits_during_the_run_keeps_its_record() -> None:
    record = _record(sold_at=_at(2026), source=PlatformFeeRecord.Source.MEMBERSHIP)
    gone = _record(sold_at=_at(2026))
    pause = _Pause(lambda sql: sql.startswith('UPDATE "events_platformfeerecord"'))
    runner = _Runner()

    @transaction.atomic
    def refund() -> None:
        locked = PlatformFeeRecord.objects.select_for_update().get(pk=record.pk)
        apply_membership_refunds(locked, 400, may_reopen=False)

    with freeze_time(_at(2037), ignore=["threading"]):
        runner.start("refund", refund, pause)
        try:
            assert pause.reached.wait(timeout=10), "the refund never wrote the record"
            cleanup = runner.start("cleanup", delete_expired_sale_records)
            _assert_waits_on_lock(cleanup)
        finally:
            pause.release.set()
            runner.join()

    assert runner.outcome["refund"][0] == "ok", runner.outcome["refund"]
    assert runner.outcome["cleanup"] == ("ok", 1)
    record.refresh_from_db()
    assert record.refund_amount == Decimal("4.00")
    assert not PlatformFeeRecord.objects.filter(pk=gone.pk).exists()
