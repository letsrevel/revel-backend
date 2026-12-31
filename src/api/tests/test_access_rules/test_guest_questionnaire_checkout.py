"""A guest confirms the email address before a payment, on an event with guest questionnaires (#2118).

The request only checks the cart and sends the link. The click reserves, and the page then starts the payment.
"""

import json
import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

import jwt
import pytest
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.utils import timezone
from freezegun import freeze_time
from structlog.testing import capture_logs

from accounts.models import RevelUser
from api.tests.helpers.access import (
    act,
    assert_accepted,
    assert_active_tickets,
    assert_no_place,
    assert_refused,
    confirm_from_email,
    guest_buy,
    guest_details,
)
from api.tests.helpers.http import mailed_token
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.outside import Outside
from events.models import (
    DiscountCode,
    Event,
    EventInvitation,
    EventToken,
    OrganizationQuestionnaire,
    Payment,
    Ticket,
    TicketTier,
)
from events.service import guest_cart_store, stripe_service
from events.service.batch_ticket_service import BatchTicketService
from events.service.event_manager import EventManager
from events.tests.cart_helpers import to_cart
from events.tests.payment_step_helpers import guest_session_step, pay
from questionnaires.models import QuestionnaireEvaluation, QuestionnaireSubmission

pytestmark = pytest.mark.django_db

EMAIL = "gwen@example.com"
CHECK_EMAIL = "Please check your email to confirm your ticket purchase"
BILLING = {
    "billing_name": "Quietwater GmbH",
    "vat_id": "ATU12345678",
    "vat_country_code": "AT",
    "billing_address_line1": "Hidden Lane 7",
    "billing_country_code": "AT",
}


class Sale(t.NamedTuple):
    event: Event
    tier: TicketTier
    screening: OrganizationQuestionnaire


@pytest.fixture
def sale(organizer: Organizer) -> Sale:
    """A screened event that takes the answers of guests, with one online tier of 25 EUR."""
    organizer.take_online_payments()
    event = organizer.event(can_attend_without_login=True, accept_guest_questionnaires=True, requires_ticket=True)
    tier = organizer.tier(event, payment_method="online", price="25")
    return Sale(event, tier, organizer.questionnaire(event, max_attempts=2))


def _guest(email: str = EMAIL) -> RevelUser:
    return RevelUser.objects.create_user(
        username=email, email=email, first_name="Gwen", last_name="Guestwright", guest=True
    )


def _answer(sale: Sale, user: RevelUser, verdict: str | None = "approved") -> None:
    submission = QuestionnaireSubmission.objects.create(
        questionnaire=sale.screening.questionnaire, user=user, status="ready"
    )
    if verdict:
        QuestionnaireEvaluation.objects.create(submission=submission, status=verdict)


@pytest.fixture
def approved(sale: Sale) -> RevelUser:
    user = _guest()
    _answer(sale, user)
    return user


def _order(tier: TicketTier, email: str = EMAIL, count: int = 1, *, link: str | None = None, **cart: t.Any) -> t.Any:
    tickets = cart.pop("tickets", [{"guest_name": f"Holder {number}"} for number in range(count)])
    payload = to_cart(tier, {**guest_details(email), "tickets": tickets, **cart})
    return act(None, "POST", "guest_multi_tier_checkout", payload, link=link, event_id=tier.event_id)


def _click(token: str) -> t.Any:
    return act(None, "POST", "confirm_guest_action", {"token": token})


def _claims(token: str) -> dict[str, t.Any]:
    return jwt.decode(token, options={"verify_signature": False})


def _token() -> str:
    return mailed_token(EMAIL, "/events/confirm-action")


def _assert_expired(response: t.Any) -> None:
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "guest_cart_expired"


def _discount(event: Event, value: int = 10) -> DiscountCode:
    return DiscountCode.objects.create(
        code="KIND", organization=event.organization, discount_type="percentage", discount_value=value
    )


# ---- the way to the ticket ----


def test_request_click_payment_ticket(sale: Sale, approved: RevelUser) -> None:
    body = assert_accepted(_order(sale.tier, count=2))

    assert (body["message"], body["requires_payment"], body["reservation_id"]) == (CHECK_EMAIL, False, None)
    assert not Ticket.objects.exists()
    sale.tier.refresh_from_db()
    assert sale.tier.quantity_sold == 0

    before = timezone.now()
    clicked = assert_accepted(confirm_from_email(EMAIL))

    assert clicked["requires_payment"] is True
    payments = list(Payment.objects.filter(reservation_id=clicked["reservation_id"]))
    assert len(payments) == 2
    assert all(payment.created_at >= before for payment in payments)
    # The click proved the address.
    assert set(Ticket.objects.values_list("status", "unconfirmed_guest")) == {("pending", False)}

    url = assert_accepted(guest_session_step(clicked["reservation_id"]))["checkout_url"]
    assert pay(url.rsplit("/", 1)[-1], 5000).status_code == 200
    assert_active_tickets(EMAIL, sale.event, 2)


def _prepare(state: str, organizer: Organizer, sale: Sale) -> None:
    """Store something about the address that the answer to a request must not show."""
    if state == "personal_invitation":
        user = _guest()
        EventInvitation.objects.create(event=sale.event, user=user, waives_questionnaire=True)
    elif state == "pending_invitation":
        organizer.invite(sale.event, EMAIL, waives_questionnaire=True)
    elif state == "member":
        organizer.add_member(_guest())
        OrganizationQuestionnaire.objects.update(members_exempt=True)
    elif state in ("approved", "rejected"):
        _answer(sale, _guest(), state)
    elif state == "pending":
        _answer(sale, _guest(), None)
    elif state in ("at_the_event_limit", "used_the_code"):
        user = _guest()
        _answer(sale, user)
        code = DiscountCode.objects.first() if state == "used_the_code" else None
        for _ in range(1 if code else 2):
            Ticket.objects.create(event=sale.event, tier=sale.tier, user=user, status="active", discount_code=code)


@pytest.mark.parametrize("waiving_link", [False, True], ids=["screened", "waiving_link"])
@pytest.mark.parametrize(
    "state", ["approved", "pending", "rejected", "member", "personal_invitation", "pending_invitation"]
)
def test_the_choice_never_shows_what_is_stored_for_the_address(
    organizer: Organizer, sale: Sale, state: str, waiving_link: bool
) -> None:
    """The body and the side effects are those of an unknown address."""
    link = organizer.link(sale.event, uses=0, waives_questionnaire=True) if waiving_link else None
    _prepare(state, organizer, sale)

    seen = []
    for email in ("unknown@example.com", EMAIL):
        response = _order(sale.tier, email, link=link)
        body = response.json()
        body["reservation_id"] = bool(body["reservation_id"])
        # The notice of an invitation also goes to the address, but the caller does not see it.
        links = [m for m in mail.outbox if email in m.to and "/events/confirm-action" in str(m.body)]
        seen.append((response.status_code, body, len(links), Payment.objects.filter(user__email=email).count()))

    assert seen[0] == seen[1]
    assert seen[0][1]["requires_payment"] is waiving_link


@pytest.mark.parametrize("state", ["at_the_event_limit", "used_the_code"])
def test_the_request_does_not_count_what_the_address_holds_but_the_click_does(
    organizer: Organizer, sale: Sale, state: str
) -> None:
    """Change 2: else an address at its limit gets a 400 and all others get "check your email"."""
    Event.objects.filter(pk=sale.event.pk).update(max_tickets_per_user=2 if state == "at_the_event_limit" else None)
    TicketTier.objects.filter(pk=sale.tier.pk).update(max_tickets_per_user=None)
    _discount(sale.event)
    _prepare(state, organizer, sale)
    extra: dict[str, t.Any] = {"discount_code": "KIND"} if state == "used_the_code" else {}

    unknown = _order(sale.tier, "unknown@example.com", **extra)
    known = _order(sale.tier, **extra)

    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
    assert assert_accepted(known)["message"] == CHECK_EMAIL
    held = Ticket.objects.filter(user__email=EMAIL).count()
    assert confirm_from_email(EMAIL).status_code == 400
    assert Ticket.objects.filter(user__email=EMAIL).count() == held


@pytest.mark.parametrize("change", ["switch_off", "no_questionnaire"])
def test_other_events_reserve_at_the_request(sale: Sale, change: str) -> None:
    if change == "switch_off":
        Event.objects.filter(pk=sale.event.pk).update(accept_guest_questionnaires=False)
        OrganizationQuestionnaire.objects.all().delete()
    else:
        sale.screening.events.clear()
    mails = len(mail.outbox)

    body = assert_accepted(_order(sale.tier))

    assert body == {
        "message": None,
        "checkout_url": None,
        "tickets": [],
        "reservation_id": body["reservation_id"],
        "requires_payment": True,
    }
    assert Payment.objects.filter(reservation_id=body["reservation_id"]).count() == 1
    assert Ticket.objects.get().unconfirmed_guest is True
    assert len(mail.outbox) == mails


def test_a_tier_that_becomes_online_after_the_decision_does_not_reserve(sale: Sale, approved: RevelUser) -> None:
    """Change 3: the questionnaire rules were deferred, so nothing may be reserved in this request."""
    TicketTier.objects.filter(pk=sale.tier.pk).update(payment_method="offline")
    create_batch = BatchTicketService.create_batch

    def flip_then_create(self: BatchTicketService, *args: t.Any, **kwargs: t.Any) -> t.Any:
        TicketTier.objects.filter(pk=sale.tier.pk).update(payment_method="online")
        return create_batch(self, *args, **kwargs)

    with patch.object(BatchTicketService, "create_batch", flip_then_create):
        body = assert_accepted(_order(sale.tier))

    assert (body["message"], body["reservation_id"]) == (CHECK_EMAIL, None)
    assert not Payment.objects.exists()
    assert not Ticket.objects.exists()


# ---- the repeated click ----


def test_a_repeated_click_returns_the_same_reservation(sale: Sale, approved: RevelUser) -> None:
    """Change 1: a guest who loses the page can still pay."""
    assert_accepted(_order(sale.tier))
    token = _token()

    first, second = assert_accepted(_click(token)), assert_accepted(_click(token))

    assert second == first
    assert Payment.objects.count() == 1
    assert_accepted(guest_session_step(second["reservation_id"]))
    assert assert_accepted(_click(token)) == first  # also after the payment started


def test_the_token_does_not_show_the_reservation_id(sale: Sale, approved: RevelUser) -> None:
    """The id opens the public payment route: neither the token nor a log line next to it may give it."""
    assert_accepted(_order(sale.tier))
    token = _token()

    with capture_logs() as logs:
        reservation_id = assert_accepted(_click(token))["reservation_id"]

    assert UUID(reservation_id) != UUID(_claims(token)["jti"])
    assert reservation_id not in json.dumps(_claims(token))
    assert not [line for line in logs if reservation_id in str(line) and _claims(token)["jti"] in str(line)]


@pytest.mark.parametrize("swept", [False, True])
def test_a_click_after_the_reservation_ended_says_order_again(sale: Sale, approved: RevelUser, swept: bool) -> None:
    assert_accepted(_order(sale.tier))
    token = _token()
    assert_accepted(_click(token))
    Payment.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    if swept:
        Ticket.objects.all().delete()

    _assert_expired(_click(token))


def test_a_click_after_the_payment_is_refused_as_used(sale: Sale, approved: RevelUser) -> None:
    """A guest who has the ticket must not read "order again"."""
    assert_accepted(_order(sale.tier))
    token = _token()
    url = assert_accepted(guest_session_step(assert_accepted(_click(token))["reservation_id"]))["checkout_url"]
    assert pay(url.rsplit("/", 1)[-1], 2500).status_code == 200

    response = _click(token)

    assert response.status_code == 401
    assert "code" not in response.json()
    assert_active_tickets(EMAIL, sale.event)


def test_a_second_click_on_a_cart_that_ends_at_zero_is_refused_as_used(sale: Sale, approved: RevelUser) -> None:
    """Such a cart has tickets and no payment rows."""
    _discount(sale.event, 100)
    assert_accepted(_order(sale.tier, discount_code="KIND"))
    token = _token()

    assert len(assert_accepted(_click(token))["tickets"]) == 1
    response = _click(token)

    assert response.status_code == 401
    assert "code" not in response.json()
    assert_active_tickets(EMAIL, sale.event)


# ---- what is stored for the click ----


def test_a_refused_click_keeps_the_link_and_the_cart(sale: Sale) -> None:
    """The guest answers the questionnaire, gets the approval, and uses the same email."""
    user = _guest()
    assert_accepted(_order(sale.tier, billing_info=BILLING))
    token = _token()

    assert_refused(_click(token), "questionnaire_missing", "complete_questionnaire")
    assert_no_place(EMAIL, sale.event)
    _answer(sale, user)

    assert assert_accepted(_click(token))["requires_payment"] is True


def test_the_billing_data_reaches_the_payment_and_is_nowhere_else(sale: Sale, approved: RevelUser) -> None:
    with capture_logs() as logs:
        assert_accepted(_order(sale.tier, billing_info=BILLING, tickets=[{"guest_name": "Rosalind Farrow"}]))
        token = _token()
        clicked = assert_accepted(_click(token))

    snapshot = Payment.objects.get(reservation_id=clicked["reservation_id"]).buyer_billing_snapshot
    assert snapshot is not None
    assert snapshot["billing_name"] == BILLING["billing_name"]
    assert snapshot["vat_id"] == BILLING["vat_id"]
    assert Ticket.objects.get().guest_name == "Rosalind Farrow"
    elsewhere = json.dumps(_claims(token)) + str(logs) + str(mail.outbox[-1].body)
    for secret in (BILLING["billing_name"], BILLING["vat_id"], BILLING["billing_address_line1"], "Rosalind"):
        assert secret not in elsewhere
    assert guest_cart_store.load(_claims(token)["cart_key"]) is None  # deleted after the commit


def test_a_cart_that_is_gone_says_order_again(sale: Sale, approved: RevelUser) -> None:
    assert_accepted(_order(sale.tier, billing_info=BILLING))
    cache.clear()

    _assert_expired(confirm_from_email(EMAIL))
    assert_no_place(EMAIL, sale.event)


def test_an_old_link_of_a_stored_cart_says_order_again(sale: Sale, approved: RevelUser) -> None:
    assert_accepted(_order(sale.tier))
    token = _token()

    with freeze_time(timezone.now() + timedelta(hours=1, minutes=1)):
        _assert_expired(_click(token))
        head, body, signature = token.split(".")
        forged = _click(f"{head}.{body}.{signature[::-1]}")
    assert forged.status_code == 400
    assert "code" not in forged.json()


def test_an_old_link_of_another_cart_keeps_the_answer_of_today(organizer: Organizer, sale: Sale) -> None:
    _guest()
    free = organizer.tier(sale.event, name="Free entry")
    assert_accepted(guest_buy(EMAIL, free))
    token = _token()

    with freeze_time(timezone.now() + timedelta(hours=1, minutes=1)):
        response = _click(token)

    assert (response.status_code, response.json()) == (400, {"detail": "Token has expired."})


def test_a_guest_who_got_an_account_is_sent_to_the_login(sale: Sale, approved: RevelUser) -> None:
    """The public payment step refuses the reservation of an account, so the click must not make one."""
    assert_accepted(_order(sale.tier))
    RevelUser.objects.filter(pk=approved.pk).update(guest=False)

    response = confirm_from_email(EMAIL)

    assert (response.status_code, response.json()["code"]) == (400, "guest_account_exists")
    assert_no_place(EMAIL, sale.event)


def test_a_large_cart_is_not_refused(sale: Sale, approved: RevelUser) -> None:
    """Change 7: 50 names do not fit in a link, and such a cart reserves on other events."""
    Event.objects.filter(pk=sale.event.pk).update(max_tickets_per_user=None)
    TicketTier.objects.filter(pk=sale.tier.pk).update(max_tickets_per_user=None, total_quantity=None)
    tickets = [{"guest_name": f"{'Long Name ' * 10}{number}"} for number in range(50)]

    assert_accepted(_order(sale.tier, tickets=tickets))
    token = _token()

    assert len(token) < 1000
    assert_accepted(_click(token))
    assert set(Ticket.objects.values_list("guest_name", flat=True)) == {ticket["guest_name"] for ticket in tickets}


# ---- VIES and the locks ----


def test_the_request_does_not_call_vies(sale: Sale, approved: RevelUser) -> None:
    """Change 5: the click asks again, so the request would ask for nothing."""
    with patch.object(stripe_service, "resolve_attendee_vat_for_reserve") as vies:
        assert_accepted(_order(sale.tier, billing_info=BILLING))
    vies.assert_not_called()


def test_the_click_calls_vies_once_before_every_lock(organizer: Organizer, sale: Sale, approved: RevelUser) -> None:
    """Change 4: VIES, then the account, the link, the eligibility, the cart."""
    link = organizer.link(sale.event)
    assert_accepted(_order(sale.tier, billing_info=BILLING, link=link))
    order: list[str] = []
    resolve, check = stripe_service.resolve_attendee_vat_for_reserve, EventManager.check_eligibility

    def note(sql: str) -> None:
        if " FOR " in sql and "UPDATE" in sql:
            for table in ("accounts_reveluser", "events_eventtoken", "events_tickettier"):
                if f'FROM "{table}"' in sql and table not in order:
                    order.append(table)

    def vies(**kwargs: t.Any) -> t.Any:
        order.append("vies")
        return resolve(**kwargs)

    def eligibility(self: EventManager, *args: t.Any, **kwargs: t.Any) -> t.Any:
        order.append("eligibility")
        return check(self, *args, **kwargs)

    def watch(execute: t.Callable[..., t.Any], sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        note(sql)
        return execute(sql, params, many, context)

    with (
        patch.object(stripe_service, "resolve_attendee_vat_for_reserve", vies),
        patch.object(EventManager, "check_eligibility", eligibility),
        connection.execute_wrapper(watch),
    ):
        assert_accepted(confirm_from_email(EMAIL))

    assert order == ["vies", "accounts_reveluser", "events_eventtoken", "eligibility", "events_tickettier"]
    assert EventToken.objects.get(pk=link).uses == 1


# ---- what changes between the request and the click ----


def test_the_click_uses_the_price_of_now(sale: Sale, approved: RevelUser) -> None:
    assert_accepted(_order(sale.tier))
    TicketTier.objects.filter(pk=sale.tier.pk).update(price=Decimal("30"))

    assert_accepted(confirm_from_email(EMAIL))

    assert Payment.objects.get().amount == Decimal("30.00")


def test_sold_out_at_the_click(sale: Sale, approved: RevelUser) -> None:
    """There is no hold before the click."""
    assert_accepted(_order(sale.tier))
    TicketTier.objects.filter(pk=sale.tier.pk).update(total_quantity=5, quantity_sold=5)

    response = confirm_from_email(EMAIL)

    assert response.status_code == 429
    assert "code" not in response.json()
    assert_no_place(EMAIL, sale.event)


def test_a_discount_code_that_ended_is_refused_at_the_click(sale: Sale, approved: RevelUser) -> None:
    code = _discount(sale.event)
    assert_accepted(_order(sale.tier, discount_code="KIND"))
    DiscountCode.objects.filter(pk=code.pk).update(is_active=False)

    assert confirm_from_email(EMAIL).status_code == 400
    assert_no_place(EMAIL, sale.event)


def test_the_link_is_used_at_the_click_only(organizer: Organizer, sale: Sale, approved: RevelUser) -> None:
    link = organizer.link(sale.event)

    assert_accepted(_order(sale.tier, link=link))
    assert EventToken.objects.get(pk=link).uses == 0
    assert not EventInvitation.objects.exists()

    assert_accepted(confirm_from_email(EMAIL))
    assert EventToken.objects.get(pk=link).uses == 1


def test_no_stripe_call_before_the_payment_step(outside: Outside, sale: Sale, approved: RevelUser) -> None:
    """Neither the request nor the click calls Stripe: the page starts the payment."""
    assert_accepted(_order(sale.tier))
    assert_accepted(confirm_from_email(EMAIL))

    outside.stripe.create.assert_not_called()


@pytest.mark.parametrize("kind", ["pay_what_you_can", "two_tiers"])
def test_other_shapes_of_a_cart(organizer: Organizer, sale: Sale, approved: RevelUser, kind: str) -> None:
    if kind == "pay_what_you_can":
        tier = organizer.tier(
            sale.event, name="Free price", payment_method="online", price_type="pwyc", price="10", pwyc_min="5"
        )
        response, amounts = _order(tier, pwyc_amount="15"), [Decimal("15.00")]
    else:
        other = organizer.tier(sale.event, name="Balcony", payment_method="online", price="40")
        payload = to_cart(sale.tier, {**guest_details(EMAIL), "tickets": [{"guest_name": "One"}]})
        payload["items"] += to_cart(other, {"tickets": [{"guest_name": "Two"}]})["items"]
        response = act(None, "POST", "guest_multi_tier_checkout", payload, event_id=sale.event.pk)
        amounts = [Decimal("25.00"), Decimal("40.00")]
    assert assert_accepted(response)["message"] == CHECK_EMAIL

    clicked = assert_accepted(confirm_from_email(EMAIL))

    paid = Payment.objects.filter(reservation_id=clicked["reservation_id"]).order_by("amount")
    assert [payment.amount for payment in paid] == amounts
