"""A ticket or pass file that is made while its row is removed does not stay in storage."""

import pathlib
import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest

from accounts.models import RevelUser
from events.models import Event, HeldSeriesPass, SeriesPass, Ticket, TicketTier
from events.service import series_pass_file_service, ticket_file_service
from events.tests.test_account_erasure.conftest import make_ticket

pytestmark = pytest.mark.django_db


def _files(root: pathlib.Path) -> list[pathlib.Path]:
    return [path for path in root.rglob("*") if path.is_file()]


@pytest.mark.parametrize("removed", [True, False])
def test_a_ticket_file_stays_only_while_the_ticket_exists(
    holder: RevelUser, ended_event_factory: t.Callable[[timedelta], Event], media_root: pathlib.Path, removed: bool
) -> None:
    pk = make_ticket(holder, ended_event_factory(-timedelta(days=3))).pk
    ticket = Ticket.objects.full().get(pk=pk)
    if removed:
        Ticket.objects.filter(pk=pk).delete()

    ticket_file_service._persist_and_update(ticket, pdf_bytes=b"%PDF", pkpass_bytes=b"PK")

    assert len(_files(media_root)) == (0 if removed else 2)
    assert bool(ticket.pdf_file) is bool(ticket.pkpass_file) is not removed


@pytest.mark.parametrize("removed", [True, False])
def test_a_pass_file_stays_only_while_the_pass_exists(
    holder: RevelUser, ended_event_factory: t.Callable[[timedelta], Event], media_root: pathlib.Path, removed: bool
) -> None:
    event = ended_event_factory(-timedelta(days=3))
    assert event.event_series is not None
    series_pass = SeriesPass.objects.create(
        event_series=event.event_series,
        name="Season",
        price=Decimal("0"),
        pro_rata_discount=Decimal("0"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    held = HeldSeriesPass.objects.create(series_pass=series_pass, user=holder, status="active", price_paid=0)
    if removed:
        HeldSeriesPass.objects.filter(pk=held.pk).delete()

    series_pass_file_service._persist_and_update(held, pdf_bytes=b"%PDF", pkpass_bytes=b"PK")

    assert len(_files(media_root)) == (0 if removed else 2)
    assert bool(held.pdf_file) is bool(held.pkpass_file) is not removed
