"""The persons of a guest cart wait outside the confirmation link (#2072)."""

import typing as t
from contextlib import AbstractContextManager
from unittest import mock
from uuid import uuid4

import pytest
from django.core.cache import cache
from ninja.errors import HttpError

from events import schema
from events.schema.day_member import DayMemberInput
from events.service import day_member_guest_store

pytestmark = pytest.mark.django_db

Capture = t.Callable[..., AbstractContextManager[list[t.Any]]]


def _item(name: str | None = None) -> schema.TicketPurchaseItem:
    if name is None:
        return schema.TicketPurchaseItem(guest_name="Me Myself")
    email = f"{name.split()[0].lower()}@example.org"
    return schema.TicketPurchaseItem(day_member=DayMemberInput(full_name=name, email=email))


class _Group(t.NamedTuple):
    tier: t.Any
    items: list[schema.TicketPurchaseItem]


def _payload(group: _Group) -> schema.GuestCheckoutGroupPayload:
    return schema.GuestCheckoutGroupPayload(
        tier_id=group.tier.id,
        tickets=[schema.GuestTicketItemPayload(guest_name=item.guest_name or "") for item in group.items],
        persons=day_member_guest_store.positions(t.cast(t.Any, group)),
    )


def _cart() -> list[_Group]:
    tiers = [mock.Mock(id=uuid4()), mock.Mock(id=uuid4())]
    return [
        _Group(tiers[0], [_item(), _item("Ada One")]),
        _Group(tiers[1], [_item("Bea Two"), _item("Cid Three")]),
    ]


def test_persons_come_back_by_tier_and_position() -> None:
    cart = _cart()

    key = day_member_guest_store.store(t.cast(t.Any, cart))
    items = day_member_guest_store.load(key, [_payload(group) for group in cart])

    for group in cart:
        assert items[group.tier.id] == group.items


def test_cart_without_persons_stores_nothing() -> None:
    cart = [_Group(mock.Mock(id=uuid4()), [_item()])]

    with mock.patch.object(cache, "set") as cache_set:
        assert day_member_guest_store.store(t.cast(t.Any, cart)) is None

    cache_set.assert_not_called()
    assert "persons" not in _payload(cart[0]).model_dump()


def test_persons_live_as_long_as_the_token_under_a_random_key() -> None:
    cart = t.cast(t.Any, _cart())

    with mock.patch.object(cache, "set", wraps=cache.set) as cache_set:
        first = day_member_guest_store.store(cart)
        second = day_member_guest_store.store(cart)

    assert first and second and first != second and len(first) >= 32
    assert day_member_guest_store.GUEST_TOKEN_LIFETIME.total_seconds() == 3600
    assert [call.kwargs["timeout"] for call in cache_set.call_args_list] == [3600, 3600]


def test_discarded_persons_refuse() -> None:
    cart = _cart()
    key = day_member_guest_store.store(t.cast(t.Any, cart))

    day_member_guest_store.discard(key)

    with pytest.raises(HttpError) as refused:
        day_member_guest_store.load(key, [_payload(group) for group in cart])
    assert refused.value.status_code == 400
    assert "start the purchase again" in str(refused.value)


@pytest.mark.parametrize("change", ["no_key", "one_marker_less", "one_marker_more", "no_markers"])
def test_persons_that_do_not_fit_the_cart_refuse(change: str) -> None:
    cart = _cart()
    key: str | None = day_member_guest_store.store(t.cast(t.Any, cart))
    groups = [_payload(group) for group in cart]
    if change == "no_key":
        key = None
    elif change == "one_marker_less":
        groups[1].persons = [0]
    elif change == "one_marker_more":
        groups[0].persons = [0, 1]
    else:
        for group in groups:
            group.persons = []

    with pytest.raises(HttpError):
        day_member_guest_store.load(key, groups)
