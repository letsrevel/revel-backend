"""The answers to event and tier checkboxes at the account checkout (#2071)."""

import datetime
import json
import typing as t
import uuid
from decimal import Decimal
from unittest import mock

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from accounts.service.account_erasure import lock_account_for_checkout
from conftest import RevelUserFactory
from events.exceptions import (
    CheckboxChangedError,
    CheckboxDuplicateError,
    CheckboxError,
    CheckboxRequiredError,
    GuestEmailConfirmationRequired,
)
from events.models import (
    CheckboxAcceptance,
    DiscountCode,
    Event,
    EventInvitation,
    Organization,
    Payment,
    Ticket,
    TicketTier,
    VenueSeat,
    WaitlistOffer,
)
from events.schema import TicketPurchaseItem
from events.schema.checkbox import CheckboxAnswerInput
from events.service import checkbox_service, stripe_service
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from events.service.seating import box_office
from events.utils.checkboxes import checkbox_id

pytestmark = pytest.mark.django_db

PM = TicketTier.PaymentMethod

RULES = "I accept the **house rules**."
PHOTOS = "Send me the photos."
STUDENT = "I am a student."


def _box(text: str, required: bool = True) -> dict[str, t.Any]:
    return {"text": text, "required": required}


def _tick(text: str, accepted: bool = True) -> CheckboxAnswerInput:
    return CheckboxAnswerInput(id=checkbox_id(text), accepted=accepted)


# ---- the pure check ----

EVENT_ID, TIER_ID = uuid.uuid4(), uuid.uuid4()


def _lists(
    event_answers: list[CheckboxAnswerInput], tier_answers: list[CheckboxAnswerInput]
) -> list[checkbox_service.AnsweredList]:
    """An event with a required and an optional box, and a tier with a required box."""
    event_scope = checkbox_service.CheckboxScope(event_id=EVENT_ID, boxes=[_box(RULES), _box(PHOTOS, False)])
    tier_scope = checkbox_service.CheckboxScope(
        event_id=EVENT_ID, boxes=[_box(STUDENT)], tier_id=TIER_ID, tier_name="Students"
    )
    return [
        checkbox_service.AnsweredList(event_answers, [event_scope]),
        checkbox_service.AnsweredList(tier_answers, [tier_scope]),
    ]


@pytest.mark.parametrize(
    "event_answers,tier_answers,error,texts",
    [
        ([], [], CheckboxRequiredError, [RULES, STUDENT]),
        ([_tick(RULES, False)], [_tick(STUDENT)], CheckboxRequiredError, [RULES]),
        ([_tick(RULES), _tick("old")], [_tick("gone")], CheckboxChangedError, ["old", "gone"]),
        # A box of the tier sent with the event boxes is not current there.
        ([_tick(RULES), _tick(STUDENT)], [], CheckboxChangedError, [STUDENT]),
        (
            [_tick(RULES), _tick(RULES), _tick("old")],
            [_tick(STUDENT), _tick(STUDENT)],
            CheckboxDuplicateError,
            [RULES, STUDENT],
        ),
        # Unknown ids come before missing boxes, also when they are in a later list.
        ([], [_tick("gone")], CheckboxChangedError, ["gone"]),
    ],
    ids=["missing", "not-accepted", "unknown", "wrong-list", "duplicate-first", "unknown-before-required"],
)
def test_check_refuses(
    event_answers: list[CheckboxAnswerInput],
    tier_answers: list[CheckboxAnswerInput],
    error: type[CheckboxError],
    texts: list[str],
) -> None:
    with pytest.raises(error) as refused:
        checkbox_service.check_answers(_lists(event_answers, tier_answers))
    assert refused.value.checkbox_ids == [checkbox_id(text) for text in texts]


@pytest.mark.parametrize(
    "optional,recorded",
    [([], []), ([_tick(PHOTOS, False)], [(PHOTOS, False)]), ([_tick(PHOTOS)], [(PHOTOS, True)])],
    ids=["not-sent", "sent-not-accepted", "accepted"],
)
def test_check_records_only_what_was_answered(
    optional: list[CheckboxAnswerInput], recorded: list[tuple[str, bool]]
) -> None:
    entries = checkbox_service.check_answers(_lists([*optional, _tick(RULES)], [_tick(STUDENT)]))
    assert [(e["text"], e["accepted"]) for e in entries] == [(RULES, True), *recorded, (STUDENT, True)]
    assert entries[0] == {
        "scope": "event",
        "event_id": str(EVENT_ID),
        "tier_id": None,
        "tier_name": "",
        "text": RULES,
        "required": True,
        "accepted": True,
    }
    assert (entries[-1]["scope"], entries[-1]["tier_id"], entries[-1]["tier_name"]) == (
        "tier",
        str(TIER_ID),
        "Students",
    )


def test_check_one_flat_list_for_many_scopes() -> None:
    """The series pass form: one answer covers every scope that shows the same text."""
    scopes = [checkbox_service.CheckboxScope(event_id=uuid.uuid4(), boxes=[_box(RULES)]) for _ in range(2)]
    entries = checkbox_service.check_answers([checkbox_service.AnsweredList([_tick(RULES)], scopes)])
    assert [e["event_id"] for e in entries] == [str(s.event_id) for s in scopes]


# ---- fixtures of the checkout ----


@pytest.fixture
def event(public_event: Event, organization: Organization) -> Event:
    """An event with no per-user cap, whose organizer can sell online."""
    organization.stripe_account_id = "acct_test123"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.save()
    public_event.max_tickets_per_user = None
    public_event.max_attendees = 100
    public_event.checkboxes = [_box(RULES), _box(PHOTOS, False)]
    public_event.save()
    return public_event


@pytest.fixture
def buyer(revel_user_factory: RevelUserFactory) -> RevelUser:
    return revel_user_factory(username="buyer@example.com", email="buyer@example.com")


def _tier(event: Event, method: str = PM.FREE, *, boxes: bool = True, **extra: t.Any) -> TicketTier:
    fields: dict[str, t.Any] = {
        "name": f"T-{uuid.uuid4().hex[:8]}",
        "price": Decimal("0") if method == PM.FREE else Decimal("50.00"),
        "currency": "EUR",
        "total_quantity": 50,
        "checkboxes": [_box(STUDENT)] if boxes else [],
    }
    fields.update(extra)
    return TicketTier.objects.create(event=event, payment_method=method, **fields)


def _service(
    event: Event,
    user: RevelUser,
    tiers: list[TicketTier],
    *,
    event_answers: list[CheckboxAnswerInput] | None = None,
    tier_answers: list[CheckboxAnswerInput] | None = None,
    n: int = 1,
    **kwargs: t.Any,
) -> BatchTicketService:
    """A cart with ``n`` tickets of each tier. By default every required box is accepted."""
    groups = [
        CartGroup(
            tier=tier,
            items=[TicketPurchaseItem(guest_name=f"G{i}") for i in range(n)],
            checkboxes=(tier_answers if tier_answers is not None else [_tick(STUDENT)]) if tier.checkboxes else [],
        )
        for tier in tiers
    ]
    if event_answers is None:
        event_answers = [_tick(RULES)] if event.checkboxes else []
    return BatchTicketService(event, user=user, groups=groups, checkbox_answers=event_answers, **kwargs)


def _buy(event: Event, user: RevelUser, tiers: list[TicketTier], **kwargs: t.Any) -> list[Ticket]:
    result = _service(event, user, tiers, **kwargs).create_batch()
    return result[0] if isinstance(result, tuple) else result


def _assert_nothing_written(event: Event) -> None:
    assert not Ticket.objects.filter(event=event).exists()
    assert not CheckboxAcceptance.objects.exists()
    assert not Payment.objects.exists()
    assert not TicketTier.objects.filter(event=event, quantity_sold__gt=0).exists()


def _post(user: RevelUser, event: Event, body: dict[str, t.Any]) -> t.Any:
    token = RefreshToken.for_user(user).access_token  # type: ignore[attr-defined]
    client = Client(HTTP_AUTHORIZATION=f"Bearer {token}")
    url = reverse("api:multi_tier_checkout", kwargs={"event_id": event.pk})
    return client.post(url, data=json.dumps(body), content_type="application/json")


def _body(tier: TicketTier, event_texts: list[str], tier_texts: list[str], **extra: t.Any) -> dict[str, t.Any]:
    def answers(texts: list[str]) -> list[dict[str, t.Any]]:
        return [{"id": str(checkbox_id(text)), "accepted": True} for text in texts]

    group: dict[str, t.Any] = {"tier_id": str(tier.pk), "tickets": [{"guest_name": "Ann"}]}
    if tier_texts:
        group["checkboxes"] = answers(tier_texts)
    if "pwyc_amount" in extra:
        group["pwyc_amount"] = extra.pop("pwyc_amount")
    body: dict[str, t.Any] = {"items": [group], **extra}
    if event_texts:
        body["checkboxes"] = answers(event_texts)
    return body


# ---- the API: every way to pay asks ----


@pytest.mark.parametrize("missing", ["event", "tier"])
@pytest.mark.parametrize("way", [PM.ONLINE, PM.OFFLINE, PM.AT_THE_DOOR, PM.FREE, "pwyc", "full-discount"])
def test_checkout_refuses_a_missing_required_box(
    event: Event, buyer: RevelUser, organization: Organization, way: str, missing: str
) -> None:
    extra: dict[str, t.Any] = {}
    if way == "pwyc":
        tier = _tier(event, PM.ONLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("1"))
        extra["pwyc_amount"] = "5.00"
    elif way == "full-discount":
        tier = _tier(event, PM.ONLINE)
        DiscountCode.objects.create(
            organization=organization,
            code="ALL",
            discount_type=DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("100"),
        )
        extra["discount_code"] = "ALL"
    else:
        tier = _tier(event, way)
    texts = {"event": [RULES], "tier": [STUDENT]}
    texts[missing] = []

    response = _post(buyer, event, _body(tier, texts["event"], texts["tier"], **extra))

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "checkbox_required"
    assert response.json()["checkbox_ids"] == [str(checkbox_id(RULES if missing == "event" else STUDENT))]
    _assert_nothing_written(event)
    assert not DiscountCode.objects.filter(times_used__gt=0).exists()


def test_purchase_stores_one_row_with_the_server_text(event: Event, buyer: RevelUser) -> None:
    tiers = [_tier(event), _tier(event)]
    before = timezone.now()
    body = _body(tiers[0], [RULES, PHOTOS], [STUDENT])
    body["items"].append(_body(tiers[1], [], [STUDENT])["items"][0])
    body["checkboxes"][1]["accepted"] = False

    response = _post(buyer, event, body)

    assert response.status_code == 200, response.content
    row = CheckboxAcceptance.objects.get()
    assert (row.user, row.event, row.rsvp, row.held_pass) == (buyer, event, None, None)
    assert before <= row.answered_at <= timezone.now()
    assert [
        (a["scope"], a["tier_id"], a["tier_name"], a["text"], a["required"], a["accepted"]) for a in row.answers
    ] == [
        ("event", None, "", RULES, True, True),
        ("event", None, "", PHOTOS, False, False),
        *[("tier", str(tier.pk), tier.name, STUDENT, True, True) for tier in tiers],
    ]
    assert {a["event_id"] for a in row.answers} == {str(event.pk)}
    assert [tk.checkbox_acceptance_id for tk in Ticket.objects.filter(event=event)] == [row.pk, row.pk]

    stored = row.answers
    event.checkboxes = [_box("A new text.")]
    event.save()
    tiers[0].checkboxes = []
    tiers[0].save()
    row.refresh_from_db()
    assert row.answers == stored


@pytest.mark.parametrize("scope", ["event", "tier"])
@pytest.mark.parametrize(
    "edit,status,code",
    [("text", 409, "checkbox_changed"), ("required", 400, "checkbox_required")],
)
def test_organizer_edit_between_the_first_read_and_the_lock(
    event: Event, buyer: RevelUser, scope: str, edit: str, status: int, code: str
) -> None:
    """The check reads the locked rows, not the ones that the request loaded before."""
    Event.objects.filter(pk=event.pk).update(checkboxes=[])
    tier = _tier(event, boxes=False)
    model, pk = (Event, event.pk) if scope == "event" else (TicketTier, tier.pk)
    model.objects.filter(pk=pk).update(checkboxes=[_box(PHOTOS, False)])
    new_box = _box("New text.", False) if edit == "text" else _box(PHOTOS, True)
    accepted = [PHOTOS] if edit == "text" else []
    body = _body(tier, accepted if scope == "event" else [], accepted if scope == "tier" else [])

    def edit_then_lock(user: RevelUser) -> None:
        model.objects.filter(pk=pk).update(checkboxes=[new_box])
        lock_account_for_checkout(user)

    with mock.patch(
        "events.service.batch_ticket_service.service.lock_account_for_checkout", side_effect=edit_then_lock
    ) as lock:
        response = _post(buyer, event, body)

    lock.assert_called_once()
    assert response.status_code == status, response.content
    assert response.json()["code"] == code
    assert response.json()["checkbox_ids"] == [str(checkbox_id(PHOTOS))]
    _assert_nothing_written(event)


def test_old_client_passes_optional_boxes_and_stores_nothing(event: Event, buyer: RevelUser) -> None:
    event.checkboxes = [_box(PHOTOS, False)]
    event.save()
    tier = _tier(event, boxes=False)

    response = _post(buyer, event, _body(tier, [], []))

    assert response.status_code == 200, response.content
    assert Ticket.objects.get(event=event).checkbox_acceptance is None
    assert not CheckboxAcceptance.objects.exists()


# ---- the service: links, rows and special carts ----


def test_each_purchase_has_its_own_row(event: Event, buyer: RevelUser) -> None:
    """A second purchase, which is also what a retried request is, never reuses a row."""
    tier = _tier(event)
    first, second = _buy(event, buyer, [tier])[0], _buy(event, buyer, [tier])[0]
    assert first.checkbox_acceptance_id != second.checkbox_acceptance_id
    assert CheckboxAcceptance.objects.count() == 2
    with pytest.raises(CheckboxRequiredError):
        _buy(event, buyer, [tier], event_answers=[])
    assert CheckboxAcceptance.objects.count() == 2


@pytest.mark.parametrize("event_boxes", [True, False], ids=["with-event-boxes", "tier-boxes-only"])
def test_ticket_links_the_row_only_if_the_row_says_something_about_it(
    event: Event, buyer: RevelUser, event_boxes: bool
) -> None:
    if not event_boxes:
        event.checkboxes = []
        event.save()
    asked, plain = _tier(event), _tier(event, boxes=False)

    _buy(event, buyer, [asked, plain])

    row = CheckboxAcceptance.objects.get()
    assert Ticket.objects.get(tier=asked).checkbox_acceptance == row
    assert Ticket.objects.get(tier=plain).checkbox_acceptance == (row if event_boxes else None)


def test_group_ticket_companions_share_the_row(event: Event, buyer: RevelUser) -> None:
    tier = _tier(event, people_per_ticket=3, total_quantity=30)
    tickets = _buy(event, buyer, [tier], n=3)
    assert {tk.checkbox_acceptance_id for tk in tickets} == {CheckboxAcceptance.objects.get().pk}
    assert Ticket.objects.filter(checkbox_acceptance__isnull=False).count() == 3


def test_invitation_waiver_ticket_is_asked(event: Event, buyer: RevelUser) -> None:
    tier = _tier(event, PM.ONLINE)
    EventInvitation.objects.create(event=event, user=buyer, waives_purchase=True)
    with pytest.raises(CheckboxRequiredError):
        _buy(event, buyer, [tier], tier_answers=[])
    _assert_nothing_written(event)

    ticket = _buy(event, buyer, [tier])[0]

    assert ticket.status == Ticket.TicketStatus.ACTIVE
    assert ticket.checkbox_acceptance == CheckboxAcceptance.objects.get()


def test_waitlist_offer_is_asked_and_kept_on_refusal(event: Event, buyer: RevelUser) -> None:
    tier = _tier(event)
    offer = WaitlistOffer.objects.create(
        event=event, user=buyer, expires_at=timezone.now() + datetime.timedelta(hours=1), batch_id=uuid.uuid4()
    )
    with pytest.raises(CheckboxRequiredError):
        _buy(event, buyer, [tier], event_answers=[])
    offer.refresh_from_db()
    assert offer.status == WaitlistOffer.WaitlistOfferStatus.PENDING

    ticket = _buy(event, buyer, [tier])[0]

    offer.refresh_from_db()
    assert offer.status == WaitlistOffer.WaitlistOfferStatus.CLAIMED
    assert ticket.checkbox_acceptance is not None


def test_unconfirmed_guest_without_answers_is_refused_before_the_email(event: Event, buyer: RevelUser) -> None:
    """A required box refuses an unconfirmed guest, before the signal that sends the confirmation email."""
    tier = _tier(event)
    with pytest.raises(CheckboxRequiredError):
        _buy(event, buyer, [tier], event_answers=[], tier_answers=[], unconfirmed_guest=True)
    with pytest.raises(GuestEmailConfirmationRequired):
        _buy(event, buyer, [tier], unconfirmed_guest=True)
    _assert_nothing_written(event)


def test_single_tier_form_refuses_a_required_tier_box(event: Event, buyer: RevelUser) -> None:
    tier = _tier(event)
    service = BatchTicketService(event, tier, buyer, checkbox_answers=[_tick(RULES)])
    with pytest.raises(CheckboxRequiredError):
        service.create_batch([TicketPurchaseItem(guest_name="G")])
    _assert_nothing_written(event)


def test_box_office_sale_is_not_asked(seated_event: tuple[Event, list[VenueSeat]], buyer: RevelUser) -> None:
    """Staff cannot tick for someone: no answers, no link, no refusal."""
    event, seats = seated_event
    event.checkboxes = [_box(RULES)]
    event.save()
    tier = _tier(event, PM.ONLINE)

    ticket = box_office.sell(event, tier, seat_id=seats[0].id, payment_method=PM.AT_THE_DOOR, recipient=buyer)

    assert ticket.checkbox_acceptance is None
    assert not CheckboxAcceptance.objects.exists()


def test_resumed_online_checkout_keeps_the_first_answers(event: Event, buyer: RevelUser) -> None:
    tier = _tier(event, PM.ONLINE)
    result = _service(event, buyer, [tier]).create_batch()
    assert isinstance(result, tuple)
    tickets, reservation_id = result
    row = CheckboxAcceptance.objects.get()
    Event.objects.filter(pk=event.pk).update(checkboxes=[_box("A new required text.")])

    session = mock.Mock(id="cs_boxes", url="https://stripe.test/cs_boxes")
    with mock.patch("stripe.checkout.Session.create", return_value=session):
        assert stripe_service.create_batch_session(reservation_id=reservation_id) == session.url
    with mock.patch("stripe.checkout.Session.retrieve", return_value=session):
        payment = Payment.objects.get(ticket=tickets[0])
        assert stripe_service.resume_pending_checkout(str(payment.pk), buyer) == session.url

    assert CheckboxAcceptance.objects.get().answers == row.answers
    assert Ticket.objects.get(event=event).checkbox_acceptance == row


# ---- query cost ----


def _queries(event: Event, user: RevelUser, tiers: list[TicketTier]) -> list[str]:
    service = _service(event, user, tiers)
    with CaptureQueriesContext(connection) as queries:
        service.create_batch()
    return [query["sql"] for query in queries.captured_queries]


def test_checkboxes_cost_a_fixed_number_of_queries(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """Compared with the same cart without boxes: the same extra queries for 1 tier and for 5.

    They are one insert and the three lookups of its full_clean (two FKs and the id).
    """
    _buy(event, revel_user_factory(), [_tier(event)])  # fill the caches of the process

    extra: list[int] = []
    for size in (1, 5):
        event.checkboxes = [_box(RULES)]
        event.save()
        with_boxes = _queries(event, revel_user_factory(), [_tier(event) for _ in range(size)])
        event.checkboxes = []
        event.save()
        without_boxes = _queries(event, revel_user_factory(), [_tier(event, boxes=False) for _ in range(size)])
        extra.append(len(with_boxes) - len(without_boxes))
        assert not [sql for sql in without_boxes if "events_checkboxacceptance" in sql]
        assert len([sql for sql in with_boxes if sql.startswith('INSERT INTO "events_checkboxacceptance"')]) == 1

    assert extra == [4, 4]
