"""The checkboxes of the events and tiers that a series pass covers (#2071)."""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from accounts.service.account_erasure import lock_account_for_checkout
from accounts.service.gdpr import _serialize_related_objects  # noqa: PLC2701
from accounts.tasks import delete_user_account
from conftest import RevelUserFactory
from events.models import (
    CheckboxAcceptance,
    Event,
    HeldSeriesPass,
    MembershipRecord,
    MembershipTier,
    Organization,
    Payment,
    SeriesPass,
    Ticket,
    TicketTier,
)
from events.schema.checkbox import CheckboxAnswerInput
from events.service import (
    pending_checkout,
    series_pass_event_checks,
    series_pass_service,
    ticket_service,
    ticket_tier_deletion_service,
)
from events.service.series_pass_purchase import SeriesPassPurchaseService
from events.tasks.payments import cleanup_expired_payments
from events.tasks.series_pass import materialize_series_pass_holders, reconcile_series_pass_tickets
from events.tests.test_series_pass.covered_events import cancel, cover
from events.utils.checkboxes import checkbox_id

pytestmark = pytest.mark.django_db

PM = TicketTier.PaymentMethod

RULES = "I accept the rules."
PHOTOS = "Send me the photos."
STUDENT = "I am a student."
CUP = "I bring my own cup."

# The columns that hold the box texts, as they appear in SQL.
TEXT_COLUMNS = ('"events_event"."checkboxes"', '"events_tickettier"."checkboxes"')


def _box(text: str, required: bool = True) -> dict[str, t.Any]:
    return {"text": text, "required": required}


def _tick(text: str, accepted: bool = True) -> CheckboxAnswerInput:
    return CheckboxAnswerInput(id=checkbox_id(text), accepted=accepted)


def _set_boxes(row: Event | TicketTier, *boxes: dict[str, t.Any]) -> None:
    type(row).objects.filter(pk=row.pk).update(checkboxes=list(boxes))


Covered = list[tuple[Event, TicketTier]]


@pytest.fixture
def organization(organization: Organization) -> Organization:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.stripe_account_id = "acct_test123"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.save()
    return organization


@pytest.fixture
def series_pass(series_pass: SeriesPass) -> SeriesPass:
    series_pass.visibility = SeriesPass.Visibility.PUBLIC
    series_pass.save(update_fields=["visibility"])
    return series_pass


@pytest.fixture
def buyer(revel_user_factory: RevelUserFactory) -> RevelUser:
    return revel_user_factory(username="buyer@example.com", email="buyer@example.com")


@pytest.fixture
def covered(series_pass: SeriesPass) -> Covered:
    """Three events. RULES is on two events (required once), PHOTOS is optional; two tiers have a box.

    The third event and its tier have no box.
    """
    rows = [cover(series_pass, f"box-{i}", days=i + 1) for i in range(3)]
    _set_boxes(rows[0][0], _box(RULES, False), _box(PHOTOS, False))
    _set_boxes(rows[0][1], _box(STUDENT))
    _set_boxes(rows[1][0], _box(RULES))
    _set_boxes(rows[1][1], _box(CUP))
    return rows


def _grant_day_membership(covered: Covered, organization: Organization) -> None:
    day = MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)
    TicketTier.objects.filter(pk__in=[tier.pk for _, tier in covered]).update(
        grants_membership_tier=day, max_tickets_per_user=1
    )


ANSWERS = [_tick(RULES), _tick(STUDENT), _tick(CUP), _tick(PHOTOS, False)]


def _pay_by(series_pass: SeriesPass, method: str) -> SeriesPass:
    SeriesPass.objects.filter(pk=series_pass.pk).update(payment_method=method)
    return SeriesPass.objects.get(pk=series_pass.pk)


def _purchase(
    series_pass: SeriesPass, user: RevelUser, answers: t.Sequence[CheckboxAnswerInput] = ANSWERS
) -> HeldSeriesPass:
    fresh = SeriesPass.objects.select_related("event_series__organization").get(pk=series_pass.pk)
    result = SeriesPassPurchaseService(fresh, user).purchase(checkbox_answers=answers)
    return result[0] if isinstance(result, tuple) else result


def _client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def _checkout(series_pass: SeriesPass, user: RevelUser, answers: t.Sequence[CheckboxAnswerInput]) -> t.Any:
    body = {"checkboxes": [{"id": str(a.id), "accepted": a.accepted} for a in answers]}
    url = reverse("api:checkout_series_pass", kwargs={"pass_id": series_pass.pk})
    return _client(user).post(url, data=body, content_type="application/json")


def _quote(series_pass: SeriesPass) -> dict[str, t.Any]:
    response = Client().get(reverse("api:get_series_pass_quote", kwargs={"pass_id": series_pass.pk}))
    assert response.status_code == 200, response.content
    return t.cast(dict[str, t.Any], response.json())


def _shown(text: str, required: bool) -> dict[str, t.Any]:
    return {"id": str(checkbox_id(text)), "text": text, "required": required}


def _assert_nothing_written(series_pass: SeriesPass) -> None:
    assert not HeldSeriesPass.objects.exists()
    assert not Ticket.objects.exists()
    assert not Payment.objects.exists()
    assert not CheckboxAcceptance.objects.exists()
    assert SeriesPass.objects.get(pk=series_pass.pk).quantity_sold == 0
    assert set(TicketTier.objects.values_list("quantity_sold", flat=True)) == {0}


# ---- quote ----


@pytest.mark.parametrize("required_on", [0, 1], ids=["first", "second"])
def test_quote_shows_each_text_once_in_event_order(series_pass: SeriesPass, covered: Covered, required_on: int) -> None:
    _set_boxes(covered[0][0], _box(RULES, required_on == 0), _box(PHOTOS, False))
    _set_boxes(covered[1][0], _box(RULES, required_on == 1))

    assert _quote(series_pass)["checkboxes"] == [
        _shown(RULES, True),  # one of the two events requires it
        _shown(PHOTOS, False),
        _shown(STUDENT, True),
        _shown(CUP, True),
    ]


@pytest.mark.parametrize("why", ["started", "cancelled"])
def test_quote_leaves_out_events_that_get_no_ticket(series_pass: SeriesPass, covered: Covered, why: str) -> None:
    gone = cover(series_pass, "gone", days=10)[0]
    _set_boxes(gone, _box("Only for the gone event."))
    if why == "started":
        Event.objects.filter(pk=gone.pk).update(start=timezone.now() - timedelta(days=1))
    else:
        cancel(gone)

    quote = _quote(series_pass)

    assert quote["purchasable"] is True
    assert [box["text"] for box in quote["checkboxes"]] == [RULES, PHOTOS, STUDENT, CUP]


def test_quote_shows_no_text_of_a_pass_that_is_not_on_sale(series_pass: SeriesPass, covered: Covered) -> None:
    """A draft covered event blocks the sale, so its texts stay private."""
    Event.objects.filter(pk=covered[0][0].pk).update(status=Event.EventStatus.DRAFT)

    with CaptureQueriesContext(connection) as queries:
        quote = _quote(series_pass)

    assert (quote["purchasable"], quote["checkboxes"]) == (False, [])
    assert not [q for q in queries.captured_queries if any(column in q["sql"] for column in TEXT_COLUMNS)]


# ---- refusals ----


@pytest.mark.parametrize("method", [PM.FREE, PM.OFFLINE, PM.ONLINE])
@pytest.mark.parametrize("missing", [RULES, CUP], ids=["event", "tier"])
def test_missing_required_box_refuses_every_payment_method(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, method: str, missing: str
) -> None:
    _pay_by(series_pass, method)

    response = _checkout(series_pass, buyer, [a for a in ANSWERS if a.id != checkbox_id(missing)])

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "checkbox_required"
    assert response.json()["checkbox_ids"] == [str(checkbox_id(missing))]
    _assert_nothing_written(series_pass)


@pytest.mark.parametrize(
    "extra,status,code",
    [("A text that no covered row has.", 409, "checkbox_changed"), (RULES, 400, "checkbox_duplicate")],
)
def test_unknown_and_duplicate_ids_are_refused(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, extra: str, status: int, code: str
) -> None:
    response = _checkout(series_pass, buyer, [*ANSWERS, _tick(extra)])

    assert response.status_code == status, response.content
    assert response.json()["code"] == code
    assert response.json()["checkbox_ids"] == [str(checkbox_id(extra))]
    _assert_nothing_written(series_pass)


@pytest.mark.parametrize("on", ["event", "tier"])
@pytest.mark.parametrize(
    "edit,status,code", [("text", 409, "checkbox_changed"), ("required", 400, "checkbox_required")]
)
def test_organizer_edit_between_the_first_read_and_the_lock(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, on: str, edit: str, status: int, code: str
) -> None:
    """The check reads under the locks, not the rows that the request loaded before."""
    for event, tier in covered:
        _set_boxes(event)
        _set_boxes(tier)
    row = covered[1][0 if on == "event" else 1]
    _set_boxes(row, _box(PHOTOS, False))
    new_box = _box("New text.", False) if edit == "text" else _box(PHOTOS)

    def edit_then_lock(user: RevelUser) -> None:
        _set_boxes(row, new_box)
        lock_account_for_checkout(user)

    with patch("events.service.series_pass_purchase.lock_account_for_checkout", side_effect=edit_then_lock) as lock:
        response = _checkout(series_pass, buyer, [_tick(PHOTOS)] if edit == "text" else [])

    lock.assert_called_once()
    assert response.status_code == status, response.content
    assert response.json()["code"] == code
    assert response.json()["checkbox_ids"] == [str(checkbox_id(PHOTOS))]
    _assert_nothing_written(series_pass)


# ---- what is stored ----


@pytest.mark.parametrize("method", [PM.FREE, PM.OFFLINE, PM.ONLINE])
def test_one_row_with_one_entry_per_event_and_tier(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, method: str
) -> None:
    _pay_by(series_pass, method)

    response = _checkout(series_pass, buyer, ANSWERS)

    assert response.status_code == 200, response.content
    held = HeldSeriesPass.objects.get()
    row = CheckboxAcceptance.objects.get()
    assert (row.user_id, row.held_pass_id, row.event_id, row.rsvp_id) == (buyer.pk, held.pk, None, None)
    (e1, t1), (e2, t2), (e3, _) = covered
    assert [(a["scope"], a["event_id"], a["tier_id"], a["text"], a["accepted"]) for a in row.answers] == [
        ("event", str(e1.pk), None, RULES, True),
        ("event", str(e1.pk), None, PHOTOS, False),
        ("tier", str(e1.pk), str(t1.pk), STUDENT, True),
        ("event", str(e2.pk), None, RULES, True),
        ("tier", str(e2.pk), str(t2.pk), CUP, True),
    ]
    links = dict(Ticket.objects.values_list("event_id", "checkbox_acceptance_id"))
    assert links == {e1.pk: row.pk, e2.pk: row.pk, e3.pk: None}


def test_optional_boxes_without_answers_pass_and_store_nothing(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser
) -> None:
    for event, tier in covered:
        _set_boxes(event, _box(PHOTOS, False))
        _set_boxes(tier)

    url = reverse("api:checkout_series_pass", kwargs={"pass_id": series_pass.pk})
    response = _client(buyer).post(url, content_type="application/json")

    assert response.status_code == 200, response.content
    assert not CheckboxAcceptance.objects.exists()
    assert set(Ticket.objects.values_list("checkbox_acceptance_id", flat=True)) == {None}


def test_day_membership_entry_copies_the_answers_of_its_event_only(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, organization: Organization
) -> None:
    _grant_day_membership(covered, organization)

    _purchase(series_pass, buyer)

    copied = {
        record.event_id: [entry["text"] for entry in record.accepted_checkboxes]
        for record in MembershipRecord.objects.filter(user=buyer)
    }
    assert copied == {
        covered[0][0].pk: [RULES, PHOTOS, STUDENT],
        covered[1][0].pk: [RULES, CUP],
        covered[2][0].pk: [],
    }


def test_tickets_issued_later_are_not_asked(series_pass: SeriesPass, covered: Covered, buyer: RevelUser) -> None:
    """Backfill at activation, extension and reconcile: the buyer is not there."""
    _pay_by(series_pass, PM.OFFLINE)
    held = _purchase(series_pass, buyer)
    row = CheckboxAcceptance.objects.get()
    stored = row.answers

    def later(slug: str, days: int) -> Event:
        event, tier = cover(series_pass, slug, days=days)
        _set_boxes(event, _box(RULES))
        _set_boxes(tier, _box(CUP))
        return event

    backfilled = later("backfilled", 10)
    series_pass_service.confirm_held_pass_payment(HeldSeriesPass.objects.select_related("series_pass").get(pk=held.pk))
    extended = later("extended", 11)
    materialize_series_pass_holders(str(series_pass.pk), [str(extended.pk)])
    reconciled = later("reconciled", 12)
    reconcile_series_pass_tickets()

    links = dict(Ticket.objects.values_list("event_id", "checkbox_acceptance_id"))
    assert [links[e.pk] for e in (backfilled, extended, reconciled)] == [None, None, None]
    assert [links[covered[0][0].pk], links[covered[1][0].pk]] == [row.pk, row.pk]
    row.refresh_from_db()
    assert row.answers == stored


def test_staff_ticket_view_shows_its_event_and_tier_only(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, organization_owner_user: RevelUser
) -> None:
    _purchase(series_pass, buyer)
    event = covered[1][0]
    ticket = Ticket.objects.get(event=event)

    url = reverse("api:get_ticket", kwargs={"event_id": event.pk, "ticket_id": ticket.pk})
    data = _client(organization_owner_user).get(url).json()

    assert data["has_checkbox_answers"] is True
    assert [(a["scope"], a["text"]) for a in data["checkbox_answers"]] == [("event", RULES), ("tier", CUP)]


# ---- queries ----


@pytest.mark.parametrize("method", [PM.FREE, PM.OFFLINE, PM.ONLINE])
def test_purchase_reads_the_texts_once(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, method: str
) -> None:
    """``EligibilityService`` (shared with ticket checkouts) loads whole rows, so it is left out here."""
    _pay_by(series_pass, method)
    _grant_day_membership(covered, series_pass.event_series.organization)

    with (
        patch.object(series_pass_event_checks, "check_event_eligibility", return_value=None),
        CaptureQueriesContext(connection) as queries,
    ):
        _purchase(series_pass, buyer)

    reads = [q["sql"] for q in queries.captured_queries if any(column in q["sql"] for column in TEXT_COLUMNS)]
    assert len(reads) == 1, reads


def test_box_queries_do_not_grow_with_the_events(series_pass: SeriesPass, revel_user_factory: RevelUserFactory) -> None:
    """Compared with the same pass without boxes: the same extra queries for 2 covered events and for 5.

    The purchase adds one insert and the three lookups of its full_clean (two FKs and the id).
    """
    covered = [cover(series_pass, f"n-{i}", days=i + 1) for i in range(2)]
    _purchase(series_pass, revel_user_factory(), [])  # fill the caches of the process

    def count(boxes: list[dict[str, t.Any]]) -> tuple[int, int]:
        for event, tier in covered:
            _set_boxes(event, *boxes)
            _set_boxes(tier, *boxes)
        with CaptureQueriesContext(connection) as quote:
            _quote(series_pass)
        user = revel_user_factory()
        with CaptureQueriesContext(connection) as purchase:
            _purchase(series_pass, user, [_tick(box["text"]) for box in boxes])
        return len(quote), len(purchase)

    extra: list[tuple[int, int]] = []
    for size in (2, 5):
        covered += [cover(series_pass, f"n-{i}", days=i + 1) for i in range(len(covered), size)]
        with_boxes, without_boxes = count([_box(RULES)]), count([])
        extra.append((with_boxes[0] - without_boxes[0], with_boxes[1] - without_boxes[1]))

    assert extra == [(0, 4), (0, 4)]


# ---- abandoned and cancelled passes ----


def _expire_task(user: RevelUser) -> None:
    Payment.objects.filter(user=user).update(expires_at=timezone.now() - timedelta(minutes=1))
    cleanup_expired_payments()


def _expire_batch(user: RevelUser) -> None:
    payment = Payment.objects.filter(user=user).order_by("pk")[0]
    pending_checkout._cleanup_expired_batch(payment)


def _buyer_cancels(user: RevelUser) -> None:
    payment = Payment.objects.filter(user=user).order_by("pk")[0]
    pending_checkout.cancel_pending_checkout(str(payment.pk), user)


@pytest.mark.parametrize("abandon", [_expire_task, _expire_batch, _buyer_cancels])
def test_abandoned_pass_checkout_takes_its_answers(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, abandon: t.Callable[[RevelUser], None]
) -> None:
    _pay_by(series_pass, PM.ONLINE)
    first = _purchase(series_pass, buyer)

    abandon(buyer)

    first.refresh_from_db()
    assert first.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
    assert not Ticket.objects.exists()
    assert not CheckboxAcceptance.objects.exists()

    second = _purchase(series_pass, buyer)
    assert CheckboxAcceptance.objects.get().held_pass_id == second.pk


@pytest.mark.parametrize("abandon", [_expire_task, _expire_batch, _buyer_cancels])
def test_abandoned_pass_checkout_takes_its_answers_after_the_answered_tiers_are_deleted(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, abandon: t.Callable[[RevelUser], None]
) -> None:
    """The ticket that is left has no boxes, so only the pass leads to the answers."""
    _pay_by(series_pass, PM.ONLINE)
    _purchase(series_pass, buyer)
    for _, tier in covered[:2]:
        ticket_tier_deletion_service.delete_ticket_tier(tier)
    assert Ticket.objects.get().checkbox_acceptance_id is None
    assert CheckboxAcceptance.objects.count() == 1  # the pass is still PENDING

    abandon(buyer)

    assert not Ticket.objects.exists()
    assert not CheckboxAcceptance.objects.exists()


def test_pending_pass_keeps_its_answers_when_staff_delete_its_tickets(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser
) -> None:
    _pay_by(series_pass, PM.OFFLINE)
    _purchase(series_pass, buyer)

    ticket_service.delete_tickets(Ticket.objects.all())

    assert CheckboxAcceptance.objects.count() == 1


def test_cancelled_pass_keeps_its_answers(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser, organization_owner_user: RevelUser
) -> None:
    held = _purchase(series_pass, buyer)

    series_pass_service.cancel_held_pass(held, cancelled_by=organization_owner_user)

    row = CheckboxAcceptance.objects.get()
    assert Ticket.objects.filter(checkbox_acceptance=row, status=Ticket.TicketStatus.CANCELLED).count() == 2


# ---- account erasure and data export ----


def test_erased_holder_of_a_kept_pass_keeps_its_answers(
    series_pass: SeriesPass, covered: Covered, buyer: RevelUser
) -> None:
    _purchase(series_pass, buyer)
    row = CheckboxAcceptance.objects.get()

    delete_user_account(str(buyer.pk))

    buyer.refresh_from_db()
    assert buyer.erased_at is not None
    row.refresh_from_db()
    assert Ticket.objects.filter(checkbox_acceptance=row).count() == 2


def test_data_export_has_the_answers_of_a_pass(series_pass: SeriesPass, covered: Covered, buyer: RevelUser) -> None:
    held = _purchase(series_pass, buyer)

    data = _serialize_related_objects(buyer)

    (row,) = data["checkbox_acceptances"]
    assert str(row["held_pass"]) == str(held.pk)
    assert [a["text"] for a in row["answers"]] == [RULES, PHOTOS, STUDENT, RULES, CUP]
