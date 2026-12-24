"""A ticket or pass file that is made while its row is removed does not stay in storage."""

import pathlib
import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.files.base import ContentFile

from accounts.models import RevelUser
from events.models import Event, HeldSeriesPass, SeriesPass, Ticket, TicketTier
from events.service import series_pass_file_service, ticket_file_service
from events.tests.test_account_erasure.conftest import make_ticket

pytestmark = pytest.mark.django_db


def _cache_earlier_files(row: Ticket | HeldSeriesPass) -> None:
    """Give the loaded row a PDF and a wallet file that an earlier request made for other content."""
    row.pdf_file.save("old.pdf", ContentFile(b"%PDF old"), save=False)
    row.pkpass_file.save("old.pkpass", ContentFile(b"PK old"), save=False)
    row.file_content_hash = "stale"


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


def test_the_earlier_files_of_a_removed_ticket_go_too(
    holder: RevelUser, ended_event_factory: t.Callable[[timedelta], Event], media_root: pathlib.Path
) -> None:
    pk = make_ticket(holder, ended_event_factory(-timedelta(days=3))).pk
    ticket = Ticket.objects.full().get(pk=pk)
    _cache_earlier_files(ticket)
    assert len(_files(media_root)) == 2
    Ticket.objects.filter(pk=pk).delete()

    ticket_file_service._persist_and_update(ticket, pdf_bytes=b"%PDF")

    assert _files(media_root) == []


def _held_pass(holder: RevelUser, event: Event) -> HeldSeriesPass:
    assert event.event_series is not None
    series_pass = SeriesPass.objects.create(
        event_series=event.event_series,
        name="Season",
        price=Decimal("0"),
        pro_rata_discount=Decimal("0"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    return HeldSeriesPass.objects.create(series_pass=series_pass, user=holder, status="active", price_paid=0)


@pytest.mark.parametrize("removed", [True, False])
def test_a_pass_file_stays_only_while_the_pass_exists(
    holder: RevelUser, ended_event_factory: t.Callable[[timedelta], Event], media_root: pathlib.Path, removed: bool
) -> None:
    held = _held_pass(holder, ended_event_factory(-timedelta(days=3)))
    if removed:
        HeldSeriesPass.objects.filter(pk=held.pk).delete()

    series_pass_file_service._persist_and_update(held, pdf_bytes=b"%PDF", pkpass_bytes=b"PK")

    assert len(_files(media_root)) == (0 if removed else 2)
    assert bool(held.pdf_file) is bool(held.pkpass_file) is not removed


def test_the_earlier_files_of_a_removed_pass_go_too(
    holder: RevelUser, ended_event_factory: t.Callable[[timedelta], Event], media_root: pathlib.Path
) -> None:
    held = _held_pass(holder, ended_event_factory(-timedelta(days=3)))
    _cache_earlier_files(held)
    assert len(_files(media_root)) == 2
    HeldSeriesPass.objects.filter(pk=held.pk).delete()

    series_pass_file_service._persist_and_update(held, pdf_bytes=b"%PDF")

    assert _files(media_root) == []
