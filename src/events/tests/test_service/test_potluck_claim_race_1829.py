"""Two concurrent claims of one potluck item: exactly one wins, the other is refused (#1829)."""

import threading
import typing as t
from unittest.mock import patch

import pytest
from django.db import connection

from accounts.models import RevelUser
from events.exceptions import PotluckItemAlreadyClaimedError
from events.models import Event, PotluckItem
from events.service import potluck_service


@pytest.mark.django_db(transaction=True)
def test_concurrent_claims_have_exactly_one_winner(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    """Two connections race on one row, so the test needs committed data: ``transaction=True``.

    In the default test transaction both threads would share one connection (or see none of each other's
    writes), and the row lock under test would never be contended. Each thread loads its own stale copy of
    the item (assignee ``None``) before a barrier, then claims. Without the row lock and the re-read under it,
    both claims pass the in-memory check and the last writer silently wins.
    """
    first, second = revel_user_factory(), revel_user_factory()
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food")
    barrier = threading.Barrier(2, timeout=20)
    outcomes: dict[str, str] = {}

    def claim(label: str, user: RevelUser) -> None:
        try:
            stale = PotluckItem.objects.get(pk=item.pk)
            barrier.wait()
            potluck_service.claim_potluck_item(stale, user)
            outcomes[label] = "won"
        except PotluckItemAlreadyClaimedError:
            outcomes[label] = "refused"
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            outcomes[label] = f"error: {exc!r}"
        finally:
            connection.close()

    with patch("notifications.signals.potluck.get_eligible_users_for_event_notification", return_value=[]):
        threads = [
            threading.Thread(target=claim, args=("first", first)),
            threading.Thread(target=claim, args=("second", second)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    assert sorted(outcomes.values()) == ["refused", "won"], outcomes
    winner = first if outcomes["first"] == "won" else second
    assert PotluckItem.objects.get(pk=item.pk).assignee_id == winner.id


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
