"""A guest confirms the email address before a payment, on an event with guest questionnaires (#2118).

The request only checks the cart and sends the link. The click reserves, and the page then starts the payment.
"""

import json
import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import jwt
import pytest
from django.core import mail
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.db import connection
from django.utils import timezone
from freezegun import freeze_time
from ninja_jwt.token_blacklist.models import BlacklistedToken
from structlog.testing import capture_logs

from accounts.models import RevelUser
from accounts.tasks import flush_expired_tokens
from api.tests.helpers.access import (
    act,
    assert_accepted,
    assert_active_tickets,
    assert_no_place,
    assert_refused,
    confirm_from_email,
    guest_buy,
    guest_details,
    guest_rsvp,
)
from api.tests.helpers.http import mailed_token
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.outside import Outside
from events import schema
from events.models import (
    Blacklist,
    DiscountCode,
    Event,
    EventInvitation,
    EventToken,
    MembershipTier,
    Organization,
    OrganizationQuestionnaire,
    Payment,
    Ticket,
    TicketDayMember,
    TicketTier,
)
from events.service import day_member_copy, day_member_guest_store, day_member_notice, guest_cart_store, stripe_service
from events.service.batch_ticket_service import BatchTicketService
from events.service.event_manager import EventManager
from events.service.guest_tokens import validate_and_decode_guest_token
from events.tasks import cleanup_expired_payments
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


def test_a_click_that_ends_during_the_look_of_another_click(sale: Sale, approved: RevelUser) -> None:
    """The second click saw no reservation, and then the first one commits. It must not read "order again"."""
    assert_accepted(_order(sale.tier))
    token = _token()
    look = guest_cart_store.live_reservation
    first: list[t.Any] = []

    def look_then_commit(payload: schema.GuestTicketJWTPayloadSchema) -> t.Any:
        seen = look(payload)
        if not first:
            first.append(None)  # the click below looks too
            first[0] = assert_accepted(_click(token))
        return seen

    with patch.object(guest_cart_store, "live_reservation", look_then_commit):
        second = assert_accepted(_click(token))

    assert second == first[0]
    assert Payment.objects.count() == 1


def test_only_the_server_can_derive_the_reservation_id(sale: Sale, approved: RevelUser, settings: t.Any) -> None:
    """The id opens the public payment route: the token does not give it, and no log line links the two."""
    assert_accepted(_order(sale.tier))
    token = _token()
    payload = validate_and_decode_guest_token(token)
    assert isinstance(payload, schema.GuestTicketJWTPayloadSchema)

    with capture_logs() as logs:
        reservation_id = assert_accepted(_click(token))["reservation_id"]

    assert str(guest_cart_store.reservation_id_for(payload)) == reservation_id
    assert logs
    assert not [
        line for line in logs if reservation_id in str(line) and (token in str(line) or payload.jti in str(line))
    ]
    settings.SECRET_KEY = "another-key-of-the-server-with-enough-length"
    assert str(guest_cart_store.reservation_id_for(payload)) != reservation_id


@pytest.mark.parametrize("end", ["expired", "swept", "cancelled", "banned", "event_cancelled"])
def test_a_click_after_the_reservation_ended_says_order_again(sale: Sale, approved: RevelUser, end: str) -> None:
    assert_accepted(_order(sale.tier))
    token = _token()
    assert_accepted(_click(token))
    if end == "expired":
        Payment.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    elif end == "swept":
        Payment.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        assert cleanup_expired_payments() == 1
        assert not Ticket.objects.exists()
    # The payment step refuses these too, although the payment is still pending.
    elif end == "cancelled":
        Ticket.objects.update(status=Ticket.TicketStatus.CANCELLED)
    elif end == "banned":
        Blacklist.objects.bulk_create(
            [Blacklist(organization=sale.event.organization, email=EMAIL, created_by=sale.event.organization.owner)]
        )
    else:
        Event.objects.filter(pk=sale.event.pk).update(status=Event.EventStatus.CANCELLED)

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


def _later(minutes: int) -> t.Any:
    return freeze_time(timezone.now() + timedelta(minutes=minutes))


@pytest.mark.parametrize("flushed", [False, True], ids=["used_entry", "flushed"])
@pytest.mark.parametrize("value", [None, 100], ids=["paid", "ends_at_zero"])
def test_an_old_link_of_a_guest_with_the_ticket_is_refused_as_used(
    sale: Sale, approved: RevelUser, value: int | None, flushed: bool
) -> None:
    """The answer does not change when the link is older than one hour: "order again" would sell a second ticket."""
    if value:
        _discount(sale.event, value)
    extra: dict[str, t.Any] = {"discount_code": "KIND"} if value else {}
    assert_accepted(_order(sale.tier, **extra))
    token = _token()
    clicked = assert_accepted(_click(token))
    if not value:
        url = assert_accepted(guest_session_step(clicked["reservation_id"]))["checkout_url"]
        assert pay(url.rsplit("/", 1)[-1], 2500).status_code == 200

    with _later(61):
        if flushed:  # each hour
            flush_expired_tokens()
            assert not BlacklistedToken.objects.exists()
        response = _click(token)

    assert response.status_code == 401, response.content
    assert "code" not in response.json()
    assert_active_tickets(EMAIL, sale.event)


def test_a_key_rotation_does_not_change_the_answer(sale: Sale, approved: RevelUser, settings: t.Any) -> None:
    """The reservation id comes from the key, and the link stays valid with the old key."""
    assert_accepted(_order(sale.tier))
    token = _token()
    first = assert_accepted(_click(token))

    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "another-key-of-the-server-with-enough-length"

    assert assert_accepted(_click(token)) == first
    url = assert_accepted(guest_session_step(first["reservation_id"]))["checkout_url"]
    assert pay(url.rsplit("/", 1)[-1], 2500).status_code == 200
    assert _click(token).status_code == 401


def test_an_old_link_returns_a_reservation_that_can_be_paid(sale: Sale, approved: RevelUser) -> None:
    """The payment step can outlive the link. "Order again" would make a second reservation to pay."""
    assert_accepted(_order(sale.tier))
    token = _token()
    with _later(50):
        first = assert_accepted(_click(token))
        assert_accepted(guest_session_step(first["reservation_id"]))

    with _later(61):
        assert assert_accepted(_click(token)) == first
    assert Payment.objects.count() == Ticket.objects.count() == 1

    ended = Payment.objects.get().expires_at + timedelta(minutes=1)
    with freeze_time(ended):
        _assert_expired(_click(token))


@pytest.mark.parametrize("swept", [False, True], ids=["before_the_clean_up", "after_the_clean_up"])
@pytest.mark.parametrize("minutes", [20, 61], ids=["valid_link", "old_link"])
def test_a_ticket_of_an_earlier_order_does_not_count_for_this_link(
    sale: Sale, approved: RevelUser, swept: bool, minutes: int
) -> None:
    """The guest has a ticket, and the reservation of a second order ended without a payment."""
    earlier = Ticket.objects.create(event=sale.event, tier=sale.tier, user=approved, status="active")
    assert_accepted(_order(sale.tier))
    token = _token()
    assert_accepted(_click(token))

    with _later(minutes):
        if swept:
            assert cleanup_expired_payments() == 1
            assert Ticket.objects.get() == earlier
        _assert_expired(_click(token))


def test_a_cancelled_ticket_of_a_cart_that_ends_at_zero_does_not_count(sale: Sale, approved: RevelUser) -> None:
    _discount(sale.event, 100)
    assert_accepted(_order(sale.tier, discount_code="KIND"))
    token = _token()
    assert_accepted(_click(token))
    Ticket.objects.update(status=Ticket.TicketStatus.CANCELLED)

    _assert_expired(_click(token))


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


def test_the_stored_cart_lives_as_long_as_the_link(sale: Sale) -> None:
    """A cart that nobody confirms must not stay in the cache."""
    with patch.object(cache, "set", wraps=cache.set) as cache_set:
        assert_accepted(_order(sale.tier, billing_info=BILLING))

    timeouts = [call.kwargs["timeout"] for call in cache_set.call_args_list if call.args[0].startswith("guest-cart:")]
    assert timeouts == [3600]


@pytest.mark.parametrize("gone", [False, True])
def test_a_ticket_for_another_person(organizer: Organizer, sale: Sale, approved: RevelUser, gone: bool) -> None:
    """The person waits in a store of its own (#2072). Without it the guest must order again."""
    organization = sale.event.organization
    day = MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)
    TicketTier.objects.filter(pk=sale.tier.pk).update(grants_membership_tier=day, max_tickets_per_user=5)
    sale.tier.refresh_from_db()
    day_member_notice.confirm_for_tier(sale.tier, organization.owner, day_member_copy.NOTICE_VERSION)
    person = {"day_member": {"full_name": "Ada Quaglia", "email": "ada@example.org"}}
    assert_accepted(_order(sale.tier, tickets=[person]))
    token = _token()
    if gone:
        stored = guest_cart_store.load(_claims(token)["cart_key"])
        assert stored is not None
        day_member_guest_store.discard(stored.payload.persons_key)

    response = _click(token)

    if gone:
        _assert_expired(response)
        assert_no_place(EMAIL, sale.event)
    else:
        assert assert_accepted(response)["requires_payment"] is True
        assert TicketDayMember.objects.get().full_name == "Ada Quaglia"


def test_a_cart_that_is_gone_says_order_again(sale: Sale, approved: RevelUser) -> None:
    assert_accepted(_order(sale.tier, billing_info=BILLING))
    cache.clear()

    _assert_expired(confirm_from_email(EMAIL))
    assert_no_place(EMAIL, sale.event)


@pytest.mark.parametrize("value", [None, 100], ids=["paid", "ends_at_zero"])
def test_an_old_link_that_was_never_used_takes_nothing(sale: Sale, approved: RevelUser, value: int | None) -> None:
    """The cart is kept here for longer than the cache does, so only the age of the link stops the click."""
    if value:
        _discount(sale.event, value)
    extra: dict[str, t.Any] = {"discount_code": "KIND"} if value else {}
    assert_accepted(_order(sale.tier, **extra))
    token = _token()
    stored = guest_cart_store.load(_claims(token)["cart_key"])
    assert stored is not None

    with _later(61), patch.object(guest_cart_store, "load", return_value=stored):
        _assert_expired(_click(token))
        assert_no_place(EMAIL, sale.event)
        assert not Payment.objects.exists()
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


@pytest.mark.parametrize("clicks", [0, 1])
def test_a_guest_who_got_an_account_is_sent_to_the_login(sale: Sale, approved: RevelUser, clicks: int) -> None:
    """The public payment step refuses the reservation of an account, so the click must not make one."""
    assert_accepted(_order(sale.tier))
    for _ in range(clicks):
        assert_accepted(confirm_from_email(EMAIL))
    RevelUser.objects.filter(pk=approved.pk).update(guest=False)

    response = confirm_from_email(EMAIL)

    assert (response.status_code, response.json()["code"]) == (400, "guest_account_exists")
    assert Ticket.objects.count() == clicks


def test_a_guest_who_gets_an_account_during_the_vies_call(sale: Sale, approved: RevelUser) -> None:
    assert_accepted(_order(sale.tier))

    def convert(**kwargs: t.Any) -> None:
        RevelUser.objects.filter(pk=approved.pk).update(guest=False)

    with patch.object(stripe_service, "resolve_attendee_vat_for_reserve", side_effect=convert):
        response = confirm_from_email(EMAIL)

    assert (response.status_code, response.json()["code"]) == (400, "guest_account_exists")
    assert not Ticket.objects.exists()


@pytest.mark.parametrize("problem", ["no_stripe", "price_zero"])
def test_a_cart_that_no_payment_can_settle_gets_no_link(sale: Sale, problem: str) -> None:
    """The click could only fail, after the guest answered the questionnaire and waited."""
    if problem == "no_stripe":
        Organization.objects.filter(pk=sale.event.organization_id).update(stripe_charges_enabled=False)
    else:
        TicketTier.objects.filter(pk=sale.tier.pk).update(price=0)

    response = _order(sale.tier)

    assert response.status_code == 400
    assert not mail.outbox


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


@pytest.mark.parametrize("switch", [True, False], ids=["confirms_first", "switch_off"])
def test_a_cart_with_a_free_and_an_online_tier_is_refused_at_the_request(
    organizer: Organizer, sale: Sale, approved: RevelUser, switch: bool
) -> None:
    """One payment method for each cart, also when the click would check the questionnaire. No link goes out."""
    Event.objects.filter(pk=sale.event.pk).update(accept_guest_questionnaires=switch)
    free = organizer.tier(sale.event, name="Free entry")
    cart = to_cart(free, {**guest_details(EMAIL), "tickets": [{"guest_name": "One"}]})
    cart["items"] += to_cart(sale.tier, {"tickets": [{"guest_name": "Two"}]})["items"]

    response = act(None, "POST", "guest_multi_tier_checkout", cart, event_id=sale.event.pk)

    if switch:
        assert response.status_code == 400, response.content
        assert response.json() == {"detail": "All tickets in one checkout must use the same payment method."}
    else:
        assert_refused(response, "questionnaire_missing", "complete_questionnaire")
    assert not mail.outbox
    assert_no_place(EMAIL, sale.event)


@pytest.mark.parametrize("path", ["rsvp", "ticket"])
def test_the_email_says_how_long_the_link_works(organizer: Organizer, sale: Sale, path: str) -> None:
    if path == "ticket":
        assert_accepted(_order(sale.tier))
    else:
        assert_accepted(guest_rsvp(EMAIL, organizer.event(can_attend_without_login=True)))
    claims = _claims(_token())
    hours = round((claims["exp"] - timezone.now().timestamp()) / 3600)

    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    for part in (str(message.body), str(message.alternatives[0][0])):
        assert f"This link will expire in {hours} hour." in part
