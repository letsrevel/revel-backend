"""Two concurrent claims of one potluck item: exactly one wins, the other is refused (#1829)."""

import threading
import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, transaction

from accounts.models import RevelUser
from events.exceptions import PotluckClaimNotEntitledError, PotluckItemAlreadyClaimedError
from events.models import Event, EventRSVP, PotluckItem
from events.service import potluck_service
from notifications.enums import NotificationType


def _yes(event: Event, user: RevelUser) -> EventRSVP:
    """A YES RSVP: the claimer is entitled, as the permission demands before the service runs."""
    return EventRSVP.objects.create(event=event, user=user, status=EventRSVP.RsvpStatus.YES)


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
    _yes(event, user_b)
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
    _yes(event, other)
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food", assignee=holder)
    with pytest.raises(PotluckItemAlreadyClaimedError):
        potluck_service.claim_potluck_item(item, other)
    assert PotluckItem.objects.get(pk=item.pk).assignee_id == holder.id


@pytest.mark.django_db
def test_a_stale_copy_does_not_hide_the_holder(event: Event, revel_user_factory: t.Callable[..., RevelUser]) -> None:
    """The check reads the locked row, not the caller's possibly stale instance."""
    holder, other = revel_user_factory(), revel_user_factory()
    _yes(event, other)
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
    _yes(event, user)
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food")
    PotluckItem.objects.filter(pk=item.pk).delete()
    with pytest.raises(Http404):
        potluck_service.claim_potluck_item(item, user)


# --- the entitlement re-check under lock ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_a_claim_after_a_committed_rsvp_no_is_refused(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    """``transaction=True``: the RSVP change must be committed, as another request's would be, before the claim."""
    user = revel_user_factory()
    rsvp = _yes(event, user)
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food")
    stale_rsvp = EventRSVP.objects.get(pk=rsvp.pk)
    stale_rsvp.status = EventRSVP.RsvpStatus.NO
    stale_rsvp.save()

    with pytest.raises(PotluckClaimNotEntitledError):
        potluck_service.claim_potluck_item(item, user)
    assert PotluckItem.objects.get(pk=item.pk).assignee_id is None


@pytest.mark.django_db(transaction=True)
def test_the_claim_route_answers_403_with_the_entitlement_message_after_a_committed_rsvp_no(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    """``transaction=True`` for the committed RSVP change. The permission check is stubbed to pass, as it
    would have passed just before the change, so the service re-check is what answers."""
    from django.test.client import Client
    from django.urls import reverse
    from ninja_jwt.tokens import RefreshToken

    user = revel_user_factory()
    rsvp = _yes(event, user)
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food")
    rsvp.status = EventRSVP.RsvpStatus.NO
    rsvp.save()
    client = Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]

    url = reverse("api:claim_potluck_item_as_attendee", kwargs={"event_id": event.id, "item_id": item.id})
    with patch("events.controllers.permissions.user_may_hold_potluck_claims", return_value=True):
        response = client.post(url, content_type="application/json")

    assert response.status_code == 403, response.content
    assert response.json() == {
        "detail": "You need an attending ticket or a YES RSVP for this event to claim potluck items."
    }
    assert PotluckItem.objects.get(pk=item.pk).assignee_id is None


@pytest.mark.django_db(transaction=True)
def test_create_with_assignee_after_a_committed_rsvp_no_is_refused(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    """``transaction=True``: the RSVP change is committed before the create-and-claim."""
    user = revel_user_factory()
    rsvp = _yes(event, user)
    rsvp.status = EventRSVP.RsvpStatus.NO
    rsvp.save()

    with pytest.raises(PotluckClaimNotEntitledError):
        potluck_service.create_potluck_item(event, user, assignee=user, name="Salad", item_type="food")
    assert not PotluckItem.objects.filter(event=event).exists()


@pytest.mark.django_db(transaction=True)
def test_an_rsvp_no_waits_for_an_open_claim_and_then_releases_it(
    event: Event, revel_user_factory: t.Callable[..., RevelUser]
) -> None:
    """Needs two real connections and commits: ``transaction=True`` (``on_commit`` callbacks run for real too).

    Thread 1 claims inside a transaction and keeps it open. The claim holds the user's RSVP row ``FOR SHARE``,
    so thread 2 (RSVP YES to NO) must still be blocked after a short wait. After thread 1 commits, the RSVP save
    completes and its signal releases the claim: the item is free and exactly one UNCLAIMED notice is sent.
    Without the re-check and its locks, the RSVP save is not blocked and the item stays with the former attendee.
    """
    user = revel_user_factory()
    rsvp = _yes(event, user)
    item = PotluckItem.objects.create(event=event, name="Salad", item_type="food")
    claimed, may_commit = threading.Event(), threading.Event()
    errors: list[str] = []

    def claimer() -> None:
        try:
            with transaction.atomic():
                potluck_service.claim_potluck_item(item, user)
                claimed.set()
                assert may_commit.wait(timeout=20)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(f"claimer: {exc!r}")
            claimed.set()
        finally:
            connection.close()

    def rsvp_no() -> None:
        try:
            rsvp.status = EventRSVP.RsvpStatus.NO
            rsvp.save()
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(f"rsvp: {exc!r}")
        finally:
            connection.close()

    with (
        patch("notifications.signals.potluck.notification_requested.send") as send,
        patch("notifications.signals.potluck.get_eligible_users_for_event_notification", return_value=[MagicMock()]),
        patch("notifications.signals.potluck._build_potluck_context", return_value={}),
    ):
        first, second = threading.Thread(target=claimer), threading.Thread(target=rsvp_no)
        first.start()
        assert claimed.wait(timeout=20)
        second.start()
        second.join(timeout=0.5)
        blocked = second.is_alive()
        may_commit.set()
        first.join(timeout=20)
        second.join(timeout=20)

    assert errors == []
    assert blocked, "the RSVP change did not wait for the open claim"
    assert PotluckItem.objects.get(pk=item.pk).assignee_id is None
    types = [call.kwargs["notification_type"] for call in send.call_args_list]
    assert types.count(NotificationType.POTLUCK_ITEM_UNCLAIMED) == 1
