"""Group ticket model helpers (#1770): ``is_group_companion``, ``user_facing()`` and ``with_group_members()``."""

import typing as t

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from events.models import Ticket, TicketTier

pytestmark = pytest.mark.django_db


@pytest.fixture
def make_group(
    ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
) -> t.Callable[[int], tuple[Ticket, list[Ticket]]]:
    """Build a group of ``size`` tickets: the lead's id is every member's ``group_id``."""

    def _make(size: int) -> tuple[Ticket, list[Ticket]]:
        tier = tier_factory()
        lead = ticket_factory(tier=tier, guest_name="Lead")
        Ticket.objects.filter(pk=lead.pk).update(group_id=lead.pk)
        lead.refresh_from_db()
        companions = [ticket_factory(tier=tier, guest_name=f"Guest {i}", group_id=lead.pk) for i in range(1, size)]
        return lead, companions

    return _make


def test_is_group_companion(
    make_group: t.Callable[[int], tuple[Ticket, list[Ticket]]], ticket_factory: t.Callable[..., Ticket]
) -> None:
    lead, companions = make_group(3)
    single = ticket_factory()

    assert [single.is_group_companion, lead.is_group_companion] == [False, False]
    assert [c.is_group_companion for c in companions] == [True, True]


def test_user_facing_keeps_singles_and_leads(
    make_group: t.Callable[[int], tuple[Ticket, list[Ticket]]], ticket_factory: t.Callable[..., Ticket]
) -> None:
    lead, companions = make_group(3)
    single = ticket_factory()

    ids = set(Ticket.objects.user_facing().values_list("pk", flat=True))

    assert ids == {lead.pk, single.pk}
    assert not ids & {c.pk for c in companions}
    assert Ticket.objects.count() == 4  # counting paths keep every row


def test_with_group_members_annotates_size_and_companions(
    make_group: t.Callable[[int], tuple[Ticket, list[Ticket]]], ticket_factory: t.Callable[..., Ticket]
) -> None:
    lead, companions = make_group(3)
    single = ticket_factory()

    rows = {tk.pk: tk for tk in Ticket.objects.with_group_members()}

    assert rows[lead.pk].group_size == 3  # type: ignore[attr-defined]
    assert rows[lead.pk].group_members == [  # type: ignore[attr-defined]
        {"id": str(c.pk), "guest_name": c.guest_name} for c in sorted(companions, key=lambda c: c.pk)
    ]
    assert rows[single.pk].group_size is None  # type: ignore[attr-defined]
    assert rows[single.pk].group_members == []  # type: ignore[attr-defined]


def test_with_group_members_is_one_query_for_a_list_of_groups(
    make_group: t.Callable[[int], tuple[Ticket, list[Ticket]]],
) -> None:
    make_group(3)
    make_group(2)

    with CaptureQueriesContext(connection) as queries:
        rows = list(Ticket.objects.user_facing().with_group_members())

    assert len(queries) == 1
    assert sorted(r.group_size for r in rows) == [2, 3]  # type: ignore[attr-defined]
    assert sorted(len(r.group_members) for r in rows) == [1, 2]  # type: ignore[attr-defined]
