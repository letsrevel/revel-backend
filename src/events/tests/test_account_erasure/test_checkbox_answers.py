"""The checkbox answers behind kept tickets and passes survive the erasure; the others go (#2071, #1476)."""

import io
import json
import typing as t
import zipfile
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from accounts.service.gdpr import generate_user_data_export
from accounts.tasks import delete_user_account
from events.models import CheckboxAcceptance, Event, EventRSVP, HeldSeriesPass, SeriesPass, Ticket, TicketTier
from events.tests.test_account_erasure.conftest import make_ticket

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]


def _answers(user: RevelUser, **kwargs: t.Any) -> CheckboxAcceptance:
    return CheckboxAcceptance.objects.create(
        user=user,
        answers=[{"text": "I am over 18", "required": True, "accepted": True}],
        answered_at=timezone.now(),
        **kwargs,
    )


def test_only_the_answers_behind_kept_holdings_stay(
    holder: RevelUser, event: Event, ended_event_factory: Factory
) -> None:
    upcoming = ended_event_factory(-timedelta(days=7))
    of_kept_ticket = _answers(holder, event=upcoming)
    kept = make_ticket(holder, upcoming, checkbox_acceptance=of_kept_ticket)

    assert event.event_series is not None
    series_pass = SeriesPass.objects.create(
        event_series=event.event_series,
        name="Season",
        price=Decimal("0"),
        pro_rata_discount=Decimal("0"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    held = HeldSeriesPass.objects.create(
        series_pass=series_pass, user=holder, status=HeldSeriesPass.HeldSeriesPassStatus.ACTIVE, price_paid=0
    )
    of_kept_pass = _answers(holder, held_pass=held)

    old = ended_event_factory(timedelta(days=150))
    of_old_ticket = _answers(holder, event=old)
    make_ticket(holder, old, checkbox_acceptance=of_old_ticket)
    rsvp = EventRSVP.objects.create(event=event, user=holder, status=EventRSVP.RsvpStatus.YES)
    _answers(holder, event=event, rsvp=rsvp)
    _answers(holder, event=upcoming)  # no ticket and no pass points at it

    delete_user_account(str(holder.pk))

    assert set(CheckboxAcceptance.objects.values_list("pk", flat=True)) == {of_kept_ticket.pk, of_kept_pass.pk}
    assert Ticket.objects.get(pk=kept.pk).checkbox_acceptance_id == of_kept_ticket.pk


def test_the_data_export_has_text_tick_and_time(holder: RevelUser, event: Event, media_root: t.Any) -> None:
    acceptance = _answers(holder, event=event)

    export = generate_user_data_export(holder)

    with export.file.open("rb") as file, zipfile.ZipFile(io.BytesIO(file.read())) as archive:
        data = json.loads(archive.read("revel_user_data.json"))
    [row] = data["checkbox_acceptances"]
    assert row["answers"] == acceptance.answers
    assert row["answered_at"] == acceptance.answered_at.isoformat()
    assert row["event"] == str(event.pk)
    assert "user" not in row
