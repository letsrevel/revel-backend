"""A late, missed or interrupted digest sweep loses and repeats nothing (#2105)."""

import typing as t
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from threading import Event
from time import sleep
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.db import connection, transaction
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time

from accounts.models import RevelUser
from common.templatetags.markdown_tags import markdown
from notifications.enums import DeliveryChannel, NotificationType
from notifications.models import EmailSuppression, Notification, NotificationDelivery, NotificationPreference
from notifications.service import digest
from notifications.service.digest import DigestResult
from notifications.service.email_policy import suppress
from notifications.tasks import deliver_to_channel, send_notification_digests

pytestmark = pytest.mark.django_db

Frequency = NotificationPreference.DigestFrequency
MONDAY_9 = datetime(2026, 12, 7, 8, tzinfo=UTC)  # 09:00 in Vienna


@pytest.fixture
def send() -> t.Iterator[MagicMock]:
    with patch("common.tasks.send_email.delay") as mock:
        yield mock


def _digest_user(user: RevelUser, frequency: str, send_time: time = time(9)) -> None:
    NotificationPreference.objects.filter(user=user).update(digest_frequency=frequency, digest_send_time=send_time)


def _notify(user: RevelUser, at: datetime, title: str) -> Notification:
    with freeze_time(at):
        return Notification.objects.create(
            user=user, notification_type=NotificationType.EVENT_OPEN, context={"k": "v"}, title=title, body="b"
        )


def _sweep(at: datetime) -> int:
    with freeze_time(at):
        return int(send_notification_digests()["digests_sent"])


def _bodies(send: MagicMock) -> list[str]:
    return [call.kwargs["body"] for call in send.call_args_list]


def test_notification_between_two_uneven_sweeps_is_sent(send: MagicMock, regular_user: RevelUser) -> None:
    _digest_user(regular_user, Frequency.HOURLY)
    _sweep(MONDAY_9)
    _notify(regular_user, MONDAY_9 + timedelta(minutes=1), "Between")
    assert _sweep(MONDAY_9 + timedelta(hours=1, minutes=5)) == 1
    assert "Between" in _bodies(send)[0]


def test_daily_digest_covers_the_25_hour_day(send: MagicMock, regular_user: RevelUser) -> None:
    _digest_user(regular_user, Frequency.DAILY)
    _sweep(datetime(2026, 10, 24, 7, tzinfo=UTC))
    _notify(regular_user, datetime(2026, 10, 24, 7, 30, tzinfo=UTC), "Clock change")
    assert _sweep(datetime(2026, 10, 25, 8, tzinfo=UTC)) == 1


@pytest.mark.parametrize(("frequency", "period"), [(Frequency.DAILY, 1), (Frequency.WEEKLY, 7)])
def test_late_sweep_still_sends_the_digest(
    send: MagicMock, regular_user: RevelUser, frequency: str, period: int
) -> None:
    _digest_user(regular_user, frequency)
    _sweep(MONDAY_9 - timedelta(days=period))
    _notify(regular_user, MONDAY_9 - timedelta(hours=3), "Due")
    assert _sweep(MONDAY_9 + timedelta(hours=3)) == 1


def test_notification_created_while_rendering_is_not_recorded(send: MagicMock, regular_user: RevelUser) -> None:
    _digest_user(regular_user, Frequency.HOURLY)
    _notify(regular_user, MONDAY_9 - timedelta(minutes=10), "In the email")
    send.side_effect = lambda **_: _notify(regular_user, MONDAY_9, "Too late")
    _sweep(MONDAY_9)
    send.side_effect = None
    assert "Too late" not in _bodies(send)[0]
    assert not NotificationDelivery.objects.filter(
        notification__title="Too late", channel=DeliveryChannel.EMAIL
    ).exists()


def _email_deliveries(user: RevelUser) -> int:
    return NotificationDelivery.objects.filter(notification__user=user, channel=DeliveryChannel.EMAIL).count()


def _last_digest_at(user: RevelUser) -> datetime | None:
    return NotificationPreference.objects.get(user=user).last_digest_at


class TestInterruptedSweep:
    def test_stop_before_the_publish_loses_nothing(self, send: MagicMock, regular_user: RevelUser) -> None:
        _digest_user(regular_user, Frequency.DAILY)
        _sweep(MONDAY_9 - timedelta(days=1))
        _notify(regular_user, MONDAY_9 - timedelta(minutes=10), "Once")
        with patch("notifications.service.digest.render_to_string", side_effect=SystemExit), pytest.raises(SystemExit):
            _sweep(MONDAY_9)
        send.assert_not_called()
        assert _email_deliveries(regular_user) == 0
        assert _last_digest_at(regular_user) == MONDAY_9 - timedelta(days=1)

        assert [_sweep(MONDAY_9 + timedelta(hours=n)) for n in (1, 2, 24)] == [1, 0, 0]
        assert send.call_count == 1

    def test_the_record_is_written_before_the_publish(self, send: MagicMock, regular_user: RevelUser) -> None:
        """Only the commit comes after the publish, so a stop there is the one case that repeats a digest."""
        _digest_user(regular_user, Frequency.HOURLY)
        _notify(regular_user, MONDAY_9 - timedelta(minutes=10), "Once")
        recorded: list[tuple[int, datetime | None]] = []
        send.side_effect = lambda **_: recorded.append((_email_deliveries(regular_user), _last_digest_at(regular_user)))
        _sweep(MONDAY_9)
        assert recorded == [(1, MONDAY_9)]

    def test_failed_publish_leaves_no_record(self, send: MagicMock, regular_user: RevelUser) -> None:
        _digest_user(regular_user, Frequency.HOURLY)
        _notify(regular_user, MONDAY_9 - timedelta(minutes=10), "Once")
        send.side_effect = ConnectionError
        with pytest.raises(RuntimeError):
            _sweep(MONDAY_9)
        assert _email_deliveries(regular_user) == 0
        assert _last_digest_at(regular_user) == MONDAY_9 - timedelta(hours=1)  # not served

        send.side_effect = None
        assert _sweep(MONDAY_9 + timedelta(hours=1)) == 1

    def test_one_failing_user_does_not_stop_the_others(
        self, send: MagicMock, regular_user: RevelUser, member_user: RevelUser
    ) -> None:
        users = [regular_user, member_user]
        for user in users:
            _digest_user(user, Frequency.HOURLY)
            _notify(user, MONDAY_9 - timedelta(minutes=10), "Once")
        send.side_effect = [ConnectionError, None]
        with pytest.raises(RuntimeError, match="1 digests failed"):
            _sweep(MONDAY_9)
        assert sorted(_email_deliveries(user) for user in users) == [0, 1]

    def test_soft_time_limit_stops_the_sweep(
        self, send: MagicMock, regular_user: RevelUser, member_user: RevelUser
    ) -> None:
        for user in (regular_user, member_user):
            _digest_user(user, Frequency.HOURLY)
            _notify(user, MONDAY_9 - timedelta(minutes=10), "Once")
        send.side_effect = [SoftTimeLimitExceeded, None, None]
        with pytest.raises(SoftTimeLimitExceeded):
            _sweep(MONDAY_9)
        assert send.call_count == 1
        assert _sweep(MONDAY_9 + timedelta(hours=1)) == 2


class TestNotificationThatCannotBeRendered:
    """It is left out and logged. It must not stop the digests of its user."""

    @pytest.fixture(autouse=True)
    def _markdown_fails_for_one_body(self) -> t.Iterator[None]:

        def fail_for_one(value: str) -> str:
            if value.startswith("Secret"):
                raise ValueError(value)  # an exception can quote the content
            return markdown(value)

        with patch("notifications.service.digest.markdown", side_effect=fail_for_one):
            yield

    @staticmethod
    def _break(notification: Notification, how: str) -> None:
        change: dict[str, t.Any] = {"context": ["not a dict"]} if how == "context" else {"body": "Secret body"}
        Notification.objects.filter(pk=notification.pk).update(**change)

    @pytest.mark.parametrize("how", ["context", "body"])
    def test_the_rest_goes_out(self, send: MagicMock, regular_user: RevelUser, how: str) -> None:
        _digest_user(regular_user, Frequency.DAILY)
        titles = ("First", "Secret title", "Third")
        first, bad, third = (_notify(regular_user, MONDAY_9 - timedelta(hours=3), title) for title in titles)
        self._break(bad, how)

        with patch("notifications.service.digest.logger") as logger:
            assert _sweep(MONDAY_9) == 1
        assert [title in _bodies(send)[0] for title in titles] == [True, False, True]
        assert send.call_args.kwargs["subject"] == "2 new notifications"
        emailed = NotificationDelivery.objects.filter(channel=DeliveryChannel.EMAIL)
        assert set(emailed.values_list("notification_id", flat=True)) == {first.pk, third.pk}
        logger.error.assert_called_once()
        assert logger.error.call_args.args == ("digest_item_failed",)
        logged = logger.error.call_args.kwargs
        assert logged["notification_id"] == str(bad.pk)
        assert logged["notification_type"] == NotificationType.EVENT_OPEN
        assert "Secret title" not in str(logged)
        assert "Secret body" not in str(logged)
        bad.refresh_from_db()
        assert bad.read_at is None

        _notify(regular_user, MONDAY_9 + timedelta(hours=1), "Next day")
        assert [_sweep(MONDAY_9 + timedelta(hours=n)) for n in (1, 24)] == [0, 1]
        assert send.call_args.kwargs["subject"] == "1 new notification"

    def test_only_bad_items_fail_the_task_once_and_serve_the_slot(
        self, send: MagicMock, regular_user: RevelUser, member_user: RevelUser
    ) -> None:
        for user in (regular_user, member_user):
            _digest_user(user, Frequency.DAILY)
        _notify(member_user, MONDAY_9 - timedelta(hours=3), "Good")
        for _ in range(2):
            self._break(_notify(regular_user, MONDAY_9 - timedelta(hours=3), "Bad"), "context")
        with pytest.raises(RuntimeError, match="1 digests failed"):
            _sweep(MONDAY_9)
        send.assert_called_once()
        assert send.call_args.kwargs["to"] == member_user.email
        assert [_email_deliveries(user) for user in (regular_user, member_user)] == [0, 1]
        assert [_last_digest_at(user) for user in (regular_user, member_user)] == [MONDAY_9, MONDAY_9]

        _notify(regular_user, MONDAY_9 + timedelta(hours=1), "Next day")
        with patch("notifications.service.digest.logger") as logger:
            assert [_sweep(MONDAY_9 + timedelta(hours=n)) for n in (1, 24)] == [0, 1]
        logger.error.assert_not_called()  # the bad items are out of the window

    def test_bad_item_in_the_overlap_fails_the_next_hourly_sweep_once_more(
        self, send: MagicMock, regular_user: RevelUser
    ) -> None:
        """The next hourly digest looks back one more hour, so it tries the item a second time, and then no more."""
        _digest_user(regular_user, Frequency.HOURLY)
        self._break(_notify(regular_user, MONDAY_9 - timedelta(minutes=30), "Bad"), "context")
        for hour in (0, 1):
            with pytest.raises(RuntimeError):
                _sweep(MONDAY_9 + timedelta(hours=hour))
        assert _sweep(MONDAY_9 + timedelta(hours=2)) == 0
        send.assert_not_called()

    def test_soft_time_limit_in_an_item_rolls_back(self, send: MagicMock, regular_user: RevelUser) -> None:
        _digest_user(regular_user, Frequency.DAILY)
        _sweep(MONDAY_9 - timedelta(days=1))
        _notify(regular_user, MONDAY_9 - timedelta(hours=3), "Due")
        with patch("notifications.service.digest.markdown", side_effect=SoftTimeLimitExceeded):
            with pytest.raises(SoftTimeLimitExceeded):
                _sweep(MONDAY_9)
        assert _last_digest_at(regular_user) == MONDAY_9 - timedelta(days=1)
        assert _sweep(MONDAY_9 + timedelta(hours=1)) == 1


class TestSlot:
    def test_hourly_digest_after_a_long_outage(self, send: MagicMock, regular_user: RevelUser) -> None:
        _digest_user(regular_user, Frequency.HOURLY)
        _sweep(MONDAY_9)
        _notify(regular_user, MONDAY_9 + timedelta(minutes=1), "Outage")
        assert _sweep(MONDAY_9 + timedelta(hours=20)) == 1

    def test_missed_hourly_sweep_runs_late_and_the_next_one_on_time(
        self, send: MagicMock, regular_user: RevelUser
    ) -> None:
        _digest_user(regular_user, Frequency.HOURLY)
        sent = []
        for minutes in (0, 50, 60):
            at = MONDAY_9 + timedelta(minutes=minutes)
            _notify(regular_user, at - timedelta(minutes=1), f"n{minutes}")
            sent.append(_sweep(at))
        assert sent == [1, 0, 1]

    @pytest.mark.parametrize("frequency", [Frequency.DAILY, Frequency.WEEKLY])
    def test_slot_with_nothing_to_send_is_served(
        self, send: MagicMock, regular_user: RevelUser, frequency: str
    ) -> None:
        """Also for a user with an empty ``last_digest_at``. A later notification waits for the next slot."""
        _digest_user(regular_user, frequency)
        assert _sweep(MONDAY_9) == 0
        assert _last_digest_at(regular_user) == MONDAY_9
        _notify(regular_user, MONDAY_9 + timedelta(minutes=20), "Later")
        period = timedelta(days=1 if frequency == Frequency.DAILY else 7)
        assert [_sweep(MONDAY_9 + at) for at in (timedelta(hours=1), timedelta(hours=6), period)] == [0, 0, 1]

    @pytest.mark.parametrize("frequency", [Frequency.DAILY, Frequency.WEEKLY])
    def test_first_sweep_after_the_deploy_sends_nothing_outside_the_send_time(
        self, send: MagicMock, regular_user: RevelUser, frequency: str
    ) -> None:
        _digest_user(regular_user, frequency)
        _notify(regular_user, MONDAY_9 - timedelta(hours=3), "Old")
        assert _sweep(MONDAY_9 + timedelta(hours=3)) == 0
        assert _sweep(MONDAY_9 + timedelta(hours=4)) == 0

    def test_first_digest_after_the_deploy_has_no_old_notifications(
        self, send: MagicMock, regular_user: RevelUser
    ) -> None:
        _digest_user(regular_user, Frequency.DAILY)
        for days in range(1, 31):
            _notify(regular_user, MONDAY_9 - timedelta(days=days, minutes=-1), f"<{days} days>")
        assert [_sweep(MONDAY_9 + timedelta(hours=n)) for n in range(3)] == [1, 0, 0]
        assert [f"<{days} days>" in _bodies(send)[0] for days in (1, 2, 3, 30)] == [True, False, False, False]

    @pytest.mark.parametrize("frequency", [Frequency.DAILY, Frequency.WEEKLY])
    def test_first_digest_that_fails_is_sent_by_the_next_sweep(
        self, send: MagicMock, regular_user: RevelUser, frequency: str
    ) -> None:
        _digest_user(regular_user, frequency)
        _notify(regular_user, MONDAY_9 - timedelta(hours=3), "Due")
        send.side_effect = [ConnectionError, None]
        with pytest.raises(RuntimeError):
            _sweep(MONDAY_9)
        assert _sweep(MONDAY_9 + timedelta(hours=1)) == 1

    @pytest.mark.parametrize("frequency", [Frequency.DAILY, Frequency.WEEKLY])
    def test_digest_sent_before_its_send_time_is_not_due_again(
        self, send: MagicMock, regular_user: RevelUser, frequency: str
    ) -> None:
        _digest_user(regular_user, frequency, time(9, 15))
        _notify(regular_user, MONDAY_9 - timedelta(hours=1), "First")
        assert _sweep(MONDAY_9) == 1
        _notify(regular_user, MONDAY_9 + timedelta(minutes=5), "Second")
        period = timedelta(days=1 if frequency == Frequency.DAILY else 7)
        assert [_sweep(MONDAY_9 + at) for at in (timedelta(hours=1), period)] == [0, 1]

    @pytest.mark.parametrize("frequency", [Frequency.HOURLY, Frequency.DAILY])
    def test_outage_of_several_days_loses_nothing(
        self, send: MagicMock, regular_user: RevelUser, frequency: str
    ) -> None:
        _digest_user(regular_user, frequency)
        _sweep(MONDAY_9)
        for hours in range(1, 100, 9):
            _notify(regular_user, MONDAY_9 + timedelta(hours=hours), f"<{hours} hours>")
        assert _sweep(MONDAY_9 + timedelta(hours=100)) == 1
        assert all(f"<{hours} hours>" in _bodies(send)[0] for hours in range(1, 100, 9))

    def test_notification_committed_after_the_sweep_is_in_the_next_digest(
        self, send: MagicMock, regular_user: RevelUser
    ) -> None:
        _digest_user(regular_user, Frequency.HOURLY)
        _sweep(MONDAY_9)
        _notify(regular_user, MONDAY_9 - timedelta(minutes=1), "Slow transaction")
        assert _sweep(MONDAY_9 + timedelta(hours=1)) == 1

    def test_a_sweep_writes_only_the_rows_that_need_it(
        self, send: MagicMock, regular_user: RevelUser, member_user: RevelUser
    ) -> None:
        """Postgres gives a row a new ``ctid`` on every update, also when no value changes."""
        _digest_user(regular_user, Frequency.DAILY)
        _digest_user(member_user, Frequency.IMMEDIATE)

        def versions() -> list[t.Any]:
            with connection.cursor() as cursor:
                cursor.execute("SELECT user_id, ctid::text FROM notifications_notificationpreference ORDER BY 1")
                return list(cursor.fetchall())

        before_first = dict(versions())
        _sweep(MONDAY_9)
        after_first = versions()
        assert dict(after_first)[member_user.pk] == before_first[member_user.pk]
        assert dict(after_first)[regular_user.pk] != before_first[regular_user.pk]
        _sweep(MONDAY_9 + timedelta(hours=1))
        assert versions() == after_first

    @pytest.mark.parametrize("recorded", [MONDAY_9 + timedelta(minutes=5), None], ids=["served", "digest_turned_off"])
    def test_a_sweep_does_not_undo_what_a_later_one_recorded(
        self, send: MagicMock, regular_user: RevelUser, recorded: datetime | None
    ) -> None:
        """A second sweep serves the user, or clears the value, while the first one still runs with nothing to send."""
        _digest_user(regular_user, Frequency.HOURLY)

        def recorded_by_another_sweep(prefs: NotificationPreference) -> QuerySet[Notification]:
            NotificationPreference.objects.filter(pk=prefs.pk).update(last_digest_at=recorded)
            return Notification.objects.none()

        with patch("notifications.service.digest.get_digest_items", side_effect=recorded_by_another_sweep):
            assert _sweep(MONDAY_9) == 0
        assert _last_digest_at(regular_user) == recorded

    def test_early_stop_still_marks_the_users_with_nothing_to_send(
        self, send: MagicMock, regular_user: RevelUser, member_user: RevelUser
    ) -> None:
        for user in (regular_user, member_user):
            _digest_user(user, Frequency.DAILY)
        with patch(
            "notifications.service.digest.get_digest_items",
            side_effect=[Notification.objects.none(), SoftTimeLimitExceeded],
        ):
            with pytest.raises(SoftTimeLimitExceeded):
                _sweep(MONDAY_9)
        assert sorted(t.cast(datetime, _last_digest_at(user)) for user in (regular_user, member_user)) == [
            MONDAY_9 - timedelta(hours=1),
            MONDAY_9,
        ]

    @pytest.mark.parametrize(
        "off",
        [
            {"silence_all_notifications": True},
            {"enabled_channels": [DeliveryChannel.IN_APP]},
            {"digest_frequency": Frequency.IMMEDIATE},
        ],
        ids=lambda off: next(iter(off)),
    )
    def test_digest_turned_on_again_waits_for_the_send_time(
        self, send: MagicMock, regular_user: RevelUser, off: dict[str, t.Any]
    ) -> None:
        _digest_user(regular_user, Frequency.WEEKLY)
        prefs = NotificationPreference.objects.filter(user=regular_user)
        on = prefs.values(*off).get()
        _sweep(MONDAY_9)
        prefs.update(**off)
        _sweep(MONDAY_9 + timedelta(days=1))
        _notify(regular_user, MONDAY_9 + timedelta(days=1), "While off")
        prefs.update(**on)

        wednesday = MONDAY_9 + timedelta(days=16)
        _notify(regular_user, wednesday, "While on")
        assert [_sweep(wednesday + timedelta(hours=n)) for n in (7, 8)] == [0, 0]
        assert _sweep(MONDAY_9 + timedelta(days=21)) == 1
        assert "While on" in _bodies(send)[0]
        assert "While off" not in _bodies(send)[0]


class TestSettingsAreReadAtSendTime:
    """The sweep loads its list once. What changes after that must still count."""

    @pytest.mark.parametrize(
        "change",
        [
            {"silence_all_notifications": True},
            {"enabled_channels": [DeliveryChannel.IN_APP]},
            {"digest_frequency": Frequency.IMMEDIATE},
            {"digest_send_time": time(15)},
            {"notification_type_settings": {NotificationType.EVENT_OPEN: {"enabled": False}}},
            {"last_digest_at": MONDAY_9},
        ],
        ids=lambda change: next(iter(change)),
    )
    def test_changed_preferences(self, send: MagicMock, regular_user: RevelUser, change: dict[str, t.Any]) -> None:
        self._assert_sent_only_without(
            send, regular_user, lambda: NotificationPreference.objects.filter(user=regular_user).update(**change)
        )

    def test_erased(self, send: MagicMock, regular_user: RevelUser) -> None:
        self._assert_sent_only_without(
            send, regular_user, lambda: RevelUser.objects.filter(pk=regular_user.pk).update(erased_at=MONDAY_9)
        )

    def test_suppressed(self, send: MagicMock, regular_user: RevelUser) -> None:
        self._assert_sent_only_without(send, regular_user, lambda: _suppress(regular_user))

    def _assert_sent_only_without(self, send: MagicMock, user: RevelUser, change: t.Callable[[], t.Any]) -> None:
        _digest_user(user, Frequency.DAILY)
        _notify(user, MONDAY_9 - timedelta(hours=1), "Due")
        real = digest.send_due_digest

        def change_first(prefs_id: UUID) -> DigestResult:
            change()
            return real(prefs_id)

        with patch("notifications.service.digest.send_due_digest", side_effect=change_first) as called:
            assert _sweep(MONDAY_9) == 0
        called.assert_called_once()
        send.assert_not_called()
        assert _email_deliveries(user) == 0


def _suppress(user: RevelUser) -> None:
    suppress(user.email, EmailSuppression.Reason.HARD_BOUNCE, EmailSuppression.Source.PROVIDER)


class TestDirectEmailNeverComesBack:
    """The wider lookback must not bring back an email that went out, or that was refused on purpose."""

    @pytest.mark.parametrize("case", ["sent", "suppressed", "refused"])
    def test_not_in_a_later_digest(self, send: MagicMock, regular_user: RevelUser, case: str) -> None:
        _digest_user(regular_user, Frequency.DAILY)
        prefs = NotificationPreference.objects.filter(user=regular_user)
        created = MONDAY_9 - timedelta(hours=20)
        notification = _notify(regular_user, created, "Direct")
        with freeze_time(created):
            delivery = NotificationDelivery.objects.create(notification=notification, channel=DeliveryChannel.EMAIL)
            if case == "suppressed":
                _suppress(regular_user)
            if case == "refused":
                prefs.update(notification_type_settings={NotificationType.EVENT_OPEN: {"enabled": False}})
            deliver_to_channel(str(delivery.pk))
        delivery.refresh_from_db()
        assert delivery.status == {"sent": "sent", "suppressed": "failed", "refused": "skipped"}[case]

        # The reason is gone again, so only the delivery row keeps the notification out.
        EmailSuppression.objects.all().delete()
        prefs.update(notification_type_settings={})
        assert [_sweep(MONDAY_9 + timedelta(days=n)) for n in range(3)] == [0, 0, 0]
        send.assert_not_called()

        # Control: without the delivery row, the same lookback does include it.
        delivery.delete()
        prefs.update(last_digest_at=MONDAY_9 - timedelta(days=1))
        assert _sweep(MONDAY_9 + timedelta(days=3)) == 1


def _sweep_queries(at: datetime) -> int:
    with CaptureQueriesContext(connection) as queries:
        _sweep(at)
    return len(queries)


def test_query_count_does_not_grow_with_the_notifications(send: MagicMock, regular_user: RevelUser) -> None:
    _digest_user(regular_user, Frequency.HOURLY)
    counts = []
    for hour, size in enumerate((1, 1, 20)):  # the first sweep fills the caches
        at = MONDAY_9 + timedelta(hours=hour)
        for n in range(size):
            _notify(regular_user, at - timedelta(minutes=1), f"n{n}")
        counts.append(_sweep_queries(at))
    assert send.call_count == 3
    assert counts[1] == counts[2]


@pytest.mark.django_db(transaction=True)
def test_two_sweeps_at_the_same_time_send_one_digest(regular_user: RevelUser) -> None:
    """Real commits and two connections: the second sweep must wait, and then find the slot served.

    The first one commits a new notification together with its digest. A second sweep that checked the slot
    before it waited would send that notification in a second digest.
    """
    _digest_user(regular_user, Frequency.HOURLY)
    _notify(regular_user, MONDAY_9 - timedelta(minutes=10), "Once")
    publishing, second_has_read = Event(), Event()
    real = digest.send_due_digest

    def publish(**_: t.Any) -> None:
        Notification.objects.create(
            user=regular_user, notification_type=NotificationType.EVENT_OPEN, context={"k": "v"}, title="New"
        )
        publishing.set()
        assert second_has_read.wait(20)
        sleep(0.5)  # the second sweep is now at the lock

    def send_due(prefs_id: UUID) -> DigestResult:
        if publishing.is_set():
            second_has_read.set()
        return real(prefs_id)

    def sweep() -> int:
        try:
            return int(send_notification_digests()["digests_sent"])
        finally:
            connection.close()

    with (
        freeze_time(MONDAY_9),
        patch("common.tasks.send_email.delay", side_effect=publish) as send,
        patch("notifications.service.digest.send_due_digest", side_effect=send_due),
        ThreadPoolExecutor(2) as pool,
    ):
        first = pool.submit(sweep)
        assert publishing.wait(20)
        second = pool.submit(sweep)
        assert [first.result(30), second.result(30)] == [1, 0]
    assert send.call_count == 1
    assert _email_deliveries(regular_user) == 1


@pytest.mark.django_db(transaction=True)
def test_digest_waits_for_a_dispatch_that_sends_the_same_email(send: MagicMock, regular_user: RevelUser) -> None:
    """The dispatch holds the notification and records its email. The digest must see that record after the wait."""
    _digest_user(regular_user, Frequency.HOURLY)
    notification = _notify(regular_user, MONDAY_9 - timedelta(minutes=10), "Dispatched")
    found_pending = Event()
    real = digest.send_due_digest

    def send_due(prefs_id: UUID) -> DigestResult:
        found_pending.set()
        return real(prefs_id)

    def sweep() -> int:
        try:
            return int(send_notification_digests()["digests_sent"])
        finally:
            connection.close()

    with (
        freeze_time(MONDAY_9),
        patch("notifications.service.digest.send_due_digest", side_effect=send_due),
        ThreadPoolExecutor(1) as pool,
    ):
        with transaction.atomic():
            Notification.objects.select_for_update(no_key=True).get(pk=notification.pk)
            NotificationDelivery.objects.create(notification=notification, channel=DeliveryChannel.EMAIL)
            result = pool.submit(sweep)
            assert found_pending.wait(20)
            sleep(0.5)  # the digest is now at the lock
        assert result.result(30) == 0
    send.assert_not_called()
    assert _email_deliveries(regular_user) == 1
