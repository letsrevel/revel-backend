"""A force full delete gives back the places of the issued holdings that it removes (#1631)."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from accounts.tasks import delete_user_account, requeue_stale_account_deletions
from accounts.tasks.gdpr import account_deletion_dispatch
from events.models import DiscountCode, Event, EventSeries, HeldSeriesPass, SeriesPass, Ticket, TicketTier
from events.tests.test_account_erasure.conftest import make_ticket

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]
_ENQUEUE = "events.service.account_deletion_service.enqueue_waitlist_processing"
_NEW_FUNCTION = "events.service.account_deletion_service.release_capacity_of_force_deleted_holdings"


def _sold(model: type[TicketTier] | type[SeriesPass], pk: t.Any) -> int:
    return model.objects.get(pk=pk).quantity_sold


def _erase_then_force_delete(user: RevelUser) -> MagicMock:
    """Erase the account in place (it keeps its holdings), then force the full delete; return the waitlist mock."""
    delete_user_account(str(user.pk))
    assert RevelUser.objects.filter(pk=user.pk, erased_at__isnull=False).exists()
    with patch(_ENQUEUE) as enqueue:
        delete_user_account(str(user.pk), force_full_delete=True)
    assert not RevelUser.objects.filter(pk=user.pk).exists()
    return enqueue


def _held_pass(user: RevelUser, event: Event, status: str) -> tuple[SeriesPass, HeldSeriesPass]:
    series_pass = SeriesPass.objects.create(
        event_series=t.cast(EventSeries, event.event_series),
        name="Season",
        price=Decimal("0.00"),  # a FREE pass has no price; the tests check only the sold counts
        pro_rata_discount=Decimal("0.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    held = HeldSeriesPass.objects.create(
        series_pass=series_pass, user=user, status=status, price_paid=series_pass.price
    )
    return series_pass, held


class TestForceFullDeleteReleasesPlaces:
    def test_a_kept_active_ticket_gives_back_its_place_and_starts_the_waitlist(
        self, holder: RevelUser, ended_event_factory: Factory
    ) -> None:
        """Regression: before the fix the cascade removed the ticket and the tier kept the place."""
        event = ended_event_factory(-timedelta(days=7))
        ticket = make_ticket(holder, event)
        TicketTier.objects.filter(pk=ticket.tier_id).update(quantity_sold=3)

        enqueue = _erase_then_force_delete(holder)

        assert _sold(TicketTier, ticket.tier_id) == 2
        enqueue.assert_called_once_with(event.pk)

    def test_a_kept_active_held_pass_and_its_ticket_give_back_both_places(
        self, holder: RevelUser, ended_event_factory: Factory
    ) -> None:
        event = ended_event_factory(-timedelta(days=7))
        series_pass, held = _held_pass(holder, event, HeldSeriesPass.HeldSeriesPassStatus.ACTIVE)
        ticket = make_ticket(holder, event, held_pass=held)
        SeriesPass.objects.filter(pk=series_pass.pk).update(quantity_sold=4)
        TicketTier.objects.filter(pk=ticket.tier_id).update(quantity_sold=4)

        _erase_then_force_delete(holder)

        assert _sold(SeriesPass, series_pass.pk) == 3
        assert _sold(TicketTier, ticket.tier_id) == 3

    def test_a_checked_in_ticket_gives_back_its_place(self, holder: RevelUser, ended_event_factory: Factory) -> None:
        ticket = make_ticket(holder, ended_event_factory(-timedelta(days=1)), status=Ticket.TicketStatus.CHECKED_IN)
        TicketTier.objects.filter(pk=ticket.tier_id).update(quantity_sold=1)

        _erase_then_force_delete(holder)

        assert _sold(TicketTier, ticket.tier_id) == 0

    def test_a_cancelled_ticket_and_a_cancelled_pass_do_not_give_back_again(
        self, holder: RevelUser, ended_event_factory: Factory
    ) -> None:
        """Both gave their place back when they were cancelled; a checked-in ticket of the pass still counts once."""
        event = ended_event_factory(-timedelta(days=7))
        series_pass, held = _held_pass(holder, event, HeldSeriesPass.HeldSeriesPassStatus.CANCELLED)
        checked_in = make_ticket(holder, event, status=Ticket.TicketStatus.CHECKED_IN, held_pass=held)
        cancelled = make_ticket(holder, event, status=Ticket.TicketStatus.CANCELLED)
        SeriesPass.objects.filter(pk=series_pass.pk).update(quantity_sold=5)
        TicketTier.objects.filter(pk=cancelled.tier_id).update(quantity_sold=5)
        TicketTier.objects.filter(pk=checked_in.tier_id).update(quantity_sold=5)

        _erase_then_force_delete(holder)

        assert _sold(SeriesPass, series_pass.pk) == 5
        assert _sold(TicketTier, cancelled.tier_id) == 5
        assert _sold(TicketTier, checked_in.tier_id) == 4

    def test_the_decrement_is_floored_at_zero(self, holder: RevelUser, ended_event_factory: Factory) -> None:
        ticket = make_ticket(holder, ended_event_factory(-timedelta(days=7)))
        TicketTier.objects.filter(pk=ticket.tier_id).update(quantity_sold=0)

        _erase_then_force_delete(holder)

        assert _sold(TicketTier, ticket.tier_id) == 0

    def test_the_pass_decrement_is_floored_at_zero(self, holder: RevelUser, ended_event_factory: Factory) -> None:
        series_pass, _held = _held_pass(holder, ended_event_factory(-timedelta(days=7)), "active")
        SeriesPass.objects.filter(pk=series_pass.pk).update(quantity_sold=0)

        _erase_then_force_delete(holder)

        assert _sold(SeriesPass, series_pass.pk) == 0

    def test_a_pending_and_an_active_ticket_of_one_tier_give_back_exactly_two_places(
        self, holder: RevelUser, ended_event_factory: Factory
    ) -> None:
        """The two release functions each read their own statuses, so nothing is released twice."""
        event = ended_event_factory(-timedelta(days=7))
        active = make_ticket(holder, event)
        Ticket.objects.create(
            event=event, tier=active.tier, user=holder, status=Ticket.TicketStatus.PENDING, guest_name="P"
        )
        TicketTier.objects.filter(pk=active.tier_id).update(quantity_sold=5)

        _erase_then_force_delete(holder)

        assert _sold(TicketTier, active.tier_id) == 3

    def test_the_discount_use_of_an_active_ticket_stays(self, holder: RevelUser, ended_event_factory: Factory) -> None:
        event = ended_event_factory(-timedelta(days=7))
        code = DiscountCode.objects.create(
            code="KEEP",
            organization=event.organization,
            discount_type=DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("5.00"),
            max_uses=10,
            is_active=True,
        )
        DiscountCode.objects.filter(pk=code.pk).update(times_used=1)
        make_ticket(holder, event, discount_code=code)

        _erase_then_force_delete(holder)

        assert DiscountCode.objects.get(pk=code.pk).times_used == 1


def _queue_with_api_mark(user: RevelUser) -> tuple[tuple[t.Any, ...], dict[str, t.Any]]:
    """The call that the self-service confirm queues: the account is inactive and carries a mark."""
    mark = timezone.now()
    RevelUser.objects.filter(pk=user.pk).update(is_active=False, deletion_requested_at=mark)
    return (str(user.pk),), {"deletion_mark": mark.isoformat()}


def _queue_with_ban(user: RevelUser) -> tuple[tuple[t.Any, ...], dict[str, t.Any]]:
    """The call that a global ban queues for a pending deletion (``account_deletion_dispatch`` without a flag)."""
    with patch("accounts.tasks.gdpr.delete_user_account.delay") as delay:
        account_deletion_dispatch(str(user.pk))()
    return tuple(delay.call_args.args), dict(delay.call_args.kwargs)


def _queue_with_admin(user: RevelUser) -> tuple[tuple[t.Any, ...], dict[str, t.Any]]:
    """The call that the normal admin delete queues (``_queue_account_erasure``)."""
    from accounts.admin import user as admin_user

    with (
        patch("accounts.tasks.gdpr.delete_user_account.delay") as delay,
        patch("django.db.transaction.on_commit") as oc,
    ):
        admin_user._queue_account_erasure([user.pk])
        oc.call_args.args[0]()
    return tuple(delay.call_args.args), dict(delay.call_args.kwargs)


def _queue_with_sweep(user: RevelUser) -> tuple[tuple[t.Any, ...], dict[str, t.Any]]:
    """The call that the stale-deletion sweep queues."""
    RevelUser.objects.filter(pk=user.pk).update(
        is_active=False, deletion_requested_at=timezone.now() - timedelta(days=30)
    )
    with patch("accounts.tasks.gdpr.delete_user_account.delay") as delay:
        requeue_stale_account_deletions()
    return tuple(delay.call_args.args), dict(delay.call_args.kwargs)


@pytest.mark.parametrize("queue", [_queue_with_api_mark, _queue_with_ban, _queue_with_admin, _queue_with_sweep])
def test_a_normal_deletion_never_calls_the_force_release_and_keeps_the_places(
    holder: RevelUser, ended_event_factory: Factory, queue: t.Callable[[RevelUser], tuple[t.Any, t.Any]]
) -> None:
    """Only the superuser action releases kept holdings: every other caller keeps them, so the places stay taken."""
    event = ended_event_factory(-timedelta(days=7))
    series_pass, held = _held_pass(holder, event, HeldSeriesPass.HeldSeriesPassStatus.ACTIVE)
    ticket = make_ticket(holder, event, held_pass=held)
    SeriesPass.objects.filter(pk=series_pass.pk).update(quantity_sold=2)
    TicketTier.objects.filter(pk=ticket.tier_id).update(quantity_sold=2)
    args, kwargs = queue(holder)
    assert "force_full_delete" not in kwargs

    with patch(_NEW_FUNCTION) as release:
        delete_user_account(*args, **kwargs)

    release.assert_not_called()
    assert RevelUser.objects.filter(pk=holder.pk, erased_at__isnull=False).exists()  # erased in place, kept
    assert _sold(SeriesPass, series_pass.pk) == 2
    assert _sold(TicketTier, ticket.tier_id) == 2
