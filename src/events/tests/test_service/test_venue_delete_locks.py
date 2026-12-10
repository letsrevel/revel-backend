"""Lock behaviour of the venue and sector deletes, and of the seat overrides (#1762).

The tests use threads with their own connections, so ``transaction=True``: the main thread must hold real row
locks and the helper must see only committed data.
"""

import threading
import typing as t
from unittest.mock import patch

import pytest
from django.db import OperationalError, connection, transaction
from django.db.models import Model
from django.db.models.signals import post_delete
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier, Venue, VenueSeat, VenueSector
from events.schema import VenueSeatInputSchema, VenueSectorCreateSchema
from events.service import venue_service
from events.service.seating import overrides as overrides_service

pytestmark = pytest.mark.django_db(transaction=True)

REFUSE = "events.service.venue_service._refuse_if_seats_in_use"


def _in_thread(fn: t.Callable[[], t.Any]) -> t.Any:
    """Run ``fn`` in a thread with its own connection, and return its result (or re-raise its error)."""
    box: list[t.Any] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            box.append(fn())
        except BaseException as exc:  # noqa: BLE001 - re-raised in the main thread
            errors.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive(), "helper thread hung"
    if errors:
        raise errors[0]
    return box[0] if box else None


def _lock_blocked(model: type[Model], pk: t.Any) -> bool:
    """Try ``FOR NO KEY UPDATE`` on one row from another connection. True if it waited past the timeout."""

    def attempt() -> bool:
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '200ms'")
                list(model._base_manager.select_for_update(no_key=True).filter(pk=pk))
        except OperationalError:
            return True
        return False

    return t.cast(bool, _in_thread(attempt))


@pytest.fixture
def venue(organization: Organization) -> Venue:
    return Venue.objects.create(organization=organization, name="Hall")


@pytest.fixture
def sector(venue: Venue) -> VenueSector:
    return VenueSector.objects.create(venue=venue, name="Stalls")


@pytest.fixture
def seat(sector: VenueSector) -> VenueSeat:
    return VenueSeat.objects.create(sector=sector, label="A1")


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return TicketTier.objects.create(event=event, name="General", price=10)


@pytest.fixture
def late_link_on_seat_delete() -> t.Iterator[t.Callable[[t.Callable[[], t.Any]], None]]:
    """Run a callback once, in a thread, when the first seat is deleted (after the cascade read, before the row)."""
    fired: list[bool] = []

    def receiver(sender: type[Model], **kwargs: t.Any) -> None:
        if not fired:
            fired.append(True)
            _in_thread(callbacks[0])

    callbacks: list[t.Callable[[], t.Any]] = []

    def install(callback: t.Callable[[], t.Any]) -> None:
        callbacks.append(callback)
        post_delete.connect(receiver, sender=VenueSeat, weak=False, dispatch_uid="late-link-test")

    try:
        yield install
    finally:
        post_delete.disconnect(sender=VenueSeat, dispatch_uid="late-link-test")
    assert fired, "the post_delete receiver never ran: the late link did not happen"


def test_delete_sector_with_late_tier_link_is_409(
    sector: VenueSector, seat: VenueSeat, tier: TicketTier, late_link_on_seat_delete: t.Callable[..., None]
) -> None:
    """A tier linked to the sector after the cascade read gives 409, not an IntegrityError at commit."""
    late_link_on_seat_delete(lambda: TicketTier.objects.filter(pk=tier.pk).update(sector=sector))
    sector_pk = sector.pk  # Django clears the instance pk when the delete runs, even if it rolls back

    with pytest.raises(HttpError) as exc_info, transaction.atomic():
        venue_service.delete_sector(sector)

    assert exc_info.value.status_code == 409
    assert VenueSector.objects.filter(pk=sector_pk).exists()
    assert VenueSeat.objects.filter(pk=seat.pk).exists()


def test_delete_venue_with_late_tier_link_is_409(
    venue: Venue, seat: VenueSeat, tier: TicketTier, late_link_on_seat_delete: t.Callable[..., None]
) -> None:
    """A tier linked to the venue after the cascade read gives 409."""
    late_link_on_seat_delete(lambda: TicketTier.objects.filter(pk=tier.pk).update(venue=venue))
    venue_pk = venue.pk  # Django clears the instance pk when the delete runs, even if it rolls back

    with pytest.raises(HttpError) as exc_info, transaction.atomic():
        venue_service.delete_venue(venue)

    assert exc_info.value.status_code == 409
    assert Venue.objects.filter(pk=venue_pk).exists()
    assert VenueSeat.objects.filter(pk=seat.pk).exists()


def _probe_before_refuse(probes: dict[str, tuple[type[Model], t.Any]]) -> tuple[dict[str, bool], t.Any]:
    """A wrapper for ``_refuse_if_seats_in_use`` that records which of the rows another connection cannot lock."""
    blocked: dict[str, bool] = {}
    real = venue_service._refuse_if_seats_in_use

    def wrapper(*args: t.Any, **kwargs: t.Any) -> None:
        for name, (model, pk) in probes.items():
            blocked[name] = _lock_blocked(model, pk)
        real(*args, **kwargs)

    return blocked, wrapper


def test_delete_sector_holds_pre_locks(sector: VenueSector, seat: VenueSeat, tier: TicketTier) -> None:
    """Before the seat check, the linked tier and the sector row are locked."""
    TicketTier.objects.filter(pk=tier.pk).update(sector=sector)
    blocked, wrapper = _probe_before_refuse({"tier": (TicketTier, tier.pk), "sector": (VenueSector, sector.pk)})

    with patch(REFUSE, wrapper):
        venue_service.delete_sector(sector)

    assert blocked == {"tier": True, "sector": True}
    assert not VenueSector.objects.filter(pk=sector.pk).exists()


def test_delete_venue_holds_pre_locks(
    venue: Venue, sector: VenueSector, seat: VenueSeat, tier: TicketTier, event: Event
) -> None:
    """Before the seat check, the linked tier, the event at the venue and the venue sectors are locked."""
    TicketTier.objects.filter(pk=tier.pk).update(venue=venue)
    Event.objects.filter(pk=event.pk).update(venue=venue)
    blocked, wrapper = _probe_before_refuse(
        {"tier": (TicketTier, tier.pk), "event": (Event, event.pk), "sector": (VenueSector, sector.pk)}
    )

    with patch(REFUSE, wrapper):
        venue_service.delete_venue(venue)

    assert blocked == {"tier": True, "event": True, "sector": True}
    assert not Venue.objects.filter(pk=venue.pk).exists()


def test_seat_creation_waits_for_a_sector_delete(sector: VenueSector, seat: VenueSeat) -> None:
    """While a sector delete checks its seats, a new seat in that sector waits: it cannot escape the check."""
    created: list[bool] = []
    real = venue_service._refuse_if_seats_in_use

    def add_seat() -> bool:
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '200ms'")
                venue_service.bulk_create_seats(sector, [VenueSeatInputSchema(label="B1", number=None, position=None)])
        except OperationalError:
            return False
        return True

    def wrapper(*args: t.Any, **kwargs: t.Any) -> None:
        created.append(t.cast(bool, _in_thread(add_seat)))
        real(*args, **kwargs)

    with patch(REFUSE, wrapper):
        venue_service.delete_sector(sector)

    assert created == [False]
    assert not VenueSeat.objects.filter(label="B1").exists()


def test_venue_delete_sees_a_sector_created_during_its_seat_check(
    venue: Venue,
    sector: VenueSector,
    seat: VenueSeat,
    tier: TicketTier,
    event: Event,
    organization_owner_user: RevelUser,
) -> None:
    """A sector with a ticketed seat, created while the delete checks the old seats, still blocks the delete."""
    calls: list[int] = []
    real = venue_service._refuse_if_seats_in_use

    def add_sector_with_ticket() -> None:
        new = venue_service.create_sector(
            venue,
            VenueSectorCreateSchema(
                name="Balcony", seats=[VenueSeatInputSchema(label="B1", number=None, position=None)]
            ),
        )
        Ticket.objects.create(
            guest_name="Guest",
            event=event,
            user=organization_owner_user,
            tier=tier,
            seat=new.seats.get(),
            sector=new,
            venue=venue,
            status=Ticket.TicketStatus.ACTIVE,
        )

    def wrapper(*args: t.Any, **kwargs: t.Any) -> None:
        real(*args, **kwargs)
        if not calls:  # after the first check has read the seats
            _in_thread(add_sector_with_ticket)
        calls.append(1)

    venue_pk = venue.pk
    with patch(REFUSE, wrapper), pytest.raises(HttpError) as exc_info:
        venue_service.delete_venue(venue)

    assert exc_info.value.status_code == 400
    assert Venue.objects.filter(pk=venue_pk).exists()
    assert Ticket.objects.filter(seat__label="B1", seat__isnull=False).exists()


def test_sector_creation_waits_for_a_venue_delete(venue: Venue, sector: VenueSector, seat: VenueSeat) -> None:
    """Once the venue delete holds the venue row (before its second seat check), a new sector waits."""
    created: list[bool] = []
    calls: list[int] = []
    real = venue_service._refuse_if_seats_in_use

    def add_sector() -> bool:
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '200ms'")
                venue_service.create_sector(venue, VenueSectorCreateSchema(name="Balcony"))
        except OperationalError:
            return False
        return True

    def wrapper(*args: t.Any, **kwargs: t.Any) -> None:
        calls.append(1)
        if len(calls) == 2:
            created.append(t.cast(bool, _in_thread(add_sector)))
        real(*args, **kwargs)

    with patch(REFUSE, wrapper):
        venue_service.delete_venue(venue)

    assert created == [False]
    assert not VenueSector.objects.filter(name="Balcony").exists()


def test_apply_overrides_locks_seats_not_sectors(
    event: Event, venue: Venue, sector: VenueSector, seat: VenueSeat
) -> None:
    """The override lock covers the seat row only. The sector row stays free for other writers."""
    Event.objects.filter(pk=event.pk).update(venue=venue)
    event.refresh_from_db()

    with transaction.atomic():
        resp = overrides_service.apply_overrides(event, [(seat.id, "held", "house")], [])
        sector_blocked = _lock_blocked(VenueSector, sector.pk)
        seat_blocked = _lock_blocked(VenueSeat, seat.pk)

    assert resp.applied == 1
    assert sector_blocked is False
    assert seat_blocked is True
