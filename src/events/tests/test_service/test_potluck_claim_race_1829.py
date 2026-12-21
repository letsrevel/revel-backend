"""Two concurrent claims of one potluck item: exactly one wins, the other is refused (#1829)."""

import threading
import typing as t
from unittest.mock import patch

import pytest
from django.db import connection, transaction

from accounts.models import RevelUser
from events.exceptions import PotluckItemAlreadyClaimedError
from events.models import Event, PotluckItem
from events.service import potluck_service


@pytest.mark.django_db(transaction=True)
def test_a_concurrent_claim_waits_for_the_row_lock_then_loses(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    """Deterministic lock check. It needs two connections and committed data: ``transaction=True``.

    In the default test transaction both sides would share one connection and the lock would never be
    contended. The main thread locks the row and assigns user A, uncommitted. A second thread then claims
    for user B with a stale copy. It must still be blocked after a short wait, because it waits for the row
    lock. After the main thread commits, the thread reads A as the holder and is refused. Without
    ``select_for_update`` the thread would not block and would win with B.
    """
    user_a, user_b = revel_user_factory(), revel_user_factory()
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food")
    stale = PotluckItem.objects.get(pk=item.pk)
    outcome: list[str] = []

    def claim_as_b() -> None:
        try:
            potluck_service.claim_potluck_item(stale, user_b)
            outcome.append("won")
        except PotluckItemAlreadyClaimedError:
            outcome.append("refused")
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            outcome.append(f"error: {exc!r}")
        finally:
            connection.close()

    thread = threading.Thread(target=claim_as_b)
    with patch("notifications.signals.potluck.get_eligible_users_for_event_notification", return_value=[]):
        with transaction.atomic():
            locked = PotluckItem.objects.select_for_update().get(pk=item.pk)
            locked.assignee = user_a
            locked.save(update_fields=["assignee"])
            thread.start()
            thread.join(timeout=0.5)
            assert thread.is_alive(), f"the second claim did not wait for the row lock: {outcome}"
        thread.join(timeout=20)

    assert not thread.is_alive()
    assert outcome == ["refused"]
    assert PotluckItem.objects.get(pk=item.pk).assignee_id == user_a.id


@pytest.mark.django_db
def test_claiming_an_item_held_by_another_user_raises_and_keeps_the_holder(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    holder, other = revel_user_factory(), revel_user_factory()
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food", assignee=holder)
    with pytest.raises(PotluckItemAlreadyClaimedError):
        potluck_service.claim_potluck_item(item, other)
    assert PotluckItem.objects.get(pk=item.pk).assignee_id == holder.id


@pytest.mark.django_db
def test_a_stale_copy_does_not_hide_the_holder(event: Event, revel_user_factory: t.Callable[..., RevelUser]) -> None:
    """The check reads the locked row, not the caller's possibly stale instance."""
    holder, other = revel_user_factory(), revel_user_factory()
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food")
    stale = PotluckItem.objects.get(pk=item.pk)
    PotluckItem.objects.filter(pk=item.pk).update(assignee=holder)
    with pytest.raises(PotluckItemAlreadyClaimedError):
        potluck_service.claim_potluck_item(stale, other)


@pytest.mark.django_db
def test_unclaim_rechecks_the_holder_under_the_lock(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    from django.http import Http404

    holder, other = revel_user_factory(), revel_user_factory()
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food", assignee=holder)
    stale = PotluckItem.objects.get(pk=item.pk)
    PotluckItem.objects.filter(pk=item.pk).update(assignee=other)  # the holder changed after the caller loaded it
    with pytest.raises(Http404):
        potluck_service.unclaim_potluck_item(stale, holder)
    assert PotluckItem.objects.get(pk=item.pk).assignee_id == other.id


@pytest.mark.django_db
def test_claiming_an_item_deleted_after_the_lookup_is_a_404_not_a_500(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    """The caller holds an instance whose row is gone by the time the lock is taken."""
    from django.http import Http404

    user = revel_user_factory()
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food")
    PotluckItem.objects.filter(pk=item.pk).delete()
    with pytest.raises(Http404):
        potluck_service.claim_potluck_item(item, user)
